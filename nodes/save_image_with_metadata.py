"""
RM Save Image With Metadata - Save images with workflow metadata using RM_STYLES_PIPE.
"""

import os
from PIL import Image, ImageDraw
import numpy as np
import json
from PIL.PngImagePlugin import PngInfo
from datetime import datetime

# Corner marker drawn on images whose prompt the content policy altered. Small and muted
# on purpose - it is a provenance mark for you, not a censorship bar. The metadata chunk
# is the authoritative record; the pixel mark just makes it visible while scrolling a grid.
MARK_SIZE = 26          # px on the long edge of the triangle, scaled up for large images
MARK_INSET = 10
MARK_COLOURS = {
    # (fill, outline) - amber for a sanitized prompt, red for a fully blocked one
    "sanitized": ((255, 176, 32, 210), (40, 24, 0, 230)),
    "blocked": ((255, 72, 72, 225), (48, 0, 0, 235)),
}


def _draw_policy_mark(img, status):
    """
    Stamp a small triangle in the bottom-right corner. Returns a new image.

    Composited through an RGBA overlay rather than drawn directly, so the mark can be
    semi-transparent and sit over any background without a hard edge.
    """
    if status not in MARK_COLOURS:
        return img

    fill, outline = MARK_COLOURS[status]
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Scale with the image so the mark stays legible on a 4x upscale but never dominates
    # a small one.
    size = max(MARK_SIZE, int(min(base.size) * 0.022))
    inset = max(MARK_INSET, int(min(base.size) * 0.009))
    x1, y1 = base.size[0] - inset, base.size[1] - inset
    draw.polygon([(x1 - size, y1), (x1, y1), (x1, y1 - size)], fill=fill, outline=outline)

    return Image.alpha_composite(base, overlay).convert("RGB")

from .lineage import (
    ROLE_FINAL,
    ROLE_INTERMEDIATE,
    current_run_id,
    parse_parent_input,
    resolve_parents,
    to_ref,
    write_chunks,
)


class RMSaveImageWithMetadata:
    """
    Save images with metadata using RM_STYLES_PIPE.
    RM_STYLES_PIPE order: Positive, Negative, Motion, Image Loras, Motion High, Motion Low, Prompt Number, Prompt Name

    Optionally records lineage (see nodes/lineage.py). Every lineage input is optional and
    defaulted, so a graph built before lineage existed behaves exactly as it did.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "styles_pipe": ("RM_STYLES_PIPE",),
                "destination": (["Sketchbook", "Playground"],),
                "plot": (["yes", "no", "both"],),
            },
            "optional": {
                "step_name": ("STRING", {"default": ""}),
                "step_index": ("INT", {"default": 0, "min": 0, "max": 9999}),
                "role": ([ROLE_FINAL, ROLE_INTERMEDIATE], {"default": ROLE_FINAL}),
                "branch": ("STRING", {"default": ""}),
                "parent_path": ("STRING", {"default": "", "forceInput": True}),
            },
            "hidden": {
                "prompt": "PROMPT",
                "extra_pnginfo": "EXTRA_PNGINFO",
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("saved_paths",)
    FUNCTION = "save_image"
    OUTPUT_NODE = True
    CATEGORY = "RMAutomation/Image"

    def save_image(
        self,
        images,
        styles_pipe,
        destination,
        plot,
        step_name="",
        step_index=0,
        role=ROLE_FINAL,
        branch="",
        parent_path="",
        prompt=None,
        extra_pnginfo=None,
    ):
        if images is None or images.shape[0] == 0:
            print("[RMSaveImage] No images provided")
            return ("[]",)

        # RM_STYLES_PIPE: Positive, Negative, Motion, ImageLoras, MotionHigh, MotionLow, Number, Name
        positive_prompt = styles_pipe[0] or ""
        negative_prompt = styles_pipe[1] or ""
        motion_prompt = styles_pipe[2] or ""
        prompt_number = styles_pipe[6]
        prompt_name = styles_pipe[7] or ""
        # Element 8 is appended by RMStylesPipe. Length-checked because a workflow built
        # before the content policy existed still supplies an 8-element pipe.
        policy_status = styles_pipe[8] if len(styles_pipe) > 8 else "clean"

        base_dirs = {
            "Sketchbook": r"C:\Users\rober\OneDrive\Documents\Sketchbook",
            "Playground": r"C:\Users\rober\Playground"
        }
        base_dir = base_dirs[destination]

        is_intermediate = role == ROLE_INTERMEDIATE

        # An intermediate in the contact sheet defeats the point of contact sheets - every
        # step of every run would land there. Lineage steps live in the Images tree only.
        if is_intermediate and plot != "no":
            print("[RMSaveImage] role=intermediate - forcing plot=no")
            plot = "no"

        save_dirs = []
        if plot in ["yes", "both"]:
            save_dirs.append(os.path.join(base_dir, "Contact Sheets"))
        if plot in ["no", "both"]:
            save_dirs.append(os.path.join(base_dir, "Images", str(prompt_number)))

        for save_dir in save_dirs:
            os.makedirs(save_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_id = current_run_id()
        parent_refs = parse_parent_input(parent_path)
        count = images.shape[0]
        saved_refs = []

        for i in range(count):
            # Intermediates get a _s<step> suffix so they sort beside their final on disk and
            # are identifiable in Explorer without opening them.
            suffix = "_%03d" % i if count > 1 else ""
            step_suffix = "_s%d" % int(step_index) if is_intermediate else ""
            filename = "%s_%s%s%s.png" % (prompt_number, timestamp, step_suffix, suffix)

            img = Image.fromarray(np.clip(255. * images[i].cpu().numpy(), 0, 255).astype(np.uint8))
            img = _draw_policy_mark(img, policy_status)

            metadata = PngInfo()
            if prompt is not None:
                metadata.add_text("prompt", json.dumps(prompt))
            if extra_pnginfo is not None:
                for k, v in extra_pnginfo.items():
                    metadata.add_text(k, json.dumps(v))

            # The prompt TEXT is not recoverable from the workflow graph: CLIPTextEncode's
            # `text` input is a LINK to RMStylesPipeOut, resolved from styles.json at
            # execution time, so the literal string exists nowhere in the saved graph.
            # Write the resolved strings explicitly. The Playground Viewer reads
            # image_positive_prompt directly (see Viewer server/metadata.ts).
            if positive_prompt:
                metadata.add_text("image_positive_prompt", positive_prompt)
            if negative_prompt:
                metadata.add_text("image_negative_prompt", negative_prompt)
            if motion_prompt:
                metadata.add_text("motion_positive_prompt", motion_prompt)
            if prompt_name:
                metadata.add_text("prompt_name", str(prompt_name))
            metadata.add_text("prompt_number", str(prompt_number))

            # Authoritative record of the policy outcome. The pixel mark can be cropped
            # off; this cannot, short of deliberately rewriting the file. Only written
            # when something actually happened, so clean images stay unmarked.
            if policy_status != "clean":
                metadata.add_text("rm_policy", policy_status)

            write_chunks(
                metadata,
                run_id=run_id,
                parents=resolve_parents(parent_refs, count, i),
                step=step_index,
                step_name=step_name,
                role=role,
                variant=i,
                branch=branch,
            )

            for save_dir in save_dirs:
                filepath = os.path.join(save_dir, filename)
                img.save(filepath, pnginfo=metadata, optimize=True)
                print(f"[RMSaveImage] Saved: {filepath}")

                # Only the Images tree is indexed by the viewer, so only refs from there are
                # usable as a parent downstream. Contact Sheets copies are not addressable.
                ref = to_ref(filepath)
                if ref and ref not in saved_refs:
                    saved_refs.append(ref)

        # Always a JSON array, even for a single image, so the downstream parser has exactly
        # one shape to handle.
        return (json.dumps(saved_refs),)


NODE_CLASS_MAPPINGS = {
    "RMSaveImageWithMetadata": RMSaveImageWithMetadata,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "RMSaveImageWithMetadata": "RM Save Image With Metadata",
}
