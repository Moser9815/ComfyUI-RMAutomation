"""
RM Save Lineage - save every stage of a linear workflow from a single node.

Wire each stage's image into the next slot (image_1, image_2, ...). Order of the inputs IS
the order of the chain: the last slot is the final, everything before it is an intermediate,
and each stage's parent is the slot before it. No step numbers, no parent wires, no roles.

TRADE-OFF, and it is a real one: ComfyUI runs a node only once ALL of its inputs resolve, so
nothing reaches disk until the whole run finishes. A crash at stage 4 loses stages 1-3, and
all N full-resolution images are held in memory at once. For long or expensive runs use
per-stage RMSaveImageWithMetadata nodes instead - they write as they go.
"""

import json
import os
from datetime import datetime

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from .lineage import (
    ROLE_FINAL,
    ROLE_INTERMEDIATE,
    current_run_id,
    to_ref,
    write_chunks,
)

# Steps are numbered sparsely so a stage can be inserted between two later without
# renumbering anything that already exists on disk.
STEP_STRIDE = 10


class FlexibleImageInputType(dict):
    """Accepts dynamic image_N inputs. Same pattern as make_image_batch.py."""

    def __init__(self):
        super().__init__({"image_1": ("IMAGE",)})

    def __getitem__(self, key):
        if key in dict.keys(self):
            return dict.__getitem__(self, key)
        if key.startswith("image_"):
            return ("IMAGE",)
        return ("*",)

    def __contains__(self, key):
        if key in dict.keys(self):
            return True
        if key.startswith("image_"):
            return True
        return False


class RMSaveLineage:
    """Save an ordered chain of stages, recording lineage between them automatically."""

    @classmethod
    def INPUT_TYPES(cls):
        optional = FlexibleImageInputType()
        optional["step_names"] = (
            "STRING",
            {
                "multiline": True,
                "default": "",
                "placeholder": "One name per line, matching image_1, image_2, ...",
            },
        )
        return {
            "required": {
                "styles_pipe": ("RM_STYLES_PIPE",),
                "destination": (["Sketchbook", "Playground"],),
                "plot": (["yes", "no", "both"],),
            },
            "optional": optional,
            "hidden": {
                "prompt": "PROMPT",
                "extra_pnginfo": "EXTRA_PNGINFO",
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("saved_paths",)
    FUNCTION = "save_chain"
    OUTPUT_NODE = True
    CATEGORY = "RMAutomation/Image"

    def save_chain(
        self,
        styles_pipe,
        destination,
        plot,
        step_names="",
        prompt=None,
        extra_pnginfo=None,
        **kwargs,
    ):
        stages = self._collect_stages(kwargs)
        if not stages:
            print("[RMSaveLineage] No images wired - nothing to save")
            return ("[]",)

        positive_prompt = styles_pipe[0] or ""
        negative_prompt = styles_pipe[1] or ""
        motion_prompt = styles_pipe[2] or ""
        prompt_number = styles_pipe[6]
        prompt_name = styles_pipe[7] or ""

        base_dirs = {
            "Sketchbook": r"C:\Users\rober\OneDrive\Documents\Sketchbook",
            "Playground": r"C:\Users\rober\Playground",
        }
        base_dir = base_dirs[destination]

        images_dir = os.path.join(base_dir, "Images", str(prompt_number))
        os.makedirs(images_dir, exist_ok=True)

        # The final is the only stage eligible for a contact sheet.
        sheet_dir = None
        if plot in ("yes", "both"):
            sheet_dir = os.path.join(base_dir, "Contact Sheets")
            os.makedirs(sheet_dir, exist_ok=True)
        write_images_dir = plot in ("no", "both")

        names = [line.strip() for line in (step_names or "").splitlines()]
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_id = current_run_id()

        last_index = len(stages) - 1
        prev_refs = []
        all_refs = []

        for stage_index, (slot, batch) in enumerate(stages):
            is_final = stage_index == last_index
            role = ROLE_FINAL if is_final else ROLE_INTERMEDIATE
            step = stage_index * STEP_STRIDE
            step_name = names[stage_index] if stage_index < len(names) and names[stage_index] else "Step %d" % (stage_index + 1)

            count = int(batch.shape[0])
            stage_refs = []

            for i in range(count):
                suffix = "_%03d" % i if count > 1 else ""
                step_suffix = "" if is_final else "_s%d" % step
                filename = "%s_%s%s%s.png" % (prompt_number, timestamp, step_suffix, suffix)

                img = Image.fromarray(
                    np.clip(255. * batch[i].cpu().numpy(), 0, 255).astype(np.uint8)
                )

                metadata = PngInfo()
                if prompt is not None:
                    metadata.add_text("prompt", json.dumps(prompt))
                if extra_pnginfo is not None:
                    for k, v in extra_pnginfo.items():
                        metadata.add_text(k, json.dumps(v))

                if positive_prompt:
                    metadata.add_text("image_positive_prompt", positive_prompt)
                if negative_prompt:
                    metadata.add_text("image_negative_prompt", negative_prompt)
                if motion_prompt:
                    metadata.add_text("motion_positive_prompt", motion_prompt)
                if prompt_name:
                    metadata.add_text("prompt_name", str(prompt_name))
                metadata.add_text("prompt_number", str(prompt_number))

                write_chunks(
                    metadata,
                    run_id=run_id,
                    parents=self._parents_for(prev_refs, count, i),
                    step=step,
                    step_name=step_name,
                    role=role,
                    variant=i,
                )

                targets = []
                if write_images_dir:
                    targets.append(os.path.join(images_dir, filename))
                if sheet_dir and is_final:
                    targets.append(os.path.join(sheet_dir, filename))

                for filepath in targets:
                    img.save(filepath, pnginfo=metadata, optimize=True)
                    print("[RMSaveLineage] %s (%s): %s" % (step_name, role, filepath))
                    ref = to_ref(filepath)
                    if ref and ref not in stage_refs:
                        stage_refs.append(ref)

            prev_refs = stage_refs
            all_refs.extend(stage_refs)

        return (json.dumps(all_refs),)

    @staticmethod
    def _collect_stages(kwargs):
        """Ordered (slot, image_batch) pairs, skipping unwired slots."""
        stages = []
        for key in sorted(
            (k for k in kwargs if k.startswith("image_")),
            key=lambda k: int(k.replace("image_", "")) if k.replace("image_", "").isdigit() else 0,
        ):
            batch = kwargs[key]
            # A slot can be present-but-None when the widget exists and nothing is connected.
            if batch is None or not hasattr(batch, "shape") or batch.shape[0] == 0:
                continue
            stages.append((key, batch))
        return stages

    @staticmethod
    def _parents_for(prev_refs, count, index):
        """Positional when the batch size is stable, merge when the stage collapses to one."""
        if not prev_refs:
            return []
        if len(prev_refs) == count:
            return [prev_refs[index]]
        if count == 1:
            return list(prev_refs)
        if len(prev_refs) == 1:
            return [prev_refs[0]]
        print(
            "[RMSaveLineage] %d parents for %d images - recording no parent for this stage"
            % (len(prev_refs), count)
        )
        return []


NODE_CLASS_MAPPINGS = {
    "RMSaveLineage": RMSaveLineage,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "RMSaveLineage": "RM Save Lineage (multi-stage)",
}
