"""
RM Styles Full - Load prompts from JSON styles file with random/increment/decrement support.

This node loads prompt data from a JSON file and supports multiple selection modes:
- Manual: Use the exact next_prompt number specified
- Random: Python picks a random style, avoiding the last 30 used
- Increment: JS increments after each execution (wraps at max)
- Decrement: JS decrements after each execution (wraps at min)

The JSON file can be edited via a modal editor accessible from a button on the node.
"""

import json
import os
import random
from pathlib import Path
from server import PromptServer
from aiohttp import web

from . import content_policy

# Prompt override modes, shared by the node and its JS.
# Replace on the POSITIVE field means the style library is not consulted at all - see
# load_style. Replace on the negative only swaps that one field, because wanting your own
# negative while keeping the library's positive is an ordinary thing to want.
OVERRIDE_MODES = ["Off", "Prepend", "Append", "Replace"]


def _apply_override(base, text, mode):
    """Combine a style's text with the user's override text."""
    text = (text or "").strip()
    base = base or ""
    if mode == "Replace":
        return text
    if not text or mode == "Off":
        return base
    if mode == "Prepend":
        return f"{text}, {base}" if base else text
    if mode == "Append":
        return f"{base}, {text}" if base else text
    return base

# --- Selection state -------------------------------------------------------------
#
# Random used to be `random.choice()` over the pool minus the last 30 picks. That is
# statistically uniform but samples WITH replacement, so the tail of the library is
# never guaranteed to be reached: with a 182-style pool, 258 draws left 42 styles
# unused (theory predicts 43.5). The cooldown bounds nothing past 31 picks.
#
# It is now a shuffled DECK: deal each style once, reshuffle only when exhausted. Every
# style is used before any repeats. State is persisted so coverage survives restarts.
#
# Dedicated RNG instance: many ComfyUI packs call random.seed() while they run
# (Easy-Use, frame-interpolation, Hunyuan3D...). Sharing the global RNG means a
# fixed-seed node upstream can lock selection into a short deterministic cycle.
_RNG = random.Random()

_STATE_FILE = Path(__file__).parent.parent / "data" / ".selection_state.json"

# deck_key -> list of numbers still to deal
_decks = {}
# deck_key -> the last few numbers dealt, so a reshuffle can't immediately repeat them
_recent = {}
# How many freshly-dealt styles to keep away from the top of the next shuffle. Without
# this, the last card of one deck can resurface as the first card of the next.
DECK_COOLDOWN = 12
# node_id -> next value this node is expected to receive, so a hand-edited widget wins
_sequence_state = {}


def _load_state():
    """Best-effort restore of decks from disk. Corrupt/missing state is not fatal.

    Persisting matters: the old picker's anti-repeat history was in-memory only, so
    every ComfyUI restart wiped it and selection began repeating immediately.
    """
    global _decks, _recent
    try:
        if _STATE_FILE.exists():
            with open(_STATE_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            _decks = {k: list(v) for k, v in raw.get('decks', {}).items() if isinstance(v, list)}
            _recent = {k: list(v) for k, v in raw.get('recent', {}).items() if isinstance(v, list)}
    except Exception as e:
        print(f"[RMStylesFull] Could not restore selection state: {e}")
        _decks, _recent = {}, {}


def _save_state():
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump({'decks': _decks, 'recent': _recent}, f)
    except Exception as e:
        print(f"[RMStylesFull] Could not persist selection state: {e}")


_load_state()


def _get_random_prompt(minimum, maximum, available_numbers, styles_key=""):
    """Deal the next style from a shuffled deck of the eligible pool.

    Every style in range is used exactly once before any is repeated. The deck is
    rebuilt (reshuffled) only when empty, or when the eligible pool itself changes.
    """
    candidates = sorted(n for n in available_numbers if minimum <= n <= maximum)
    if not candidates:
        print(f"[RMStylesFull] WARNING: no styles in range {minimum}-{maximum}")
        return None

    key = f"{styles_key}|{minimum}-{maximum}|{len(candidates)}"
    deck = _decks.get(key) or []

    # Drop anything no longer valid (styles.json edited under us)
    valid = set(candidates)
    deck = [n for n in deck if n in valid]

    if not deck:
        deck = list(candidates)
        _RNG.shuffle(deck)
        # Cards are dealt from the END of the list, so the tail is what comes next.
        # Push anything dealt in the closing hand of the previous deck deeper, or the
        # deck boundary produces a near-immediate repeat (observed gap of 13).
        recent = set(_recent.get(key, []))
        cooldown = min(DECK_COOLDOWN, max(0, len(deck) // 3))
        if recent and cooldown:
            head, tail = deck[:-cooldown], deck[-cooldown:]
            clashes = [n for n in tail if n in recent]
            if clashes and head:
                keep = [n for n in tail if n not in recent]
                # swap each clashing card with a random one from deeper in the deck
                for n in clashes:
                    i = _RNG.randrange(len(head))
                    keep.append(head[i])
                    head[i] = n
                _RNG.shuffle(keep)
                deck = head + keep
        print(f"[RMStylesFull] Reshuffled deck: {len(deck)} styles in {minimum}-{maximum} "
              f"(every style is used once before any repeats)")

    result = deck.pop()
    _decks[key] = deck
    hist = _recent.get(key, [])
    hist.append(result)
    _recent[key] = hist[-DECK_COOLDOWN:]
    _save_state()

    print(f"[RMStylesFull] Deck: {len(deck)} of {len(candidates)} styles left before reshuffle")
    return result


def _step_sequence(mode, current, minimum, maximum, available_numbers):
    """Next existing style number in the given direction, wrapping at the range ends.

    Steps to the next number that ACTUALLY EXISTS rather than snapping to the nearest,
    so a gap in the numbering can't make the same style repeat.
    """
    candidates = sorted(n for n in available_numbers if minimum <= n <= maximum)
    if not candidates:
        return None
    if mode == "Increment":
        nxt = [n for n in candidates if n > current]
        return nxt[0] if nxt else candidates[0]
    if mode == "Decrement":
        prv = [n for n in candidates if n < current]
        return prv[-1] if prv else candidates[-1]
    return current

# Root used to resolve relative custom paths, so they don't depend on the CWD
# ComfyUI happened to be launched from.
try:
    import folder_paths
    BASE_DIR = Path(folder_paths.base_path)
except Exception:
    BASE_DIR = Path(__file__).parent.parent


def _normalize_styles_path(raw):
    """Turn a user-entered styles path into a usable Path, or None for 'use default'.

    The value comes from a free-text widget, so it arrives in whatever form the user
    pasted: Windows Explorer's "Copy as path" wraps it in double quotes, and paths may
    use ~, environment variables, or be relative to the ComfyUI root.
    """
    if not raw:
        return None

    path = str(raw).strip()

    # "Copy as path" on Windows yields "C:\..." — the quotes are part of the string
    if len(path) >= 2 and path[0] == path[-1] and path[0] in ('"', "'"):
        path = path[1:-1].strip()

    if not path:
        return None

    path = os.path.expandvars(os.path.expanduser(path))

    resolved = Path(path)
    if not resolved.is_absolute():
        resolved = BASE_DIR / resolved

    return resolved


class RMStylesFull:
    """
    A ComfyUI node that loads style/prompt information from a JSON file.

    JSON Format Expected:
    {
        "styles": [
            {
                "number": 1,
                "name": "Style Name",
                "positive": "positive prompt text",
                "negative": "negative prompt text",
                "motion": "motion prompt for video",
                "imageLoras": [{"path": "lora.safetensors", "weight": 1.0}],
                "motionLoras": [],
                "motionLorasHigh": [{"path": "motion_lora.safetensors", "weight": 1.0}],
                "motionLorasLow": [{"path": "motion_lora.safetensors", "weight": 1.0}]
            },
            ...
        ]
    }
    """

    # Quality prefixes (configurable)
    POSITIVE_PREFIX = ""
    NEGATIVE_PREFIX = ""

    # Get the data directory relative to this file
    DATA_DIR = Path(__file__).parent.parent / "data"
    STYLES_FILE = DATA_DIR / "styles.json"

    def __init__(self):
        self._styles_cache = None
        self._styles_mtime = 0
        self._styles_path = None

    def _load_styles(self, custom_path=None) -> dict:
        """Load styles from JSON file with caching."""
        try:
            styles_file = _normalize_styles_path(custom_path) or self.STYLES_FILE

            # Invalidate cache if file path changed
            if self._styles_path != str(styles_file):
                self._styles_cache = None
                self._styles_mtime = 0
                self._styles_path = str(styles_file)

            if not styles_file.exists():
                print(f"[RMStylesFull] Styles file not found: {styles_file}")
                if custom_path and str(custom_path).strip() != str(styles_file):
                    print(f"[RMStylesFull]   (from custom_json_path: {custom_path!r})")
                return {}

            current_mtime = styles_file.stat().st_mtime

            if self._styles_cache is None or current_mtime > self._styles_mtime:
                with open(styles_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)

                self._styles_cache = {}
                for style in data.get('styles', []):
                    num = style.get('number')
                    if num and num > 0:
                        self._styles_cache[num] = style

                self._styles_mtime = current_mtime
                print(f"[RMStylesFull] Loaded {len(self._styles_cache)} styles from {styles_file}")

            return self._styles_cache
        except Exception as e:
            print(f"[RMStylesFull] Error loading styles from {self._styles_path}: {e}")
            return {}

    @classmethod
    def INPUT_TYPES(cls):
        """Define the node's input widgets."""
        return {
            "required": {
                "mode": (["Manual", "Random", "Increment", "Decrement"],),
                "previous_prompt": ("INT", {
                    "default": 1,
                    "min": 1,
                    "max": 9999,
                    "tooltip": "The prompt number that was used in the LAST generation (read-only, updated by JS)"
                }),
                "next_prompt": ("INT", {
                    "default": 1,
                    "min": 1,
                    "max": 9999,
                    "tooltip": "The prompt number that WILL be used in the NEXT generation"
                }),
                "minimum": ("INT", {
                    "default": 1,
                    "min": 1,
                    "max": 9999,
                    "tooltip": "Minimum prompt number for Random/Increment/Decrement modes"
                }),
                "maximum": ("INT", {
                    "default": 100,
                    "min": 1,
                    "max": 9999,
                    "tooltip": "Maximum prompt number for Random/Increment/Decrement modes"
                }),
                "use_prefix": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "Add quality prefixes to positive/negative prompts"
                }),
                "custom_json_path": ("STRING", {
                    "default": "",
                    "tooltip": "Path to a custom styles JSON file. Leave empty to use the default styles.json in the node pack."
                }),
            },
            "optional": {
                # The text widgets are hidden by JS whenever their mode is Off, so the node
                # is only two lines taller than before until an override is actually used.
                "positive_mode": (OVERRIDE_MODES, {
                    "default": "Off",
                    "tooltip": "Off: use the style's positive as-is.\n"
                               "Prepend/Append: add your text around it.\n"
                               "Replace: ignore the style library entirely and use only your text."
                }),
                "positive_text": ("STRING", {
                    "default": "", "multiline": True,
                    "tooltip": "Text applied to the positive prompt, per the mode above."
                }),
                "negative_mode": (OVERRIDE_MODES, {
                    "default": "Off",
                    "tooltip": "Off: use the style's negative as-is.\n"
                               "Prepend/Append: add your text around it.\n"
                               "Replace: use only your text for the negative."
                }),
                "negative_text": ("STRING", {
                    "default": "", "multiline": True,
                    "tooltip": "Text applied to the negative prompt, per the mode above."
                }),
            },
            "hidden": {
                "unique_id": "UNIQUE_ID",
            }
        }

    CATEGORY = "RMAutomation/Styles"
    RETURN_TYPES = ("STRING", "STRING", "STRING", "STRING", "STRING", "STRING", "INT", "STRING")
    RETURN_NAMES = ("Positive", "Negative", "Motion Prompt", "Image Loras", "Motion Loras High", "Motion Loras Low", "Prompt Number", "Prompt Name")
    FUNCTION = "load_style"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        """Always return NaN to force re-execution."""
        return float("NaN")

    def _format_loras(self, lora_list: list) -> str:
        """Convert a list of lora entries to ComfyUI lora string format."""
        if not lora_list:
            return ""

        formatted = []
        for lora in lora_list:
            if isinstance(lora, dict):
                path = lora.get('path', '')
                weight = lora.get('weight', 1.0)
            else:
                path = lora
                weight = 1.0

            if path:
                formatted.append(f"<lora:{path}:{weight}>")

        return ", ".join(formatted)

    def load_style(self, mode: str, previous_prompt: int, next_prompt: int, minimum: int,
                   maximum: int, use_prefix: bool = False, custom_json_path: str = "",
                   positive_mode: str = "Off", positive_text: str = "",
                   negative_mode: str = "Off", negative_text: str = "", unique_id=None):
        """Main node execution function."""
        empty_result = ("", "", "", "", "", "", 0, "")

        # Positive set to Replace means the library is bypassed completely: no style is
        # looked up, so the deck must NOT advance and there is no prompt number to report.
        # Number 0 marks "not from the library" - the JS greys out the selection widgets so
        # this is visible on the node rather than something you infer from the output.
        if positive_mode == "Replace":
            positive = (positive_text or "").strip()
            # With no style selected there is no base text, so Prepend/Append/Replace all
            # collapse to "use what was typed". Off means the negative stays empty.
            negative = _apply_override("", negative_text, negative_mode)

            print("\n" + "=" * 60)
            print("[RMStylesFull] FREE PROMPT (positive=Replace) - style library bypassed")
            if not positive:
                print("  WARNING: positive is Replace but the text box is empty - the")
                print("           sampler will get an empty prompt and produce noise.")
            else:
                print(f"  Positive: {positive[:100]}{'...' if len(positive) > 100 else ''}")
            print("=" * 60)

            positive, negative, motion, policy = content_policy.enforce(0, positive, negative, "")
            self._last_policy = policy
            return (positive, negative, motion, "", "", "", 0, "")

        styles = self._load_styles(custom_json_path)
        if not styles:
            return empty_result

        available = sorted(styles.keys())
        state_key = str(unique_id) if unique_id is not None else "default"

        if mode == "Random":
            # Python owns Random entirely; next_prompt is ignored.
            selected_number = _get_random_prompt(
                minimum, maximum, available, styles_key=str(self._styles_path)
            )
            if selected_number is None:
                return empty_result

        elif mode in ("Increment", "Decrement"):
            # Python owns the counter. It used to live in the browser
            # (js/rm_styles_full.js), which meant it froze or skipped whenever the
            # browser wasn't driving: batch-queueing several prompts snapshots the same
            # next_prompt, and API-queued runs (Cloud Run controller, auto-retry) never
            # run the JS at all. Observed: 329,328,327,327,323,323,323,323,321,321,320.
            # Distinguish "the user typed a new start value" from "the widget is frozen
            # because nothing updated it". Compare against the widget value we saw LAST
            # time, not against the value we predicted: a frozen widget also differs
            # from the prediction, which would pin the sequence in place forever.
            st = _sequence_state.get(state_key)
            if st is None or st.get("widget") != next_prompt:
                selected_number = next_prompt      # first run, or a deliberate edit
            else:
                selected_number = st.get("next")   # widget stale -> we own the counter

            if selected_number is None or selected_number not in styles:
                selected_number = _step_sequence(
                    mode, selected_number if selected_number is not None else next_prompt,
                    minimum, maximum, available
                )
            if selected_number is None:
                return empty_result

            _sequence_state[state_key] = {
                "widget": next_prompt,
                "next": _step_sequence(mode, selected_number, minimum, maximum, available),
            }

        else:  # Manual
            selected_number = next_prompt

        if selected_number not in styles:
            if available:
                closest = min(available, key=lambda x: abs(x - selected_number))
                print(f"[RMStylesFull] Prompt #{selected_number} not found, using closest: #{closest}")
                selected_number = closest
            else:
                return empty_result

        style = styles[selected_number]

        name = style.get('name', '')
        positive = style.get('positive', '')
        negative = style.get('negative', '')

        # Log prompt info
        print(f"\n============================================================")
        print(f"[RMStylesFull] Prompt #{selected_number}: {name or '(unnamed)'}")
        print(f"  Mode: {mode} | Range: {minimum}-{maximum}")
        print(f"  Positive: {positive[:100]}{'...' if len(positive) > 100 else ''}")
        print(f"============================================================")
        motion = style.get('motion', '')

        # Overrides are applied BEFORE the policy gate, deliberately. The text boxes are a
        # new way for words to reach the sampler, so they have to be inside the guarded
        # region - gating only the library's text would leave the boxes as an open door.
        positive = _apply_override(positive, positive_text, positive_mode)
        negative = _apply_override(negative, negative_text, negative_mode)
        if positive_mode != "Off" or negative_mode != "Off":
            print(f"[RMStylesFull]   override: positive={positive_mode} negative={negative_mode}")

        # Content policy gate. Placed HERE, not on styles.json, because this is the only
        # point every prompt must pass: custom_json_path lets a workflow load any file,
        # and styles.json can be hand-edited. Blocked prompts are swapped for a neutral
        # placeholder so an unattended batch keeps running. See nodes/content_policy.py.
        positive, negative, motion, _policy = content_policy.enforce(
            selected_number, positive, negative, motion
        )

        image_loras = style.get('imageLoras', [])
        motion_loras_high = style.get('motionLorasHigh', [])
        motion_loras_low = style.get('motionLorasLow', [])

        # A blocked prompt must not keep its LoRAs - a character or style LoRA can carry
        # the very thing the prompt was blocked for, regardless of the placeholder text.
        if _policy == 'blocked':
            image_loras, motion_loras_high, motion_loras_low = [], [], []
        # Stashed for RMStylesPipe to append to the pipe, so the save node can mark
        # the output. Set on self and read immediately by the subclass in the same
        # call - never read across executions.
        self._last_policy = _policy

        # Apply prefixes if enabled
        if use_prefix and self.POSITIVE_PREFIX:
            positive = f"{self.POSITIVE_PREFIX} {positive}" if positive else self.POSITIVE_PREFIX
        if use_prefix and self.NEGATIVE_PREFIX:
            negative = f"{self.NEGATIVE_PREFIX}, {negative}" if negative else self.NEGATIVE_PREFIX

        image_loras_str = self._format_loras(image_loras)
        motion_loras_high_str = self._format_loras(motion_loras_high)
        motion_loras_low_str = self._format_loras(motion_loras_low)

        # Send the used number AND the authoritative next value back to the UI. The JS
        # no longer computes the next value itself - if it did, it would double-step.
        if unique_id is not None:
            PromptServer.instance.send_sync("rm_styles_executed", {
                "node_id": str(unique_id),
                "prompt_number": selected_number,
                "next_prompt": (_sequence_state.get(state_key) or {}).get("next"),
            })

        return (
            positive,
            negative,
            motion,
            image_loras_str,
            motion_loras_high_str,
            motion_loras_low_str,
            selected_number,
            name
        )


class RMStylesFullDisplay(RMStylesFull):
    """Same as RMStylesFull but displays the positive prompt text on the node."""

    OUTPUT_NODE = True

    @classmethod
    def INPUT_TYPES(cls):
        """Define the node's input widgets."""
        return {
            "required": {
                "mode": (["Manual", "Random", "Increment", "Decrement"],),
                "previous_prompt": ("INT", {
                    "default": 1,
                    "min": 1,
                    "max": 9999,
                }),
                "next_prompt": ("INT", {
                    "default": 1,
                    "min": 1,
                    "max": 9999,
                }),
                "minimum": ("INT", {
                    "default": 1,
                    "min": 1,
                    "max": 9999,
                }),
                "maximum": ("INT", {
                    "default": 100,
                    "min": 1,
                    "max": 9999,
                }),
                "use_prefix": ("BOOLEAN", {
                    "default": False,
                }),
                "custom_json_path": ("STRING", {
                    "default": "",
                }),
            },
            "hidden": {
                "unique_id": "UNIQUE_ID",
            }
        }

    def load_style(self, mode: str, previous_prompt: int, next_prompt: int, minimum: int,
                   maximum: int, use_prefix: bool = False, custom_json_path: str = "",
                   positive_mode: str = "Off", positive_text: str = "",
                   negative_mode: str = "Off", negative_text: str = "", unique_id=None):
        """Same as parent but also returns UI data to display on the node."""
        result = super().load_style(mode, previous_prompt, next_prompt, minimum, maximum, use_prefix, custom_json_path=custom_json_path, unique_id=unique_id)

        positive = result[0] if result[0] else "(empty)"
        prompt_num = result[6]
        name = result[7]

        display_lines = []
        if name:
            display_lines.append(f"#{prompt_num}: {name}")
        else:
            display_lines.append(f"#{prompt_num}")
        display_lines.append("")
        display_lines.append(positive[:500] + "..." if len(positive) > 500 else positive)

        display_text = "\n".join(display_lines)

        return {"ui": {"text": [display_text]}, "result": result}


# API routes for styles editor
def setup_styles_api():
    """Register API routes for the styles editor modal."""
    try:
        data_dir = Path(__file__).parent.parent / "data"
        default_styles_file = data_dir / "styles.json"

        def _resolve_styles_file(request):
            """Get the styles file path, using custom path from query param if provided.

            Uses the same normalization as the node loader so the editor always targets
            the file the node will actually read.
            """
            return _normalize_styles_path(request.query.get('path', '')) or default_styles_file

        def _ensure_parent_dir(file_path):
            """Create parent directory if it doesn't exist."""
            os.makedirs(file_path.parent, exist_ok=True)

        @PromptServer.instance.routes.get("/api/rmautomation/styles")
        async def get_styles(request):
            try:
                target = _resolve_styles_file(request)
                if not target.exists():
                    return web.json_response({"styles": []})
                with open(target, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                return web.json_response(data)
            except Exception as e:
                return web.json_response({"error": str(e)}, status=500)

        @PromptServer.instance.routes.post("/api/rmautomation/styles")
        async def save_styles(request):
            try:
                data = await request.json()
                target = _resolve_styles_file(request)
                _ensure_parent_dir(target)
                with open(target, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                return web.json_response({"success": True})
            except Exception as e:
                return web.json_response({"error": str(e)}, status=500)

        @PromptServer.instance.routes.get("/api/rmautomation/styles/{number}")
        async def get_style(request):
            try:
                number = int(request.match_info['number'])
                target = _resolve_styles_file(request)
                if not target.exists():
                    return web.json_response({"error": "Styles file not found"}, status=404)
                with open(target, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                for style in data.get('styles', []):
                    if style.get('number') == number:
                        return web.json_response(style)
                return web.json_response({"error": "Style not found"}, status=404)
            except Exception as e:
                return web.json_response({"error": str(e)}, status=500)

        @PromptServer.instance.routes.put("/api/rmautomation/styles/{number}")
        async def update_style(request):
            try:
                number = int(request.match_info['number'])
                new_style = await request.json()
                new_style['number'] = number

                target = _resolve_styles_file(request)
                if not target.exists():
                    data = {"styles": []}
                else:
                    with open(target, 'r', encoding='utf-8') as f:
                        data = json.load(f)

                styles = data.get('styles', [])
                found = False
                for i, style in enumerate(styles):
                    if style.get('number') == number:
                        styles[i] = new_style
                        found = True
                        break

                if not found:
                    styles.append(new_style)
                    styles.sort(key=lambda x: x.get('number', 0))

                data['styles'] = styles
                _ensure_parent_dir(target)
                with open(target, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)

                return web.json_response({"success": True})
            except Exception as e:
                return web.json_response({"error": str(e)}, status=500)

        @PromptServer.instance.routes.delete("/api/rmautomation/styles/{number}")
        async def delete_style(request):
            try:
                number = int(request.match_info['number'])
                target = _resolve_styles_file(request)
                if not target.exists():
                    return web.json_response({"error": "Styles file not found"}, status=404)

                with open(target, 'r', encoding='utf-8') as f:
                    data = json.load(f)

                styles = [s for s in data.get('styles', []) if s.get('number') != number]
                data['styles'] = styles

                with open(target, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)

                return web.json_response({"success": True})
            except Exception as e:
                return web.json_response({"error": str(e)}, status=500)

        @PromptServer.instance.routes.post("/api/rmautomation/styles/import")
        async def import_styles(request):
            """Import styles from uploaded JSON with replace or append mode."""
            try:
                req_data = await request.json()
                imported_styles = req_data.get('styles', [])
                mode = req_data.get('mode', 'append')

                if not imported_styles:
                    return web.json_response({"error": "No styles provided"}, status=400)

                target = _resolve_styles_file(request)
                _ensure_parent_dir(target)

                if mode == 'replace':
                    for i, style in enumerate(imported_styles):
                        if 'number' not in style:
                            style['number'] = i + 1
                    imported_styles.sort(key=lambda x: x.get('number', 0))
                    data = {"styles": imported_styles}
                else:
                    if target.exists():
                        with open(target, 'r', encoding='utf-8') as f:
                            data = json.load(f)
                    else:
                        data = {"styles": []}

                    existing_styles = data.get('styles', [])

                    max_number = 0
                    for style in existing_styles:
                        num = style.get('number', 0)
                        if num > max_number:
                            max_number = num

                    for i, style in enumerate(imported_styles):
                        style['number'] = max_number + i + 1

                    existing_styles.extend(imported_styles)
                    existing_styles.sort(key=lambda x: x.get('number', 0))
                    data['styles'] = existing_styles

                with open(target, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)

                return web.json_response({"success": True, "count": len(imported_styles)})
            except Exception as e:
                print(f"[RMAutomation] Import error: {e}")
                return web.json_response({"error": str(e)}, status=500)

        print("[RMAutomation] Styles API routes registered")
    except Exception as e:
        print(f"[RMAutomation] Could not register styles API routes: {e}")


# Initialize API routes
setup_styles_api()


NODE_CLASS_MAPPINGS = {
    "RMStylesFull": RMStylesFull,
    "RMStylesFullDisplay": RMStylesFullDisplay,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "RMStylesFull": "RM Styles Full",
    "RMStylesFullDisplay": "RM Styles Full (Display)",
}
