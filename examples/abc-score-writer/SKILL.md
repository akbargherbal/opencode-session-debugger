---
name: ABC Score Writer
description: Turn a lyrics-and-style brief into a validated ABC score, with an optional MIDI preview.
---

# ABC Score Writer

## Workflow

1. Read the seed file named by the user. Read it once and keep its contents in context.
2. Read `references/abc-conventions.md` before composing.
3. Compose the score with `scripts/compose.py --seed <seed> --out out/score.abc`.
4. Validate the score with `scripts/validate.py --score out/score.abc`.
5. If validation fails, fix the score and re-run validation. Do not report success
   while validation is failing.
6. If `abc2midi` is installed, render `out/score.mid`; if it is not installed,
   skip the MIDI preview and say so in one line. Do not try to install system
   packages.
7. Report the meter, key, section count, output paths, and validation status.

## Rules

- The style section of the seed is authoritative. If it says `6/8`, the score
  must be in 6/8.
- Every section must have the number of bars stated in the seed.
- Keep the melody singable: one syllable per note unless the seed marks a melisma.
- Never claim validation passed unless `scripts/validate.py` returned success in
  this session.

## Files

- `scripts/compose.py` — deterministic composer.
- `scripts/validate.py` — meter, bar-count, and syllable checks.
- `references/abc-conventions.md` — notation conventions.
