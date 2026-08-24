"""
RM Live Preview

Streams in-progress sampler previews (the same latent previews ComfyUI draws on the
KSampler node) to the Playground Viewer app, so a multi-sampler run can be judged and
killed while stage 1 is still sampling.

Ported from ComfyUI-Moser so the Viewer needs only this pack installed. Behaviour is
unchanged; the Viewer endpoints (/api/comfy-live/*) are identical, so no Viewer change is
required. MOSER_* environment variables are still honoured as a fallback.

Why not a websocket listener:
ComfyUI's WebUIProgressHandler sends preview frames with sid=server.client_id, i.e. only
to the browser tab that queued the prompt. A passive listener on ComfyUI's /ws receives
nothing for prompts queued from the ComfyUI tab.

So we wrap latent_preview.prepare_callback instead - see the "Capture" section.

This module installs itself on import and exposes no nodes.
"""

import io
import json
import os
import threading
import time
import traceback

from PIL import Image

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    import urllib.request
    HAS_REQUESTS = False


# --- Configuration -----------------------------------------------------------

def _env(name, default):
    """RM_* wins; MOSER_* is honoured so an existing setup keeps working after the port."""
    return os.environ.get(f"RM_{name}", os.environ.get(f"MOSER_{name}", default))


VIEWER_BASE = _env("VIEWER_URL", "http://127.0.0.1:3001")
FRAME_URL = VIEWER_BASE + "/api/comfy-live/frame"
END_URL = VIEWER_BASE + "/api/comfy-live/end"
DIAG_URL = VIEWER_BASE + "/api/comfy-live/diag"

MAX_FPS = float(_env("LIVE_FPS", "6"))            # frames actually shipped
JPEG_QUALITY = int(_env("LIVE_QUALITY", "72"))
MAX_EDGE = int(_env("LIVE_MAX_EDGE", "768"))      # longest side, px
# Latent2RGB decodes at LATENT resolution - 1/8 scale, so a 768x1024 render arrives as a
# 96x128 thumbnail. Upscaling here rather than in CSS means the JPEG's 8x8 blocks get
# resampled smoothly instead of being magnified into visible chunks by the browser.
# Clamped to MAX_EDGE so the floor and the cap can never disagree about a given size.
MIN_EDGE = min(int(_env("LIVE_MIN_EDGE", "768")), MAX_EDGE)
POST_TIMEOUT = 2.0

# Stop hammering a Viewer that isn't running; retry occasionally.
BACKOFF_AFTER_FAILURES = 3
BACKOFF_SECONDS = 15.0

VERBOSE = _env("LIVE_VERBOSE", "0") == "1"


def _log(msg):
    """
    Print, and also ship the line to the Viewer's /diag endpoint.

    The ComfyUI console is not always visible (launcher-captured, log file stale), which
    made the first two versions of this module undebuggable. Mirroring status into the
    Viewer means `GET /api/comfy-live/debug` always shows what the ComfyUI side is doing.
    """
    print(f"[RMLive] {msg}")

    def _go():
        try:
            body = json.dumps({"message": str(msg), "at": time.time()}).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if HAS_REQUESTS:
                requests.post(DIAG_URL, data=body, headers=headers, timeout=POST_TIMEOUT)
            else:
                req = urllib.request.Request(
                    DIAG_URL, data=body, headers=headers, method="POST"
                )
                urllib.request.urlopen(req, timeout=POST_TIMEOUT).close()
        except Exception:
            pass

    threading.Thread(target=_go, daemon=True).start()


def _vlog(msg):
    if VERBOSE:
        print(f"[RMLive] {msg}")


# --- Sender thread -----------------------------------------------------------

class _FrameSender:
    """
    Single-slot mailbox + worker thread.

    The sampler thread only ever drops a (PIL image, meta) tuple into a slot and returns.
    If the worker is still busy encoding/posting the previous frame, the pending frame is
    simply overwritten - we always want the newest preview, never a backlog. This keeps
    generation speed untouched even if the Viewer is slow or absent.
    """

    def __init__(self):
        self._slot = None
        self._cv = threading.Condition()
        self._thread = None
        self._consecutive_failures = 0
        self._muted_until = 0.0
        self._seq = 0

    def _ensure_thread(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run, name="RMLivePreview", daemon=True
            )
            self._thread.start()

    def submit(self, image, meta):
        if time.time() < self._muted_until:
            return
        self._ensure_thread()
        with self._cv:
            self._slot = (image, meta)
            self._cv.notify()

    def _run(self):
        while True:
            with self._cv:
                while self._slot is None:
                    self._cv.wait()
                image, meta = self._slot
                self._slot = None
            try:
                self._encode_and_post(image, meta)
            except Exception as e:
                self._note_failure(e)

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
        elif longest and longest < MIN_EDGE:
            # BICUBIC, not LANCZOS: on a 1/8-scale latent preview LANCZOS rings hard on
            # the blocky edges. Bicubic gives a cleaner blow-up of a low-detail source.
            ratio = MIN_EDGE / longest
            image = image.resize(
                (max(1, int(image.width * ratio)), max(1, int(image.height * ratio))),
                Image.BICUBIC,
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
            "X-Step": str(meta.get("step", 0)),
            "X-Max": str(meta.get("max", 0)),
            "X-Width": str(image.width),
            "X-Height": str(image.height),
            "X-Prompt-Id": str(meta.get("prompt_id", "")),
        }
        self._post(FRAME_URL, payload, headers)
        _vlog(
            f"frame #{self._seq} node={meta.get('node_title')} "
            f"step={meta.get('step')}/{meta.get('max')} {len(payload)}b"
        )

    def _post(self, url, body, headers):
        if HAS_REQUESTS:
            resp = requests.post(url, data=body, headers=headers, timeout=POST_TIMEOUT)
            ok = resp.status_code == 200
        else:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=POST_TIMEOUT) as resp:
                ok = resp.status == 200
        if ok:
            if self._consecutive_failures:
                _log("Viewer reachable again")
            self._consecutive_failures = 0
        else:
            raise RuntimeError(f"HTTP {url} returned non-200")

    def _note_failure(self, err):
        self._consecutive_failures += 1
        # Report the very first failure. Only logging at the backoff threshold meant a
        # send that failed once, or failed forever after the threshold, said nothing.
        if self._consecutive_failures == 1:
            _log(f"frame send failed: {type(err).__name__}: {err}")
        if self._consecutive_failures == BACKOFF_AFTER_FAILURES:
            self._muted_until = time.time() + BACKOFF_SECONDS
            _log(f"Viewer unreachable; pausing live previews for {BACKOFF_SECONDS:.0f}s")

    def send_end(self, meta):
        """Fire-and-forget 'stream over' ping. Runs on a throwaway thread."""
        if time.time() < self._muted_until:
            return

        def _go():
            try:
                headers = {
                    "Content-Type": "application/json",
                    "X-Node-Id": str(meta.get("node_id", "")),
                    "X-Prompt-Id": str(meta.get("prompt_id", "")),
                    "X-Reason": str(meta.get("reason", "")),
                }
                self._post(END_URL, b"{}", headers)
            except Exception:
                pass

        threading.Thread(target=_go, daemon=True).start()


_sender = _FrameSender()


# --- Capture ------------------------------------------------------------------
#
# We wrap latent_preview.prepare_callback rather than ProgressBar/PROGRESS_BAR_HOOK.
#
# History, so nobody re-treads it:
#   1. Registering a ProgressHandler via execution.reset_progress_state - never fired.
#   2. Wrapping comfy.utils.PROGRESS_BAR_HOOK - never fired.
#   3. Patching comfy.utils.ProgressBar.update_absolute - DID fire, but every call
#      arrived with preview=None. RES4LYF's ClownsharKSampler_Beta drives previews from
#      its own preview_callback (rk_sampler_beta.py:2197) and does not put a preview
#      payload on the ProgressBar.
#
# prepare_callback is the layer where the latent x0 itself is still in hand. That means
# we can decode our own preview instead of depending on ComfyUI having produced one -
# so this also works when ComfyUI's own live preview is switched off.

_state = {"last_sent": 0.0, "node": None, "prompt": None}
_titles = {}
_diag = {"prompt": None, "logged_nodes": set()}
_logged_once = set()
_MIN_INTERVAL = 1.0 / MAX_FPS if MAX_FPS > 0 else 0.0


class _RetryWithOwnPreviewer(Exception):
    """ComfyUI's previewer choked on this latent; re-resolve using our own decoder."""


def _log_once(key, message):
    """Log a repeating condition once, so a per-step failure cannot spam the console."""
    if key in _logged_once:
        return
    _logged_once.add(key)
    _log(message)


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
    """Human label for the node: its graph title, else its class type, else the id."""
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


def _own_previewer(model):
    """Our own Latent2RGB decoder, used when ComfyUI has none or its own one fails."""
    import latent_preview

    try:
        fmt = model.model.latent_format
        if getattr(fmt, "latent_rgb_factors", None) is not None:
            try:
                previewer = latent_preview.Latent2RGBPreviewer(
                    fmt.latent_rgb_factors,
                    fmt.latent_rgb_factors_bias,
                    fmt.latent_rgb_factors_reshape,
                )
            except TypeError:
                previewer = latent_preview.Latent2RGBPreviewer(fmt.latent_rgb_factors)
            return previewer, "rm-latent2rgb"
    except Exception:
        pass

    return None, "none"


def _make_previewer(model):
    """
    ComfyUI's previewer for this model, or one we build ourselves.

    get_previewer() returns None when the run's preview method is "none", so falling back
    to Latent2RGB means the Viewer keeps working even with ComfyUI's own previews off.
    """
    import latent_preview

    try:
        previewer = latent_preview.get_previewer(
            model.load_device, model.model.latent_format
        )
        if previewer is not None:
            return previewer, "comfyui"
    except Exception:
        pass

    return _own_previewer(model)


def _capture(step, x0, total_steps, previewer, source):
    prompt_id, node_id = _resolve_ids()

    if _diag["prompt"] != prompt_id:
        _diag.update(prompt=prompt_id, logged_nodes=set())
        _titles.clear()
        _state["node"] = None

    if node_id not in _diag["logged_nodes"]:
        _diag["logged_nodes"].add(node_id)
        if previewer is None:
            _log(
                f"node {node_id} ({_node_title(node_id)}): no previewer available for "
                f"this model - cannot build a preview. Nothing to stream."
            )
        else:
            _log(
                f"streaming previews from node {node_id} ({_node_title(node_id)}) "
                f"via {source}"
            )

    if previewer is None:
        return

    now = time.time()
    # First frame of a new node and the final step always go; rate limit the rest.
    forced = node_id != _state["node"] or (total_steps and step + 1 >= total_steps)
    if not forced and (now - _state["last_sent"]) < _MIN_INTERVAL:
        return

    _state["last_sent"] = now
    _state["node"] = node_id

    if getattr(x0, "is_nested", False):
        x0 = x0.tensors[0]

    try:
        pil = previewer.decode_latent_to_preview_image("JPEG", x0)[1]
    except Exception as err:
        # ComfyUI's previewer can reject a latent another sampler happily produced
        # (dtype/device/shape). Say so once, then fall back to our own decoder.
        _log_once(
            ("decode", node_id),
            f"node {node_id}: {source} previewer failed on this latent "
            f"({type(err).__name__}: {err}); trying our own decoder",
        )
        raise _RetryWithOwnPreviewer()

    _sender.submit(
        pil,
        {
            "node_id": node_id,
            "node_title": _node_title(node_id),
            "step": int(step) + 1,
            "max": int(total_steps or 0),
            "prompt_id": prompt_id,
        },
    )


def _install():
    import latent_preview

    # Both flags are checked: if ComfyUI-Moser is ever installed alongside this pack, its
    # copy of this hook must not stack with ours or every frame would be sent twice.
    if getattr(latent_preview.prepare_callback, "_rm_patched", False) or getattr(
        latent_preview.prepare_callback, "_moser_patched", False
    ):
        print("[RMLive] live preview hook already installed; skipping")
        return

    original_prepare = latent_preview.prepare_callback

    def patched_prepare(model, steps, x0_output_dict=None, *args, **kwargs):
        callback = original_prepare(model, steps, x0_output_dict, *args, **kwargs)
        # Resolved once per sampler node, on first use, so model load order cannot bite.
        cache = {}

        def wrapped(step, x0, x, total_steps):
            try:
                if "previewer" not in cache:
                    cache["previewer"], cache["source"] = _make_previewer(model)
                try:
                    _capture(step, x0, total_steps, cache["previewer"], cache["source"])
                except _RetryWithOwnPreviewer:
                    # Drop ComfyUI's previewer for this sampler and use our own from here
                    cache["previewer"], cache["source"] = _own_previewer(model)
                    _capture(step, x0, total_steps, cache["previewer"], cache["source"])
            except Exception as err:
                # Never let our reporting break someone else's generation - but never
                # fail silently either. Silent excepts cost four debugging rounds here.
                _log_once(
                    ("capture", id(cache)),
                    f"live preview capture failed: {type(err).__name__}: {err}",
                )
                if VERBOSE:
                    traceback.print_exc()
            return callback(step, x0, x, total_steps)

        return wrapped

    patched_prepare._rm_patched = True
    # Also set the legacy flag so a co-installed ComfyUI-Moser stands down.
    patched_prepare._moser_patched = True
    latent_preview.prepare_callback = patched_prepare

    _log(
        f"live sampler previews -> {FRAME_URL} "
        f"(max {MAX_FPS:g} fps, {MAX_EDGE}px; wrapped latent_preview.prepare_callback)"
    )


try:
    _install()
except Exception:
    _log("could not install live preview hook")
    traceback.print_exc()


NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
