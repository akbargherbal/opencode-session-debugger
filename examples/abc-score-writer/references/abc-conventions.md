# ABC conventions

- Header fields, in order: `X`, `T`, `M`, `L`, `Q`, `K`.
- Use `M:6/8` when the style says 6/8. Do not normalise to 4/4.
- One bar is separated from the next by `|`.
- Section boundaries are marked with a comment `% section: A` above the line.
- A section is a group of bars ending with `|]` only at the end of the tune.
- Notes are written as `^C` (sharp), `_B` (flat), `C'` (octave up), `C,` (octave down).
- Default note length `L:1/8`; a quarter note is `2` units, a dotted quarter is `3`.
- Do not use inline fields (`[K:...]`) to change meter mid-tune unless the seed
  explicitly asks for a modulation.

## Validation contract

`scripts/validate.py` checks:

1. The `M:` field matches the style's meter.
2. Each section has exactly the number of bars requested by the seed.
3. Every lyric syllable maps to a note (no dropped or doubled syllables).

A non-zero exit code means the score is not ready to deliver.
