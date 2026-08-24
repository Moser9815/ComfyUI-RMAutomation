"""
RM Lineage - shared helpers for recording how one saved image led to another.

Every image saved by this pack carries a small set of `rm_*` PNG tEXt chunks describing
where it sits in the run that produced it. The Playground Viewer reads them back and
renders a lineage panel (see Viewer/server/metadata.ts and .claude/PLAN-image-lineage.md).

The chunk contract - keep this in sync with the viewer's parser:

    rm_run_id     str   ComfyUI prompt_id for the execution. Groups siblings.
    rm_parent     str   JSON array of "<folder>/<filename>". [] = root, >1 = merge.
    rm_step       int   Display order. Sparse (0,10,20) so steps can be inserted later.
    rm_step_name  str   "Base", "Refine", "Upscale 4x" - the panel label.
    rm_role       str   "intermediate" (hidden from the grid) or "final" (shown).
    rm_variant    int   Index among siblings from the same save (batch index).
    rm_branch     str   Optional human label when a run forks. Display only.

rm_parent carries the structure; rm_step only orders the display. A run is a tree, not a
list - ordering by step alone breaks the moment a graph forks into two finals.
"""

import json
import os
import uuid

# Root that "<folder>/<filename>" parent references are relative to. Only images saved
# inside this tree can participate in lineage, because that is all the viewer indexes.
PLAYGROUND_IMAGES_DIR = r"C:\Users\rober\Playground\Images"

ROLE_FINAL = "final"
ROLE_INTERMEDIATE = "intermediate"


def current_run_id() -> str:
    """
    The ComfyUI prompt_id for the execution in flight.

    main.py sets `server_instance.last_prompt_id = prompt_id` before running the graph, so
    every save node in one execution reads the same value with no coordination between them.
    ComfyUI-Moser/nodes/live_preview.py already relies on this in this same install.

    Falls back to a uuid so the node still works headless or under an API-only runner - a
    unique-per-save id degrades to "no siblings found", which is correct-but-empty rather
    than wrong.
    """
    try:
        from server import PromptServer

        instance = getattr(PromptServer, "instance", None)
        run_id = getattr(instance, "last_prompt_id", None) if instance else None
        if run_id:
            return str(run_id)
    except Exception:
        pass
    return "local-%s" % uuid.uuid4()


def to_ref(filepath: str):
    """
    Convert an absolute path to the "<folder>/<filename>" reference the viewer indexes by.

    Returns None for anything outside PLAYGROUND_IMAGES_DIR - a reference the viewer cannot
    resolve is worse than no reference, because it renders as a broken step in the panel.
    """
    if not filepath:
        return None
    try:
        rel = os.path.relpath(os.path.abspath(filepath), PLAYGROUND_IMAGES_DIR)
    except ValueError:
        # Different drive on Windows - relpath raises rather than returning something useless.
        return None
    if rel.startswith(".."):
        return None
    parts = rel.replace("\\", "/").split("/")
    if len(parts) != 2:
        # Deeper nesting than <prompt>/<file> is not part of the indexed layout.
        return None
    return "/".join(parts)


def parse_parent_input(raw) -> list:
    """
    Normalise whatever arrived on a `parent_path` input into a list of refs.

    Accepts the JSON array this pack emits, a bare path string for hand-wired graphs, or a
    list. Anything unparseable yields [] - a missing link is recoverable, a wrong one is not.
    """
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        candidates = list(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                candidates = parsed if isinstance(parsed, list) else [parsed]
            except (ValueError, TypeError):
                candidates = [text]
        else:
            candidates = [text]
    else:
        return []

    refs = []
    for entry in candidates:
        if not isinstance(entry, str) or not entry.strip():
            continue
        entry = entry.strip()
        # Already a "<folder>/<filename>" ref? Keep it. Otherwise try to make one.
        ref = entry if _looks_like_ref(entry) else to_ref(entry)
        if ref:
            refs.append(ref)
    return refs


def _looks_like_ref(value: str) -> bool:
    if os.path.isabs(value) or "\\" in value:
        return False
    parts = value.split("/")
    return len(parts) == 2 and bool(parts[0]) and bool(parts[1])


def resolve_parents(parent_refs: list, image_count: int, index: int) -> list:
    """
    Decide which parent(s) the image at `index` of a batch of `image_count` derives from.

    | incoming | outgoing | behaviour                                          |
    |----------|----------|----------------------------------------------------|
    | N        | N        | positional: out[i] <- in[i]                        |
    | N        | 1        | merge: the single output records all N parents     |
    | 1        | N        | fan-out: every output records the one parent       |
    | other    |          | no parent, and say so on stdout                    |

    On an unmatchable mismatch we record nothing. A missing link shows up immediately as a
    step that isn't there; a wrong link renders as a confident, plausible, incorrect chain.
    """
    count = len(parent_refs)
    if count == 0:
        return []
    if count == image_count:
        return [parent_refs[index]]
    if image_count == 1:
        return list(parent_refs)
    if count == 1:
        return [parent_refs[0]]
    print(
        "[RMLineage] %d parent refs for %d images - cannot match positionally, "
        "recording no parent for this save." % (count, image_count)
    )
    return []


def write_chunks(
    metadata,
    run_id: str,
    parents: list,
    step: int,
    step_name: str,
    role: str,
    variant: int,
    branch: str = "",
):
    """Attach the rm_* chunk set to a PngInfo object."""
    metadata.add_text("rm_run_id", str(run_id))
    metadata.add_text("rm_parent", json.dumps(parents or []))
    metadata.add_text("rm_step", str(int(step)))
    metadata.add_text("rm_role", role if role in (ROLE_FINAL, ROLE_INTERMEDIATE) else ROLE_FINAL)
    metadata.add_text("rm_variant", str(int(variant)))
    if step_name:
        metadata.add_text("rm_step_name", str(step_name))
    if branch:
        metadata.add_text("rm_branch", str(branch))
