"""
RM Load Image Tracked - load a previously generated image and keep its identity.

This is the other half of cross-run lineage. Load a finished image from Playground\\Images,
wire `saved_path` into a save node's `parent_path`, and the new image's chain reaches back
into the run that produced the original - even if that was weeks ago.

Path accepts either form:
    47/47_20260807_020924.png                        (ref, relative to Playground\\Images)
    C:\\Users\\rober\\Playground\\Images\\47\\47_...png  (absolute)

Loading an image from outside Playground\\Images still works - you just get an empty
saved_path, because the viewer has no id for a file it does not index. That degrades to
"no ancestors", which is honest, rather than to a broken step in the panel.
"""

import os

import numpy as np
import torch
from PIL import Image, ImageOps

from .lineage import PLAYGROUND_IMAGES_DIR, to_ref


class RMLoadImageTracked:
    """Load an image by path and emit the lineage ref alongside it."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "path": ("STRING", {"default": "", "placeholder": "47/47_20260807_020924.png"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "STRING")
    RETURN_NAMES = ("image", "mask", "saved_path")
    FUNCTION = "load"
    CATEGORY = "RMAutomation/Image"

    @staticmethod
    def _resolve(path: str) -> str:
        path = (path or "").strip().strip('"')
        if not path:
            raise ValueError("RMLoadImageTracked: path is empty")
        if os.path.isabs(path):
            return path
        return os.path.join(PLAYGROUND_IMAGES_DIR, path.replace("/", os.sep))

    def load(self, path):
        filepath = self._resolve(path)
        if not os.path.isfile(filepath):
            raise FileNotFoundError("RMLoadImageTracked: no such image: %s" % filepath)

        img = Image.open(filepath)
        img = ImageOps.exif_transpose(img)

        rgb = img.convert("RGB")
        image = torch.from_numpy(np.array(rgb).astype(np.float32) / 255.0)[None, ]

        if "A" in img.getbands():
            alpha = np.array(img.getchannel("A")).astype(np.float32) / 255.0
            mask = 1.0 - torch.from_numpy(alpha)
        else:
            mask = torch.zeros((64, 64), dtype=torch.float32, device="cpu")

        ref = to_ref(filepath) or ""
        if not ref:
            print(
                "[RMLoadImageTracked] %s is outside %s - loaded without a lineage ref"
                % (filepath, PLAYGROUND_IMAGES_DIR)
            )

        return (image, mask.unsqueeze(0), ref)

    @classmethod
    def IS_CHANGED(cls, path):
        # Re-run when the file on disk changes; a path string alone would cache forever.
        try:
            return os.path.getmtime(cls._resolve(path))
        except Exception:
            return float("nan")

    @classmethod
    def VALIDATE_INPUTS(cls, path):
        try:
            filepath = cls._resolve(path)
        except ValueError as err:
            return str(err)
        if not os.path.isfile(filepath):
            return "No such image: %s" % filepath
        return True


NODE_CLASS_MAPPINGS = {
    "RMLoadImageTracked": RMLoadImageTracked,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "RMLoadImageTracked": "RM Load Image (tracked)",
}
