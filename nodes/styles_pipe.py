"""
RM Styles Pipe - Style pipe input/output nodes.
"""

import os
import glob
import time
from .styles_full import RMStylesFull, OVERRIDE_MODES
from .progress_reporter import send_progress, ensure_preview_dir, PREVIEW_DIR


class RMStylesPipe(RMStylesFull):
    """
    Same as RMStylesFull but outputs a pipe tuple for easy data passing.
    The pipe contains all style data in a single output (without PDXL prefixes).
    """

    RETURN_TYPES = ("RM_STYLES_PIPE",)
    RETURN_NAMES = ("Styles Pipe",)
    OUTPUT_NODE = True  # Required for onExecuted JS callback to fire

    @classmethod
    def INPUT_TYPES(cls):
        """Override to remove use_prefix - that's handled at the PipeOut node."""
        return {
            "required": {
                "mode": (["Manual", "Random", "Increment", "Decrement"],),
                "previous_prompt": ("INT", {"default": 1, "min": 1, "max": 9999}),
                "next_prompt": ("INT", {"default": 1, "min": 1, "max": 9999}),
                "minimum": ("INT", {"default": 1, "min": 1, "max": 9999}),
                "maximum": ("INT", {"default": 100, "min": 1, "max": 9999}),
                "custom_json_path": ("STRING", {"default": ""}),
            },
            # Mirrors RMStylesFull. This class defines INPUT_TYPES from scratch rather than
            # extending the parent's, so the override widgets have to be repeated here or
            # the pipe node - the one actually used in workflows - would not show them.
            "optional": {
                "positive_mode": (OVERRIDE_MODES, {
                    "default": "Off",
                    "tooltip": "Off: use the style's positive as-is.\n"
                               "Prepend/Append: add your text around it.\n"
                               "Replace: ignore the style library entirely and use only your text."
                }),
                "positive_text": ("STRING", {"default": "", "multiline": True,
                    "tooltip": "Text applied to the positive prompt, per the mode above."}),
                "negative_mode": (OVERRIDE_MODES, {
                    "default": "Off",
                    "tooltip": "Off: use the style's negative as-is.\n"
                               "Prepend/Append: add your text around it.\n"
                               "Replace: use only your text for the negative."
                }),
                "negative_text": ("STRING", {"default": "", "multiline": True,
                    "tooltip": "Text applied to the negative prompt, per the mode above."}),
            },
            "hidden": {
                "unique_id": "UNIQUE_ID",
            }
        }

    def load_style(self, mode: str, previous_prompt: int, next_prompt: int, minimum: int,
                   maximum: int, custom_json_path: str = "",
                   positive_mode: str = "Off", positive_text: str = "",
                   negative_mode: str = "Off", negative_text: str = "", unique_id=None):
        """Load style and return as a pipe tuple (without prefixes)."""
        # --- Progress Start: clear previews and notify viewer ---
        try:
            ensure_preview_dir()
            for f in glob.glob(os.path.join(PREVIEW_DIR, "preview_*.jpg")):
                try:
                    os.remove(f)
                except Exception:
                    pass
            send_progress({
                "event": "workflow_start",
                "workflow_name": "Generation",
                "timestamp": time.time(),
            })
        except Exception as e:
            print(f"[RMProgress] Error sending workflow_start: {e}")

        result = super().load_style(
            mode, previous_prompt, next_prompt, minimum, maximum, use_prefix=False,
            custom_json_path=custom_json_path,
            positive_mode=positive_mode, positive_text=positive_text,
            negative_mode=negative_mode, negative_text=negative_text,
            unique_id=unique_id)

        # Append the content-policy outcome as element 8. Appending rather than inserting
        # keeps every existing index valid, so RMStylesPipeOut and any workflow reading
        # styles_pipe[0..7] is unaffected. Consumers must length-check before reading it.
        # RM_STYLES_PIPE is now:
        #   0 Positive  1 Negative  2 Motion  3 ImageLoras  4 MotionHigh
        #   5 MotionLow 6 Number    7 Name    8 PolicyStatus ('clean'|'sanitized'|'blocked')
        result = tuple(result) + (getattr(self, "_last_policy", "clean"),)
        return (result,)


class RMStylesPipeOut:
    """
    Unpack an RM_STYLES_PIPE into individual outputs.
    Optionally apply PDXL (Pony) quality tags to positive/negative prompts.
    """

    # PDXL quality prefixes (Pony Diffusion XL style tags)
    PDXL_POSITIVE_PREFIX = (
        "score_9, score_8_up, score_7_up, score_6_up, score_5_up, score_4_up"
    )
    PDXL_NEGATIVE_PREFIX = (
        "score_6, score_5, score_4, score_3, score_2, score_1, "
        "source_pony, source_furry, low quality, bad quality, ugly, worst quality"
    )

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "styles_pipe": ("RM_STYLES_PIPE",),
            },
            "optional": {
                "Toggle Pony Tags": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "Add PDXL (Pony) quality tags to positive/negative prompts"
                }),
            }
        }

    CATEGORY = "RMAutomation/Styles"
    RETURN_TYPES = ("STRING", "STRING", "STRING", "STRING", "STRING", "STRING", "INT", "STRING")
    RETURN_NAMES = ("Positive", "Negative", "Motion Prompt", "Image Loras", "Motion Loras High", "Motion Loras Low", "Prompt Number", "Prompt Name")
    FUNCTION = "unpack"

    def unpack(self, styles_pipe, **kwargs):
        """Unpack the styles pipe tuple into individual outputs."""
        toggle_pony_tags = kwargs.get("Toggle Pony Tags", False)

        if styles_pipe is None:
            return ("", "", "", "", "", "", 0, "")

        # Unpack the first 8 slots and IGNORE anything beyond them.
        #
        # A fixed-arity unpack here breaks the moment the pipe grows: element 8 (the
        # content-policy status) was appended on the assumption that leaving indices 0-7
        # untouched was enough, and it is not - `a, b, ... = seq` fails on extra elements
        # regardless of what those elements are. Slicing makes this node indifferent to
        # pipe length, so the next field added upstream cannot break it again.
        if len(styles_pipe) < 8:
            raise ValueError(
                "RM_STYLES_PIPE has %d elements, expected at least 8. "
                "Reconnect the RM Styles Pipe node." % len(styles_pipe)
            )
        positive, negative, motion, image_loras, motion_high, motion_low, prompt_num, prompt_name = styles_pipe[:8]

        # Apply PDXL prefixes if requested
        if toggle_pony_tags:
            if positive:
                positive = f"{self.PDXL_POSITIVE_PREFIX}, {positive}"
            else:
                positive = self.PDXL_POSITIVE_PREFIX

            if negative:
                negative = f"{self.PDXL_NEGATIVE_PREFIX}, {negative}"
            else:
                negative = self.PDXL_NEGATIVE_PREFIX

        return (positive, negative, motion, image_loras, motion_high, motion_low, prompt_num, prompt_name)


NODE_CLASS_MAPPINGS = {
    "RMStylesPipe": RMStylesPipe,
    "RMStylesPipeOut": RMStylesPipeOut,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "RMStylesPipe": "RM Styles Pipe",
    "RMStylesPipeOut": "RM Styles Pipe Out",
}
