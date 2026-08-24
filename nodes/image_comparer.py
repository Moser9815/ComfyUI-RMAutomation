"""
RMImageComparer - A/B compare two images behind a draggable slider.

Replaces the one node we used from rgthree-comfy so that pack no longer has to be installed.
rgthree's version is ~480 lines of TypeScript sitting on its own base-node and widget
framework; pulling that in would mean pulling in most of the pack. The comparison itself is
simple, so this is a self-contained implementation: the Python half only hands the frontend
two sets of previews, and js/rm_image_comparer.js does the drawing.

Subclasses PreviewImage so the images land in the temp directory and are cleaned up with the
rest of the previews, rather than accumulating in output/.
"""

from nodes import PreviewImage


class RMImageComparer(PreviewImage):
    """Compares two images in the UI. Both inputs are optional so the node still previews
    something useful when only one side is wired up."""

    FUNCTION = "compare_images"
    CATEGORY = "RMAutomation/image"
    DESCRIPTION = (
        "Compares two images behind a slider. Move the mouse across the node to wipe "
        "between them; click to lock the slider in place, click again to release.\n\n"
        "Both inputs are optional - wire only one and it previews normally. If the inputs "
        "are batches, an index widget appears to step through them."
    )

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {},
            "optional": {
                "image_a": ("IMAGE",),
                "image_b": ("IMAGE",),
            },
            "hidden": {
                "prompt": "PROMPT",
                "extra_pnginfo": "EXTRA_PNGINFO",
            },
        }

    def compare_images(self, image_a=None, image_b=None,
                       filename_prefix="rmautomation.compare.",
                       prompt=None, extra_pnginfo=None):
        result = {"ui": {"a_images": [], "b_images": []}}

        # len() on a tensor gives the batch size; an empty batch would otherwise write a
        # zero-image preview and leave the frontend with a side it cannot draw.
        if image_a is not None and len(image_a) > 0:
            result["ui"]["a_images"] = self.save_images(
                image_a, filename_prefix, prompt, extra_pnginfo
            )["ui"]["images"]

        if image_b is not None and len(image_b) > 0:
            result["ui"]["b_images"] = self.save_images(
                image_b, filename_prefix, prompt, extra_pnginfo
            )["ui"]["images"]

        return result


NODE_CLASS_MAPPINGS = {
    "RMImageComparer": RMImageComparer,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "RMImageComparer": "RM Image Comparer",
}
