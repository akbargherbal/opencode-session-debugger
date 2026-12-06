# Examples

These files are a **self-contained test fixture**, not a real customer session.

| file | purpose |
|---|---|
| `synthetic_abc_session.json` | 17-turn session with full content and 7 deliberately injected faults |
| `expected_faults.json` | recall labels for that session (keywords + turns) |
| `abc-score-writer/` | the target skill used by the fixture |
| `seed/` | the input file the fixture's agent was given |

The fixture exists so you can check the pipeline itself: does the cheap
summarizer + high-end analysis actually surface faults that are known to be
present?

## Deterministic trace (no key, no network)

```sh
python3 ../skill/scripts/session_debug.py prepare synthetic_abc_session.json \
  --out-dir /tmp/session-debugger-example --name example --no-summaries
cat /tmp/session-debugger-example/example.trace.md
```

## Full run (free defaults)

```sh
../bin/debug-session synthetic_abc_session.json \
  --skill abc-score-writer \
  --out /tmp/session-debugger-example \
  --analyze \
  --artifact artifacts/final.abc \
  --check "python abc-score-writer/scripts/validate.py --score {artifact}" \
  --expected expected_faults.json
```

Expected result: recall 7/7 in the default strict `finding` mode on the default
model, and the final turn flagged `claim_vs_outcome` because the checker exits
1. The `--effort low` variant is cheaper and may miss one finding, which is why
it is only a smoke test.

`validate --match-mode legacy` reproduces the old v1.0.0 recall score.

The fixture's `scripts/validate.py` is a small stand-in that scripts the
section-C mismatch so the transcript stays short. A careful analyzer may
therefore also flag the validator itself; that is a fixture artifact, not a
pipeline bug.
