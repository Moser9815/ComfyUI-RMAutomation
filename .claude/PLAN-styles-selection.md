# PLAN — Fix Random / Increment / Decrement selection in RM Styles

## What the evidence actually shows (correcting two earlier bad calls)

**Correction 1 — I analyzed the wrong styles file.** The node runs with
`custom_json_path = C:\Users\rober\Playground\Styles\styles.json` (332 styles, numbered
1-332, **zero gaps**). My earlier gap analysis was of the pack's bundled
`data/styles.json` and was irrelevant. The "closest match" fallback is NOT involved.

**Correction 2 — my log parse was misaligned.** I zipped the `Prompt #N` list and the
`Mode:` list as two independent sequences; when counts differed they slid out of step.
Re-parsed with a single regex over the whole block: 857 blocks (828 Random, 16
Decrement, 13 Manual), one pick per run — not the 586/two-per-run I reported.

### Decrement is genuinely broken (confirmed)

Observed, in order: `329, 328, 327, 327, 323, 323, 323, 323, 321, 321, 320`
Expected: `329, 328, 327, 326, 325, 324, 323, ...` — every number exists in the file.

**Root cause:** Increment/Decrement state lives in the **browser**.
`js/rm_styles_full.js::handleNodeExecuted` computes `next_prompt` client-side and writes
it to the widget; Python (`styles_full.py:243`) blindly uses whatever `next_prompt`
arrives. So the counter freezes or skips whenever the browser isn't the thing driving:
- queueing several prompts at once — all snapshot the **same** `next_prompt`
- queueing via API / the Cloud Run controller / MoserAutoRetry — **no JS runs at all**
- browser tab closed, reloaded, or backgrounded mid-batch

Random is immune because Python owns it — which is exactly why only Inc/Dec drift.

### Random is uniform, but uniform is the wrong behavior

Per-range chi-square is *below* df in every window (146.1 vs df=180; 167.0 vs df=181;
278.1 vs df=330) — no bias. But coverage matches independent-draws-with-replacement
exactly:

| range | picks | pool | never seen | expected never (pool·e^(-picks/pool)) |
|---|---|---|---|---|
| 150-330 | 258 | 181 | **42** | 43.5 |
| 150-331 | 226 | 182 | **54** | 52.6 |
| 1-331 | 321 | 331 | **116** | 125 |

So "many never show up no matter how long it runs" is **real and reproducible**, and the
statistics confirm rather than refute it. A 30-item cooldown on a 182-style pool bounds
nothing: after 31 picks every style is fully eligible again, so the tail of the library
is never guaranteed to be reached. Repeat gaps as short as **14** were observed (the
shared `_random_history` also leaks across ranges and resets on every ComfyUI restart).

The user's expectation is **sampling without replacement** — every style used once
before any repeats. That is a different algorithm, not a tuning parameter.

## Steps

- [x] 1. **Random -> shuffled deck.** Replace `_get_random_prompt` with a deck: shuffle
      the candidate pool, deal one per call, reshuffle only when exhausted. Guarantees
      full coverage before any repeat. Reshuffle must not put the just-dealt number
      first in the new deck.
- [x] 2. **Persist the deck** keyed by (styles file, minimum, maximum) so coverage
      survives ComfyUI restarts. Rebuild if the pool changes.
- [x] 3. **Move Increment/Decrement into Python**, keyed per node id, stepping only to
      numbers that exist. Honor a manually edited widget (if the incoming `next_prompt`
      isn't what we predicted, the user changed it — reset to it).
- [x] 4. **Stop the JS from advancing the counter** — it becomes display-only, driven by
      what Python reports, so the two can't double-step.
- [x] 5. Use a dedicated `random.Random()` instance, immune to other packs calling
      `random.seed()` (already logged in BUGS.md as a live landmine).

## Verify

- [x] Simulate 400 Random draws: 0 styles unseen after the first full pass.
- [x] Simulate Decrement across 200 runs incl. simulated API-queued runs (no JS): strict
      monotonic step, wrapping at minimum, no repeats, no skips.
- [x] Node still imports; ComfyUI loads the pack.

## Result (verified 2026-08-22)

| test | before | after |
|---|---|---|
| Random: draws to cover all 182 styles | never (42 unseen after 258) | **182 — exactly one pass** |
| Random: uses per style after 546 draws | 0-5, uneven | **min 3 / max 3** |
| Random: min gap between repeats | 14 | **18** (deck cooldown) |
| Decrement, JS-driven | 329,328,327,**327**,323,323,323,323,321,321,320 | **331..320 strict, 0 repeats, 0 skips** |
| Decrement, API-queued (widget frozen) | stuck | **advances correctly** |
| Manual / hand-edited widget | n/a | **still honored exactly** |
