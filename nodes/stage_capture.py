"""
RM Stage Capture - ships every decoded image to the Playground Viewer as it is produced.

Gives the Viewer's monitor a clickable history of where a generation has been, at real
decoded quality rather than the 1/8-scale latent previews live_preview.py streams.

Why a hook and not a node
-------------------------
A node that collects image_1..image_N cannot do this. ComfyUI executes a node only once
ALL of its inputs resolve, so a hub node emits nothing until the final stage finishes -
which is exactly the moment the information stops being useful. (Same trade-off already
documented in save_lineage.py.) An inline pass-through node would work, but would have to
be added to every workflow.

So we patch the funnel instead: comfy.sd.VAE.decode and .decode_tiled. Every decoded image
in the graph passes through one of those two, including images produced by custom nodes
that call vae.decode directly, so existing workflows gain stage history with nothing wired.

The accepted cost of that choice: this captures EVERY decode, including ones inside
detailers and upscalers that you may not think of as stages, and stages cannot be named.

This module installs itself on import and exposes no nodes.
"""

import io
import os
import queue
import threading
import time
import traceback

import numpy as np
from PIL import Image

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    import urllib.request
    HAS_REQUESTS = False


def _env(name, default):
    """RM_* wins; MOSER_* honoured so an existing setup keeps working."""
    return os.environ.get(f"RM_{name}", os.environ.get(f"MOSER_{name}", default))


VIEWER_BASE = _env("VIEWER_URL", "http://127.0.0.1:3001")
STAGE_URL = VIEWER_BASE + "/api/comfy-live/stage"

# Larger than the live preview cap: these are real decodes and there are only a handful
# per run, so they can afford the detail that makes them worth clicking back through.
MAX_EDGE = int(_env("STAGE_MAX_EDGE", "1024"))
JPEG_QUALITY = int(_env("STAGE_QUALITY", "82"))
POST_TIMEOUT = 5.0

# Bounded so a runaway graph cannot grow this without limit. Dropping the oldest pending
# stage is better than stalling the sampler or exhausting memory.
MAX_PENDING = 12

BACKOFF_AFTER_FAILURES = 3
BACKOFF_SECONDS = 20.0

VERBOSE = _env("STAGE_VERBOSE", "0") == "1"


def _log(msg):
    print(f"[RMStageCapture] {msg}")


def _vlog(msg):
    if VERBOSE:
        print(f"[RMStageCapture] {msg}")


class _StageSender:
    """
    Queue + worker thread.

    Unlike live_preview's single-slot mailbox, this queues: a live preview frame is
    disposable because a newer one is always moments away, but every stage is a distinct
    event and losing one leaves a hole in the history.
    """

    def __init__(self):
        self._q = queue.Queue(maxsize=MAX_PENDING)
        self._thread = None
        self._lock = threading.Lock()
        self._failures = 0
        self._muted_until = 0.0
        self._seq = 0

    def _ensure_thread(self):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="RMStageCapture", daemon=True
                )
                self._thread.start()

    def submit(self, image, meta):
        if time.time() < self._muted_until:
            return
        self._ensure_thread()
        try:
            self._q.put_nowait((image, meta))
        except queue.Full:
            # Drop the oldest rather than the newest: a stale stage is the least useful
            # thing in the queue.
            try:
                self._q.get_nowait()
                self._q.put_nowait((image, meta))
                _vlog("queue full - dropped the oldest pending stage")
            except (queue.Empty, queue.Full):
                pass

    def _run(self):
        while True:
            image, meta = self._q.get()
            try:
                self._encode_and_post(image, meta)
            except Exception as err:
                self._note_failure(err)
            finally:
                self._q.task_done()

    def _encode_and_post(self, image, meta):
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")

        longest = max(image.width, image.height)
        if longest > MAX_EDGE:
            ratio = MAX_EDGE / longest
            image = image.resize(
                (max(1, int(image.width * ratio)), max(1, int(image.height * ratio))),
                Image.LANCZOS,
            )

        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=JPEG_QUALITY)
        payload = buf.getvalue()

        self._seq += 1
        headers = {
            "Content-Type": "image/jpeg",
            "X-Seq": str(self._seq),
            "X-Node-Id": str(meta.get("node_id", "")),
            "X-Node-Title": str(meta.get("node_title", "")),
            "X-Prompt-Id": str(meta.get("prompt_id", "")),
            "X-Width": str(image.width),
            "X-Height": str(image.height),
            "X-Batch": str(meta.get("batch", 1)),
        }

        if HAS_REQUESTS:
            resp = requests.post(STAGE_URL, data=payload, headers=headers, timeout=POST_TIMEOUT)
            ok = resp.status_code == 200
        else:
            req = urllib.request.Request(STAGE_URL, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=POST_TIMEOUT) as resp:
                ok = resp.status == 200

        if not ok:
            raise RuntimeError("stage POST returned non-200")

        if self._failures:
            _log("Viewer reachable again")
        self._failures = 0
        _vlog(
            f"stage #{self._seq} {meta.get('node_title')} "
            f"{image.width}x{image.height} {len(payload)}b"
        )

    def _note_failure(self, err):
        self._failures += 1
        if self._failures == 1:
            _log(f"stage send failed: {type(err).__name__}: {err}")
        if self._failures == BACKOFF_AFTER_FAILURES:
            self._muted_until = time.time() + BACKOFF_SECONDS
            _log(f"Viewer unreachable; pausing stage capture for {BACKOFF_SECONDS:.0f}s")


_sender = _StageSender()
_titles = {}


def _resolve_ids():
    """Current prompt + node, resolved the way main.py's progress hook does."""
    prompt_id = node_id = None
    try:
        from comfy_execution.utils import get_executing_context
        ctx = get_executing_context()
        if ctx is not None:
            prompt_id = getattr(ctx, "prompt_id", None)
            node_id = getattr(ctx, "node_id", None)
    except Exception:
        pass

    if not (prompt_id and node_id):
        try:
            from server import PromptServer
            instance = PromptServer.instance
            prompt_id = prompt_id or instance.last_prompt_id
            node_id = node_id or instance.last_node_id
        except Exception:
            pass

    return prompt_id, node_id


def _node_title(node_id):
    """Graph title for the node, else its class type, else the bare id."""
    if node_id in _titles:
        return _titles[node_id]

    title = str(node_id)
    try:
        from comfy_execution.progress import get_progress_state
        dynprompt = getattr(get_progress_state(), "dynprompt", None)
        if dynprompt is not None:
            node = dynprompt.get_node(node_id)
            meta = node.get("_meta") or {}
            title = meta.get("title") or node.get("class_type") or str(node_id)
    except Exception:
        pass

    _titles[node_id] = title
    return title


def _to_pil(tensor):
    """First image of a decode result as PIL, or None if it isn't image-shaped."""
    try:
        data = tensor
        # Video VAEs return (B, T, H, W, C); take the first frame of the first batch.
        while hasattr(data, "shape") and len(data.shape) > 4:
            data = data[0]
        if not hasattr(data, "shape") or len(data.shape) != 4:
            return None, 0

        batch = int(data.shape[0])
        if batch == 0:
            return None, 0

        frame = data[0].detach().cpu().float().numpy()
        if frame.ndim != 3 or frame.shape[2] not in (1, 3, 4):
            return None, 0

        array = np.clip(frame * 255.0, 0, 255).astype(np.uint8)
        if array.shape[2] == 1:
            array = array[:, :, 0]
        return Image.fromarray(array), batch
    except Exception:
        return None, 0


def _capture(result):
    """Ship one decoded result. Never raises into the caller."""
    try:
        image, batch = _to_pil(result)
        if image is None:
            return

        prompt_id, node_id = _resolve_ids()
        _sender.submit(
            image,
            {
                "node_id": node_id,
                "node_title": _node_title(node_id),
                "prompt_id": prompt_id,
                "batch": batch,
            },
        )
    except Exception as err:
        _vlog(f"capture skipped: {type(err).__name__}: {err}")


def _install():
    import comfy.sd

    vae_cls = comfy.sd.VAE

    if getattr(vae_cls, "_rm_stage_patched", False):
        print("[RMStageCapture] already installed; skipping")
        return

    patched = []
    for name in ("decode", "decode_tiled"):
        original = getattr(vae_cls, name, None)
        if original is None:
            continue

        def make_wrapper(fn):
            def wrapper(self, *args, **kwargs):
                result = fn(self, *args, **kwargs)
                # Capture AFTER the real work, so the result is already computed and is
                # returned intact regardless of what happens next.
                #
                # Guarded here as well as inside _capture. This sits in the hot path of
                # every generation in every workflow, so "our reporting cannot break your
                # render" has to be structural - not merely true because _capture happens
                # to catch everything today.
                try:
                    _capture(result)
                except Exception as err:
                    _vlog(f"capture raised, ignored: {type(err).__name__}: {err}")
                return result
            return wrapper

        setattr(vae_cls, name, make_wrapper(original))
        patched.append(name)

    vae_cls._rm_stage_patched = True
    _log(
        f"stage capture -> {STAGE_URL} "
        f"(max {MAX_EDGE}px, q{JPEG_QUALITY}; wrapped VAE.{', VAE.'.join(patched)})"
    )


try:
    _install()
except Exception:
    _log("could not install stage capture hook")
    traceback.print_exc()


NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
