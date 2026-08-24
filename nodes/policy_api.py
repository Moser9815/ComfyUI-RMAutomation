"""
HTTP routes backing the Content Policy modal editor.

Kept separate from content_policy.py so the enforcement logic stays importable and
testable with no aiohttp/ComfyUI dependency.

The editor never sees a term list this code invented - it reads and writes the same three
files the policy loads from, and preserves each file's instructional header on save.
"""

import os

from . import content_policy as cp

FILES = {
    "blocked": cp.BLOCKED_FILE,
    "allowed": cp.ALLOWED_FILE,
    "context": cp.CONTEXT_FILE,
}


def _split_header(path):
    """
    Return (header_lines, entry_lines).

    The leading comment block documents the file's own format and is the only thing
    telling a future reader what '!' and '/regex/' mean. Saving from the editor must not
    silently eat it, so it is captured and written back verbatim.
    """
    if not os.path.isfile(path):
        return [], []
    header, entries, in_header = [], [], True
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.rstrip("\n")
            stripped = line.strip()
            if in_header and (stripped.startswith("#") or not stripped):
                header.append(line)
                continue
            in_header = False
            if stripped and not stripped.startswith("#"):
                entries.append(stripped)
    return header, entries


def _classify(entry):
    """Split a blocked-list entry into its severity and bare value for the UI."""
    if entry.startswith("!"):
        return {"value": entry[1:].strip(), "severity": "always"}
    if len(entry) > 1 and entry.startswith("/") and entry.endswith("/"):
        return {"value": entry[1:-1], "severity": "pattern"}
    return {"value": entry, "severity": "contextual"}


def _serialise(item):
    sev = item.get("severity", "contextual")
    val = (item.get("value") or "").strip()
    if not val:
        return None
    if sev == "always":
        return "!" + val
    if sev == "pattern":
        return "/" + val + "/"
    return val


def read_all():
    out = {}
    for key, path in FILES.items():
        _, entries = _split_header(path)
        if key == "blocked":
            out[key] = [_classify(e) for e in entries]
        else:
            out[key] = [{"value": e} for e in entries]
    return out


def write_all(payload):
    """
    Persist all three lists. Validates before touching disk so a rejected save leaves the
    previous policy fully intact rather than half-written.
    """
    staged = {}
    for key, path in FILES.items():
        items = payload.get(key)
        if items is None:
            continue
        lines = []
        for item in items:
            line = _serialise(item) if key == "blocked" else (item.get("value") or "").strip()
            if line and line not in lines:
                lines.append(line)
        staged[key] = (path, lines)

    # Dry-run the parse and the allowlist safety check against what we are about to write,
    # so an invalid ruleset is rejected before any file is touched.
    def staged_lines(key):
        return staged[key][1] if key in staged else _split_header(FILES[key])[1]

    probe = {
        "always": [], "contextual": [], "patterns": [],
        "allowed": list(staged_lines("allowed")),
        "context": list(staged_lines("context")),
    }
    import re
    for entry in staged_lines("blocked"):
        if entry.startswith("!"):
            probe["always"].append(entry[1:].strip())
        elif len(entry) > 1 and entry.startswith("/") and entry.endswith("/"):
            body = entry[1:-1]
            try:
                re.compile(body)
            except re.error as err:
                raise ValueError("Invalid pattern /%s/ - %s" % (body, err))
            probe["patterns"].append(body)
        else:
            probe["contextual"].append(entry)
    cp._validate_allowlist(probe)   # raises RuntimeError with a readable message

    for key, (path, lines) in staged.items():
        header, _ = _split_header(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            if header:
                fh.write("\n".join(header).rstrip() + "\n\n")
            for line in lines:
                fh.write(line + "\n")

    cp._cache = None   # force reload on next generation
    return {k: len(v[1]) for k, v in staged.items()}


def test_prompt(text):
    """Run a candidate prompt through the live policy and describe what would happen."""
    score, reasons = cp.evaluate(text, "")
    positive, _neg, _mot, status = cp.enforce("test", text, "", "")
    return {
        "status": status,
        "score": score,
        "threshold": cp.THRESHOLD,
        "reasons": reasons,
        "result": positive,
        "subject_level": cp.is_subject_level(text, ""),
    }


def register_routes():
    """Attach routes to ComfyUI's server. Safe to call more than once."""
    try:
        from aiohttp import web
        from server import PromptServer
    except Exception:
        return

    routes = PromptServer.instance.routes

    @routes.get("/api/rmautomation/policy")
    async def _get(_request):
        try:
            return web.json_response({"ok": True, "lists": read_all()})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    @routes.put("/api/rmautomation/policy")
    async def _put(request):
        try:
            payload = await request.json()
            counts = write_all(payload)
            return web.json_response({"ok": True, "counts": counts})
        except (ValueError, RuntimeError) as err:
            # Validation failure - the client shows this verbatim, so it must read well.
            return web.json_response({"ok": False, "error": str(err)}, status=400)
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)

    @routes.post("/api/rmautomation/policy/test")
    async def _test(request):
        try:
            payload = await request.json()
            return web.json_response({"ok": True, **test_prompt(payload.get("text", ""))})
        except Exception as err:
            return web.json_response({"ok": False, "error": str(err)}, status=500)
