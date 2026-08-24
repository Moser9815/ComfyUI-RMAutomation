"""
RM Auto Retry - Automatically re-queues the last prompt on execution error.

Ported from ComfyUI-Moser so the Viewer needs only this pack installed.

Runs as a background websocket listener when ComfyUI loads this extension.
Toggle on/off via API endpoints on the ComfyUI server:
  POST /api/rm-autoretry/enable
  POST /api/rm-autoretry/disable
  GET  /api/rm-autoretry/status

The old /api/moser-autoretry/* paths are registered as aliases so the Viewer keeps
working unchanged; it can move to the rm- paths whenever convenient.

Note on websocket-client: the original tried to `pip install` it at runtime if missing.
That cannot work in this install - the venv is uv-managed and has no pip - so the
dependency is declared in requirements.txt instead and a missing module is now reported
rather than silently swallowed.
"""

import json
import threading
import logging

logger = logging.getLogger(__name__)

# Retry settings
RETRY_DELAY = 10  # seconds to wait before retrying
COMFY_URL = "http://127.0.0.1:8188"
COMFY_WS = "ws://127.0.0.1:8188/ws"
VIEWER_URL = "http://127.0.0.1:3001/api/comfy-progress"

# Global state
_enabled = True
_retry_thread = None
_listener_thread = None
_last_prompt_id = None
_stop_event = threading.Event()


def _notify_viewer_error(message: str):
    """Notify the Viewer app about an execution error."""
    try:
        import urllib.request
        data = json.dumps({"event": "workflow_error", "message": message}).encode("utf-8")
        req = urllib.request.Request(
            VIEWER_URL,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2):
            pass
    except Exception as e:
        logger.warning(f"[RMAutoRetry] Error notifying viewer: {e}")


def _get_last_prompt():
    """Fetch the last prompt data from ComfyUI history."""
    try:
        import urllib.request
        req = urllib.request.Request(f"{COMFY_URL}/history?max_items=1")
        with urllib.request.urlopen(req, timeout=5) as resp:
            history = json.loads(resp.read())
            if not history:
                return None
            # History is a dict keyed by prompt_id
            prompt_id = list(history.keys())[0]
            entry = history[prompt_id]
            prompt_data = entry.get("prompt", [])
            # prompt_data is [number, prompt_id, prompt_dict, extra_data, output_nodes]
            if len(prompt_data) >= 3:
                return prompt_data[2]  # The actual prompt/workflow dict
    except Exception as e:
        logger.warning(f"[RMAutoRetry] Error fetching history: {e}")
    return None


def _queue_prompt(prompt):
    """Queue a prompt via ComfyUI's API."""
    try:
        import urllib.request
        data = json.dumps({"prompt": prompt}).encode("utf-8")
        req = urllib.request.Request(
            f"{COMFY_URL}/prompt",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            result = json.loads(resp.read())
            logger.info(f"[RMAutoRetry] Re-queued prompt: {result.get('prompt_id', '?')}")
            return True
    except Exception as e:
        logger.warning(f"[RMAutoRetry] Error queuing prompt: {e}")
    return False


def _retry_after_delay():
    """Wait then re-queue the last prompt."""
    logger.info(f"[RMAutoRetry] Waiting {RETRY_DELAY}s before retry...")
    print(f"[RMAutoRetry] Waiting {RETRY_DELAY}s before retry...")

    if _stop_event.wait(RETRY_DELAY):
        return  # Stopped

    if not _enabled:
        logger.info("[RMAutoRetry] Disabled during wait, skipping retry")
        return

    prompt = _get_last_prompt()
    if prompt:
        print("[RMAutoRetry] Re-queuing last prompt...")
        _queue_prompt(prompt)
    else:
        print("[RMAutoRetry] Could not retrieve last prompt from history")


def _ws_listener():
    """Background thread that listens to ComfyUI's websocket for execution errors."""
    global _retry_thread

    try:
        import websocket
    except ImportError:
        # No runtime pip install: this venv is uv-managed and has no pip, so the attempt
        # the original made would fail anyway and hide the real cause.
        msg = ("websocket-client not installed - auto-retry disabled. "
               "Install it with: uv pip install websocket-client")
        logger.error(f"[RMAutoRetry] {msg}")
        print(f"[RMAutoRetry] {msg}")
        return

    while not _stop_event.is_set():
        try:
            ws = websocket.WebSocket()
            ws.settimeout(5)
            ws.connect(COMFY_WS, timeout=10)
            logger.info("[RMAutoRetry] Connected to ComfyUI websocket")
            print("[RMAutoRetry] Connected to ComfyUI websocket")

            while not _stop_event.is_set():
                try:
                    msg = ws.recv()
                    if not msg:
                        continue

                    data = json.loads(msg)
                    event_type = data.get("type", "")

                    if event_type == "execution_error":
                        error_data = data.get("data", {})
                        node_type = error_data.get("node_type", "unknown")
                        exception_message = error_data.get("exception_message", "Unknown error")
                        error_msg = f"Error in {node_type}: {exception_message}"
                        print(f"[RMAutoRetry] {error_msg}")
                        logger.info(f"[RMAutoRetry] {error_msg}")

                        # Notify viewer about the error
                        _notify_viewer_error(error_msg)

                        if not _enabled:
                            continue

                        # Start retry in a separate thread so we don't block the listener
                        if _retry_thread is None or not _retry_thread.is_alive():
                            _retry_thread = threading.Thread(
                                target=_retry_after_delay, daemon=True
                            )
                            _retry_thread.start()
                        else:
                            print("[RMAutoRetry] Retry already pending, skipping")

                except websocket.WebSocketTimeoutException:
                    continue
                except websocket.WebSocketConnectionClosedException:
                    logger.info("[RMAutoRetry] WebSocket closed, reconnecting...")
                    break
                except json.JSONDecodeError:
                    continue

            ws.close()

        except Exception as e:
            if not _stop_event.is_set():
                logger.warning(f"[RMAutoRetry] WebSocket error: {e}, reconnecting in 5s...")
                _stop_event.wait(5)


def start_listener():
    """Start the background websocket listener."""
    global _listener_thread
    if _listener_thread is not None and _listener_thread.is_alive():
        return

    _stop_event.clear()
    _listener_thread = threading.Thread(target=_ws_listener, daemon=True)
    _listener_thread.start()
    print("[RMAutoRetry] Background listener started")


def setup_routes():
    """Register API routes on the ComfyUI server for toggling auto-retry."""
    try:
        from server import PromptServer
        from aiohttp import web

        routes = PromptServer.instance.routes

        async def enable_autoretry(request):
            global _enabled
            _enabled = True
            print("[RMAutoRetry] Enabled")
            return web.json_response({"enabled": True})

        async def disable_autoretry(request):
            global _enabled
            _enabled = False
            print("[RMAutoRetry] Disabled")
            return web.json_response({"enabled": False})

        async def autoretry_status(request):
            return web.json_response({
                "enabled": _enabled,
                "listener_alive": _listener_thread is not None and _listener_thread.is_alive(),
                "retry_pending": _retry_thread is not None and _retry_thread.is_alive(),
            })

        # rm-* is canonical; moser-* is kept so the Viewer needs no change today.
        # Registered individually: if ComfyUI-Moser is co-installed it will already own
        # the moser-* paths, and a duplicate registration must not take out the rm- ones.
        for prefix in ("rm-autoretry", "moser-autoretry"):
            for method, path, handler in (
                ("post", f"/api/{prefix}/enable", enable_autoretry),
                ("post", f"/api/{prefix}/disable", disable_autoretry),
                ("get", f"/api/{prefix}/status", autoretry_status),
            ):
                try:
                    getattr(routes, method)(path)(handler)
                except Exception as e:
                    logger.info(f"[RMAutoRetry] Route {path} not registered: {e}")

        logger.info("[RMAutoRetry] API routes registered")
    except Exception as e:
        logger.warning(f"[RMAutoRetry] Could not register routes: {e}")


# Initialize on import
setup_routes()
start_listener()

# No nodes to register - this is a pure background extension
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
