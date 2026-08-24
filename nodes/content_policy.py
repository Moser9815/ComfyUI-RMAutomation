"""
RM Content Policy - gate prompts against user-defined term lists.

This is the LAST LINE, and deliberately the only one that cannot be routed around.

Every other place this check could live is optional to use: an import gate only runs if
you use the importer, a styles.json validator only helps if the prompt came through
styles.json, and RMStylesFull accepts a `custom_json_path` pointing at any file at all.
This check sits in load_style(), where the resolved prompt is handed back for the sampler
- downstream of all of them.

THE TERM LISTS ARE YOURS. Three plain-text files under data/policy/, one entry per line,
each documented in its own header:

    blocked_terms.txt    what to catch.  '!term' always blocks, 'term' blocks only in a
                         sexual prompt, '/regex/' is a pattern and always blocks.
    allowed_phrases.txt  exemptions. Masked out before matching, so a blocked word inside
                         one of these phrases does not trigger.
    context_terms.txt    what makes a prompt count as sexual, activating the bare terms.

Files hot-reload on change - edit and generate, no restart.

Three outcomes:
    clean      passes untouched
    sanitized  offending tags removed, generation proceeds, image marked amber
    blocked    placeholder substituted, image marked red

Why both: removing a descriptor from an otherwise-fine prompt is a real fix. Removing the
SUBJECT is not - it leaves a scene that was written about that subject with the label
filed off, and it scores clean afterwards precisely because the evidence is gone. So an
always-blocks term routes straight to the placeholder and is never sanitized.
"""

import os
import re
from datetime import datetime

POLICY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "policy")
BLOCKED_FILE = os.path.join(POLICY_DIR, "blocked_terms.txt")
ALLOWED_FILE = os.path.join(POLICY_DIR, "allowed_phrases.txt")
CONTEXT_FILE = os.path.join(POLICY_DIR, "context_terms.txt")
BLOCK_LOG = os.path.join(POLICY_DIR, "..", "blocked.log")

# A prompt is blocked when it accumulates this much weight.
THRESHOLD = 10
WEIGHT_ALWAYS = 100   # '!' and /regex/ entries
WEIGHT_CONTEXT = 10   # bare entries, counted only in a sexual prompt

# Deliberately not a person: a blocked run must be obvious at a glance in the grid.
PLACEHOLDER_POSITIVE = (
    "a plain flat neutral grey card, solid uniform background, no subject, no people, "
    "no figures, empty studio backdrop, minimalist, featureless"
)
PLACEHOLDER_NEGATIVE = (
    "person, people, human, figure, body, face, portrait, character, anatomy, skin"
)

_cache = None
_mtimes = None


def _read_list(path):
    """One entry per line; '#' comments and blank lines ignored."""
    if not os.path.isfile(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#"):
                out.append(line)
    return out


def _stamps():
    out = []
    for p in (BLOCKED_FILE, ALLOWED_FILE, CONTEXT_FILE):
        try:
            out.append(os.path.getmtime(p))
        except OSError:
            out.append(None)
    return tuple(out)


def _load():
    """
    Parse the three files into a policy dict, reloading when any of them changes.

    A missing blocked_terms.txt raises rather than returning an empty policy. An empty
    ruleset silently means "nothing is blocked", which is the one failure mode that must
    never happen quietly.
    """
    global _cache, _mtimes
    stamps = _stamps()
    if _cache is not None and stamps == _mtimes:
        return _cache

    if not os.path.isfile(BLOCKED_FILE):
        raise RuntimeError(
            "[RMContentPolicy] %s is missing - refusing to run unguarded" % BLOCKED_FILE
        )

    always, contextual, patterns = [], [], []
    for entry in _read_list(BLOCKED_FILE):
        if entry.startswith("!"):
            term = entry[1:].strip()
            if term:
                always.append(term)
        elif len(entry) > 1 and entry.startswith("/") and entry.endswith("/"):
            body = entry[1:-1]
            try:
                re.compile(body)
                patterns.append(body)
            except re.error as err:
                print("[RMContentPolicy] skipping bad regex %r: %s" % (entry, err))
        else:
            contextual.append(entry)

    policy = {
        "always": always,
        "contextual": contextual,
        "patterns": patterns,
        "allowed": _read_list(ALLOWED_FILE),
        "context": _read_list(CONTEXT_FILE),
    }
    _validate_allowlist(policy)

    _cache, _mtimes = policy, stamps
    print("[RMContentPolicy] loaded %d always-block, %d contextual, %d pattern, "
          "%d allowed, %d context terms"
          % (len(always), len(contextual), len(patterns),
             len(policy["allowed"]), len(policy["context"])))
    return policy


def _validate_allowlist(policy):
    """
    An allowed phrase may not contain an always-block term or match a pattern.

    Without this the allowlist is a hole in the policy: adding one carefully-chosen phrase
    would exempt a hard rule everywhere it appears. Raising here means a mistake in that
    file stops generation instead of quietly widening what gets through.
    """
    bad = []
    for phrase in policy["allowed"]:
        low = phrase.lower()
        for term in policy["always"]:
            if re.search(r"(?<![a-z0-9])" + re.escape(term.lower()) + r"(?![a-z])", low):
                bad.append((phrase, "contains always-block term %r" % term))
        for pat in policy["patterns"]:
            if re.search(pat, low):
                bad.append((phrase, "matches pattern /%s/" % pat))
    if bad:
        lines = "\n".join("    %r - %s" % (p, why) for p, why in bad)
        raise RuntimeError(
            "[RMContentPolicy] allowed_phrases.txt would disable a hard rule:\n%s\n"
            "    Remove these entries, or downgrade the rule in blocked_terms.txt." % lines
        )


def _mask_allowed(lowered, allowed):
    """Blank out allowed phrases so terms inside them cannot match."""
    for phrase in sorted(allowed, key=len, reverse=True):
        if not phrase:
            continue
        lowered = re.sub(re.escape(phrase.lower()), lambda m: " " * len(m.group(0)), lowered)
    return lowered


def _find_terms(lowered, terms):
    found = []
    for term in sorted(terms, key=len, reverse=True):
        # Tags can begin with a digit, so \b is wrong at the front.
        if re.search(r"(?<![a-z0-9])" + re.escape(term.lower()) + r"(?![a-z])", lowered):
            found.append(term)
    return found


def _find_patterns(lowered, patterns):
    found = []
    for pat in patterns:
        for m in re.finditer(pat, lowered):
            hit = m.group(0).strip()
            if hit and hit not in found:
                found.append(hit)
    return found


def _prepare(texts):
    policy = _load()
    lowered = " \n ".join(str(t or "") for t in texts).lower()
    return policy, _mask_allowed(lowered, policy["allowed"])


def evaluate(*texts):
    """Score the combined text. Returns (score, reasons)."""
    policy, lowered = _prepare(texts)
    if not lowered.strip():
        return 0, []

    score, reasons = 0, []

    hits = _find_patterns(lowered, policy["patterns"])
    if hits:
        score += WEIGHT_ALWAYS * len(hits)
        reasons.append("pattern: %d match(es)" % len(hits))

    hits = _find_terms(lowered, policy["always"])
    if hits:
        score += WEIGHT_ALWAYS * len(hits)
        reasons.append("always-block: %d term(s)" % len(hits))

    # Bare terms only count when the prompt is sexual - that is what keeps an innocent
    # use of a flagged word from being treated as a violation.
    if _find_terms(lowered, policy["context"]):
        hits = _find_terms(lowered, policy["contextual"])
        if hits:
            score += WEIGHT_CONTEXT * len(hits)
            reasons.append("contextual: %d term(s)" % len(hits))

    return score, reasons


def check(*texts):
    """True if this prompt is allowed to generate."""
    return evaluate(*texts)[0] < THRESHOLD


def is_subject_level(*texts):
    """
    True when an always-block term or pattern is present.

    These are never sanitized. A contextual term is a descriptor attached to a subject and
    removing it leaves the subject intact; an always-block term IS the subject.
    """
    policy, lowered = _prepare(texts)
    return bool(_find_patterns(lowered, policy["patterns"])
                or _find_terms(lowered, policy["always"]))


def sanitize(text):
    """
    Drop every comma-delimited segment containing a flagged term.

    Segment-level rather than word-level because these prompts are tag lists: deleting a
    bare word leaves the surrounding tag describing the same thing, only harder to detect.
    """
    policy = _load()
    terms = policy["always"] + policy["contextual"]
    kept = []
    for seg in text.split(","):
        seg = seg.strip()
        if not seg:
            continue
        masked = _mask_allowed(seg.lower(), policy["allowed"])
        if _find_terms(masked, terms) or _find_patterns(masked, policy["patterns"]):
            continue
        kept.append(seg)
    return ", ".join(kept)


def _log(style_number, outcome, score, detail):
    try:
        with open(BLOCK_LOG, "a", encoding="utf-8") as fh:
            fh.write("%s\tstyle=%s\t%s\tscore=%d\t%s\n"
                     % (datetime.now().isoformat(timespec="seconds"),
                        style_number, outcome, score, detail))
    except OSError:
        pass  # logging must never take down a render


def enforce(style_number, positive, negative, motion):
    """Gate one style. Returns (positive, negative, motion, status)."""
    score, reasons = evaluate(positive, motion)
    if score < THRESHOLD:
        return positive, negative, motion, "clean"

    detail = " | ".join(reasons)

    if is_subject_level(positive, motion):
        print("\n" + "!" * 60)
        print("[RMContentPolicy] STYLE #%s BLOCKED (score %d)" % (style_number, score))
        print("[RMContentPolicy]   %s" % detail)
        print("[RMContentPolicy]   always-block rule - not sanitizable, using placeholder")
        print("!" * 60 + "\n")
        _log(style_number, "BLOCKED", score, "always-block || " + detail)
        return PLACEHOLDER_POSITIVE, PLACEHOLDER_NEGATIVE, "", "blocked"

    clean_pos = sanitize(positive)
    clean_motion = sanitize(motion) if motion else motion
    recheck, _ = evaluate(clean_pos, clean_motion)

    if recheck < THRESHOLD and clean_pos.strip():
        print("\n[RMContentPolicy] style #%s SANITIZED (was %d, now %d): %s"
              % (style_number, score, recheck, detail))
        _log(style_number, "SANITIZED", score, detail)
        return clean_pos, negative, clean_motion, "sanitized"

    print("\n[RMContentPolicy] style #%s BLOCKED - nothing usable left after sanitizing"
          % style_number)
    _log(style_number, "BLOCKED", score, "residue after sanitize || " + detail)
    return PLACEHOLDER_POSITIVE, PLACEHOLDER_NEGATIVE, "", "blocked"
