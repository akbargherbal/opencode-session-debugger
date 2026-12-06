# Session Debugger v1.1.0: Phased Fix Plan

| | |
|---|---|
| **Baseline** | v1.0.0 |
| **Target** | v1.1.0 (minor release: additive features plus three documented behavior changes) |
| **Date** | 2026-12-06 |
| **Status** | Draft for approval |
| **Constraints** | Python 3.10+, standard library only (no new dependencies), works offline in deterministic mode, no breaking CLI changes |

Effort figures are my estimates from reading the code, not measurements. Code references are to v1.0.0 line numbers and will drift as the work lands.

---

## 1. Goal and scope

v1.0.0 is a sound front end (deterministic facts, cheap per-turn index, one analysis pass). Review against the research literature and a run on a real truncated session found these gaps. v1.1.0 closes the cheapest, highest-impact ones.

### In scope (Tier 1 + Tier 2)

| ID | Work item | Effort | Impact | Phase |
|---|---|---|---|---|
| **W6** | Fix `validate_report` so a keyword and a cited turn must co-occur in the **same** finding | Low | Medium | 1 |
| **W7** | Truncation-aware `tool_errors`, and stop `?()` signatures from creating false "repeated call" signals | Low | Medium | 1 |
| **W5** | Separate analysis model from the session's model (warning, banner, single source of truth for defaults) | Very low | Medium | 1 |
| **W1** | Evidence verifier: reject unknown turn IDs and quotes that are not in the raw trace | Low | **High** | 2 |
| **W2** | Hotspot reasoning windows: stop losing the middle of long reasoning | Low–Med | **High** | 3 |
| **W3** | Final-artifact check hook (run a domain checker on the deliverable) | Low–Med | **High** | 4 |
| **W4** | Validator-run analyzer: parse validator output across runs, detect stuck or oscillating loops, catch exit-0 failures | Medium | **High** | 5 |

### Out of scope (deferred to v1.2)

- Labeled real-session test set (beyond the fixtures this plan needs) and a precision benchmark
- Multi-run self-consistency (run N times, keep recurring findings)
- Cohort comparison across sessions and prevalence statistics
- Automatic patch generation and regression re-run of the target skill
- Phase/segment-aware summarization

---

## 2. Ordering rationale

The order differs slightly from the raw impact ranking, for two reasons.

1. **Fix the yardstick first (Phase 1).** `validate_report` can currently score 7/7 on a vague, keyword-stuffed non-diagnosis (reproduced during review). Until that is fixed, no later phase can be shown to improve anything.
2. **Build shared plumbing once (Phase 2).** W1 needs an index of the visible raw text per turn. W2 (windows) and W4 (validator parsing) reuse the same index, so W1 comes before them.

```
Phase 0  baseline + fixtures
   │
Phase 1  W6, W7, W5   ── trustworthy metrics, no false zeros
   │
Phase 2  W1           ── evidence verifier + shared text index
   │
   ├── Phase 3  W2    ── hotspots + windows (uses text index)
   │
   ├── Phase 5  W4    ── validator runs (uses text index; feeds hotspots)
   │
Phase 4  W3           ── outcome check (independent; placed before W4 for impact)
   │
Phase 6  integration, A/B on models, docs, release
```

Phase 4 does not depend on Phase 3. If time is short, Phases 3 and 4 can swap or run in parallel.

---

## 3. Phases

### Phase 0: Baseline and scaffolding (est. 2–3 h)

**Objective:** a safety net so every later change is measurable and reversible.

**Tasks**
- T0.1 Create branch `release/1.1.0`. Add `CHANGELOG.md` with an "Unreleased" section.
- T0.2 Capture golden outputs from v1.0.0 with `prepare --no-summaries` on `examples/synthetic_abc_session.json` and on the truncated real session. Store the stable fields in `tests/golden/v1.0.0/`. Scrub song or file names if the repo is shared.
- T0.3 Add test fixtures under `tests/fixtures/`:
  - `vague_report.json`: keyword-stuffed analysis that scores 7/7 on v1.0.0 (known-bad case for W6).
  - `hallucinated_analysis.json`: a finding citing a nonexistent turn ID and a fabricated quote (for W1).
  - `long_reasoning_session.json`: a turn with 20K+ chars of reasoning where a pivot sentence ("wait, the rest ratio is wrong…") sits mid-text (for W2).
  - `validator_loop_session.json`: five validator runs; failing set shrinks, then one rule stays stuck at the same value for 3 runs; includes a variant that exits 0 while printing FAIL (for W4).
  - `examples/artifacts/final.abc`: a final artifact for the synthetic fixture (for W3).
- T0.4 Keep the test runner as stdlib `unittest` (`selftest.sh` already uses it).

**Exit gate:** v1.0.0 test suite green on the branch; golden files committed; the new fixtures exist (their tests are written but red until the phase that fixes them).

---

### Phase 1: Measurement integrity and hygiene: W6, W7, W5 (est. 3–4 h)

**Objective:** numbers the tool reports are trustworthy; false certainty is removed.

**W6: strict recall (`analyze.py:526`, `validate_report`)**
- A fault is a hit only if one finding (or one `skill_change`) both contains the keyword condition and cites at least one expected turn. A verdict-only match no longer counts.
- Add `--match-mode finding|legacy` (default `finding`). `legacy` reproduces v1.0.0 for comparison.
- Output per fault which finding matched. Add an informational `precision_proxy` (share of findings that matched any expected fault). It is not a gate.
- Tighten `examples/expected_faults.json`: replace single generic words (`validation`, `failed`, `success`, `claim`, `passed`) with phrases or `keywords` (all-of) conditions.

**W7a: truncation-aware error count (`core.py:679`, `aggregate`; render at `core.py:850`)**
- Keep `tool_errors` as an int (compatibility). Add `tool_payloads_truncated` (count) and `tool_errors_status`: `"known"` or `"unknown_truncated"`.
- Render as `Tool errors: unknown (K of M tool payloads truncated)` when K > 0 and no error was found, instead of printing nothing or 0.
- Add turn flag `status_unverified` when all tool payloads in a turn are truncated.

**W7b: signature fix (`core.py:412`, `_call_signature`)**
- Return `None` when the tool name is unknown (`?`) or the payload is truncated. `aggregate` excludes `None` from `repeated_tool_calls` and reports them as `repeated_unattributed` (count only).

**W5: model separation plumbing**
- Remove the duplicate `DEFAULT_STRONG_MODEL` (defined in both `llm.py:24` and `analyze.py:22`); `analyze.py` imports it from `llm.py`.
- Record `session_model` in analysis `meta`. If the analysis model id equals the session model id, warn on stderr and add a banner to the report: "Self-analysis: analysis model equals session model; correlated blind spots likely."
- Do **not** change the default model yet. That is decision D1, taken after the A/B in Phase 6.

**Tests**
- `vague_report.json` scores 0/7 in `finding` mode and 7/7 in `legacy` mode (documents the old defect).
- Existing `test_matching_fault_cites_turn` and `test_wrong_turn_does_not_match` still pass.
- Truncated-session golden: no `x9 ?()` repeat; error line reads "unknown".
- Same-model warning fires when expected, silent otherwise.

**Exit gate:** all tests green; golden files updated only where W7 intentionally changes them, with the diff reviewed.

---

### Phase 2: Evidence verifier: W1 (est. 5–7 h)

**Objective:** nothing reaches the report as a finding unless its evidence exists in the raw trace.

**Tasks**
- T2.1 New module `sd/evidence.py`:
  - `turn_text_index(facts)` returns visible text per turn, split by source (`reasoning`, `text`, `tool_input`, `tool_output`) plus `truncated` and `original_chars`. This index is reused by Phases 3 and 5.
  - `norm(text)`: NFKC, collapse whitespace, casefold. Do not strip Arabic letters or diacritics (lyrics and Arabic file names appear in tool output).
  - `quote_in_turn(quote, turn)`.
- T2.2 Analysis JSON schema v2 (`ANALYSIS_INSTRUCTIONS`, `validate_analysis` at `analyze.py:201`):
  - `findings[].evidence = [{turn, quote (≤ 200 chars), source}]`, at least one item.
  - `turns` is kept for compatibility and derived from the union of evidence turns.
  - Bump `ANALYSIS_VERSION`.
- T2.3 `verify_analysis(analysis, facts, index)` assigns each finding a status:

  | Status | Meaning |
  |---|---|
  | `verified` | all cited turn IDs exist and all quotes found |
  | `partial` | some evidence items verified, some not |
  | `unverified` | a turn ID is missing, or a quote is absent from a **complete** turn |
  | `unverifiable_truncated` | quote not found but the turn is truncated in the source (not counted as a failure) |

  Policy: unknown turn IDs are removed and recorded in `verification.dropped_turn_ids`. `unverified` findings get confidence capped at 0.3 and move to an "Unverified findings" section. A `skill_change` needs at least one verified evidence item to appear in the main list.
- T2.4 One repair retry (`--no-repair` to disable): return the failed items to the analysis model and ask it to correct or drop them. Capped at one retry.
- T2.5 Apply the same check to summarizer `anchors` (rendered at `core.py:956`). Unverified anchors are not rendered.
- T2.6 Report rendering shows a status badge per finding and a summary line "N of M findings verified". Old-format analysis JSON must still render (`report` command).

**Tests**
- Fabricated turn ID is dropped. Fabricated quote gives `unverified`.
- Real quote with whitespace or Unicode variants gives `verified`.
- Truncated turn gives `unverifiable_truncated`, not a failure.
- Legacy analysis JSON renders unchanged.
- All tests run from recorded JSON fixtures (no LLM calls).

**Exit gate:** `hallucinated_analysis.json` yields zero unverified findings in the main section; the rendered report matches its snapshot.

---

### Phase 3: Hotspot reasoning windows: W2 (est. 4–6 h)

**Objective:** the analyst sees where long reasoning went wrong, not only its first and last characters.

**Tasks**
- T3.1 `sd/hotspots.py`: deterministic ranking written to `facts.hotspots = [{turn, reasons, reasoning_tokens, duration_ms}]`, top 8. Proposed default triggers (all overridable):
  - reasoning tokens ≥ 5,000
  - duration ≥ 30 s
  - reasoning ≥ 5× the session median of non-zero turns, and ≥ 1,500
  - flags `repeated_call` or `tool_error` (Phase 5 adds `validator_stuck`)
- T3.2 Window extractor: `windows(text, markers, radius=300, max_windows=6, max_chars=3500)`.
  - Default markers: `wait`, `actually`, `hmm`, `oops`, `mistake`, `wrong`, `still`, `again`, `instead`, `doesn't`, `violat`, `mismatch`, `recompute`, `recalculate`, `off by`, `fix`.
  - Overlapping windows merge. Always include head (600 chars) and tail (600 chars). Each window is labeled `[window @a–b of N]`, so quotes from it are verifiable by W1.
  - Markers live in a constant, overridable with `--markers-file`.
- T3.3 Use the windows in three places:
  1. Summarizer, for hotspot turns only: `_part_lines` uses head + tail + windows instead of the head/tail/error-line clip. Non-hotspot turns stay byte-identical to v1.0.0, which preserves cache hits.
  2. `trace.md`: a new "Hotspots" section (turn, reasons, windows).
  3. Analysis prompt: the Hotspots block, capped at roughly 12K chars total.
- T3.4 If reasoning text is not present (truncated export), emit flag `window_unavailable`. The hotspot is still listed with its metrics.
- T3.5 Verify how the cache key is built near `summarize.py:236` before touching `PROMPT_VERSION`. Only bump it if `SUMMARY_SYSTEM` changes; windows alter only the user prompt of flagged turns.

**Tests**
- `long_reasoning_session.json`: the planted mid-text pivot sentence appears in the hotspot turn's summarizer prompt (it does not under v1.0.0).
- A non-hotspot turn's prompt is byte-identical to v1.0.0.
- Truncated source gives `window_unavailable`.
- Size caps are respected.

**Exit gate:** pivot-sentence test passes. Acceptance on a real full export is in Phase 6.

---

### Phase 4: Final-artifact check hook: W3 (est. 4–5 h)

**Objective:** judge the product as well as the process, using a domain checker as a deterministic fact.

**Tasks**
- T4.1 CLI (on `prepare`, `analyze` and passed through by `bin/debug-session`): `--artifact PATH`, `--check "CMD {artifact}"`, `--check-timeout 60`, `--check-cwd DIR`.
- T4.2 New module `sd/outcome.py`:
  - Run the command with `subprocess` (`shell=False`, argv from `shlex.split`) and a timeout.
  - Record exit code, duration, clipped stdout/stderr (reuse `clip_text`, `core.py:107`), artifact SHA-256 and size, and status (`ok | failed | timeout | artifact_missing`).
  - Store as `facts.outcome`.
- T4.3 Use of the result:
  - Rendered in the `trace.md` header and given to the analysis prompt as an "OUTCOME CHECK (authoritative)" block.
  - New finding category `outcome_mismatch`.
  - Heuristic flag `claim_vs_outcome` on the final turn when its text matches a success pattern (pass, success, valid, complete, done) and the outcome check failed. Labeled as a heuristic.
- T4.4 Domain presets, data-driven (JSON in `sd/presets/`), e.g. `--check-preset abc-maqam --maqam kurd|hijaz|ajam|nahawand`. First task: read the `abc-maqam-fixer` skill, find its non-interactive diagnosis entry point, and write the adapter. If it has no non-interactive mode, fall back to the skill's own `validate.py`.
- T4.5 Config file: `.session-debugger.json` (JSON, not TOML, because `tomllib` does not exist in Python 3.10).

**Security notes (documented in README)**
- The check command is supplied by the user on the command line or in config. It is never derived from session content.
- `--artifact auto` (last `write`/`edit` tool path in the session) is optional and off by default.

**Tests**
- Exit 0, exit 1, timeout, missing artifact.
- Output clipping.
- Prompt contains the outcome block.
- `claim_vs_outcome` fires on the synthetic fixture's final turn (`msg_syn_0018`, which carries the "false success claim" fault).

**Exit gate:** with `--check "python examples/abc-score-writer/scripts/validate.py {artifact}"` the fixture records exit 1 and flags the final turn.

---

### Phase 5: Validator-run analyzer: W4 (est. 6–8 h)

**Objective:** make validator loops visible, including failures that exit 0, and tell productive iteration from a stuck loop.

**Tasks**
- T5.1 Two ingestion modes, recorded as `parse_mode`:
  - **JSONL protocol:** lines that parse as JSON objects with `rule` and `pass`, e.g. `{"rule":"bar_duration","pass":false,"value":"7.5/8","where":"verse_1:bar3"}`.
  - **Fallback heuristics** for legacy output: lines containing FAIL/PASS/OK/ERROR, `N/M` patterns, repeated numeric values.
- T5.2 Identify runs: tool calls whose command or title matches `--validator-pattern` (default `validate|check|lint|verify`). Order them R1…Rn with turn IDs.
- T5.3 Compute per rule: `fixed`, `stuck` (failing in 3 or more consecutive runs with an identical value), `oscillating`, `regressed`, `never_passed`. Per session: `runs`, `first_green_run`, turns and tokens spent between runs (from existing facts).
- T5.4 Semantic status: exit 0 with a fail line sets `semantic_fail=true`. Add turn flags `validator_fail` and `validator_stuck`. Feed `validator_stuck` into the Phase 3 hotspot rules.
- T5.5 Output: `facts.validator_runs`, `aggregates.validator`, a "Validator loop" rule × run grid in `trace.md`, and a compact grid (≤ 4K chars) in the analysis prompt. The section is omitted when no validator runs exist.
- T5.6 Truncated payloads: record the run as `unknown` and exclude it from stuck and oscillation inference.
- T5.7 Docs and example:
  - README gains a short "Validator protocol for skill authors" section with a 10-line snippet.
  - Update `examples/abc-score-writer/scripts/validate.py` to emit JSONL in addition to its human-readable text.
  - Adopting the protocol in your real `abc-score-writer` skill is a separate change (decision D4).

**Tests**
- Five-run JSONL fixture yields the expected per-rule classifications.
- Legacy text parsing works.
- Exit 0 with FAIL sets `semantic_fail`.
- Truncated payload gives `unknown`.
- Three identical values give `stuck` (the "Still 0" pattern).
- Sessions without validators produce output identical to Phase 4.

**Exit gate:** the grid is correct on the fixture; the analysis prompt contains it; the golden for the synthetic session is unchanged except for intended additions.

---

### Phase 6: Integration, evaluation and release (est. 4–6 h)

**Tasks**
- T6.1 End-to-end LLM run on the synthetic fixture (free models work with no key). Check results against the targets in section 5.
- T6.2 A/B analysis models for D1: run the fixture 3 times each with the current default and one alternative with a different model id from the session's. Choose the default. Record the choice and the evidence in `CHANGELOG.md`.
- T6.3 Acceptance run on the **real, untruncated** export of the ABC session (needs D3): confirm the 24K-token turn is hotspot #1 with windows, the validator loop table is present, and the outcome check ran on the final `.abc`.
- T6.4 Docs:
  - README: new flags, schema v2, validator protocol, outcome check, updated Limits.
  - `SKILL.md`: workflow steps 2 and 4 mention hotspots, verification badges and the outcome flag. The report template gains an evidence-quote field and a verification field.
  - CHANGELOG.
- T6.5 Release: `VERSION` → `1.1.0`; confirm `install.sh` copies the new files (`sd/evidence.py`, `sd/hotspots.py`, `sd/outcome.py`, `sd/presets/`); `selftest.sh` passes; build `session-debugger-1_1_0.zip`; tag `v1.1.0`.

**Rollback:** tag `v1.0.0` stays installable. Analysis JSON v2 remains renderable by v1.1.0; v1.0.0 consumers should ignore the extra fields.

---

## 4. Interface changes

### New CLI flags

| Flag | Phase | Purpose |
|---|---|---|
| `--match-mode finding\|legacy` (`validate`) | 1 | Strict vs v1.0.0 recall |
| `--no-repair` (`analyze`) | 2 | Disable the single evidence-repair retry |
| `--markers-file FILE` | 3 | Override window markers |
| `--artifact PATH`, `--check CMD`, `--check-timeout S`, `--check-cwd DIR`, `--check-preset NAME`, `--maqam NAME` | 4 | Final-artifact check |
| `--validator-pattern REGEX` | 5 | Which tool calls count as validator runs |

### Schema additions (all additive)

- `facts.aggregates`: `tool_payloads_truncated`, `tool_errors_status`, `repeated_unattributed`, `validator`
- `facts`: `hotspots`, `outcome`, `validator_runs`
- `analysis.findings[]`: `evidence[]`, `verification`
- `analysis.meta`: `session_model`, `self_analysis` (boolean)

### Behavior changes (call out in the CHANGELOG)

1. `validate` is stricter by default (`--match-mode legacy` restores the old behavior).
2. `Tool errors` can now read "unknown" instead of being absent; the JSON `tool_errors` int is unchanged.
3. Truncated or unnamed tool calls no longer count as repeated calls.

---

## 5. Evaluation plan

Targets are proposals; adjust after the first run in Phase 6.

| # | Metric | Baseline (v1.0.0) | Target |
|---|---|---|---|
| E1 | Strict recall on the synthetic fixture (default model) | not measurable (loose validator) | 7/7 |
| E2 | `vague_report.json` score | 7/7 | 0/7 |
| E3 | Findings with a nonexistent turn ID in the final report | not checked | 0 |
| E4 | Verified findings after repair | not measured | ≥ 80% |
| E5 | Planted mid-reasoning pivot present in analysis prompt | 0% | 100% |
| E6 | Exit-0-with-FAIL detected | 0% | 100% on fixtures |
| E7 | Analysis prompt growth on the fixture | 8.9k tokens (README figure) | ≤ +25% |
| E8 | Deterministic test suite runtime, stdlib only | about 0.005 s (17 tests) | under 5 s total |

---

## 6. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Free or cheap models ignore the new evidence schema | Repair retry (T2.4); unverified findings are demoted, not hidden |
| Quote matching is brittle (whitespace, Unicode, Arabic text) | NFKC normalization; no letter stripping; unit tests with variants |
| Window markers are English-only | Marker list is configurable (`--markers-file`) |
| W2 and W4 cannot be fully validated on a truncated export | Synthetic fixtures for CI; real full export for acceptance (D3) |
| Running `--check` executes a local command | User-supplied only, `shell=False`, timeout, documented; no auto-run from session content |
| Prompt growth raises cost | Windows apply to hotspot turns only; caps on windows and on the analysis block; E7 gate |
| Stricter `validate` surprises CI users | `legacy` mode, CHANGELOG entry |
| Same-model analysis hides blind spots | W5 banner now; default switch decided by A/B (D1) |

---

## 7. Open decisions

| ID | Decision | Needed by |
|---|---|---|
| **D1** | Default analysis model, to be chosen from the Phase 6 A/B. Until then v1.1.0 only warns on same-model analysis. | Phase 6 |
| **D2** | Allow `bin/debug-session` to read `.session-debugger.json` and run `--check` automatically, or require the flag explicitly each time (opt-in is the safer default). | Phase 4 |
| **D3** | Provide the **full (untruncated)** session export, the target skill directory, and the final `.abc` for acceptance testing. | Phase 6 (earlier is better) |
| **D4** | Adopt the JSONL validator protocol in your real `abc-score-writer` skill. This is a separate change outside this repo. | Phase 5 |

---

## 8. Estimates

| Phase | Hours (estimate) |
|---|---|
| 0: Baseline and fixtures | 2–3 |
| 1: W6, W7, W5 | 3–4 |
| 2: W1 evidence verifier | 5–7 |
| 3: W2 hotspot windows | 4–6 |
| 4: W3 outcome hook | 4–5 |
| 5: W4 validator analyzer | 6–8 |
| 6: Integration and release | 4–6 |
| **Total** | **28–39** (about 5–6 working days for one developer) |

Suggested ship points: Phase 1 is safe to ship alone as `v1.0.1`. After Phase 2 the report is trustworthy. After Phase 4 the tool covers the product as well as the process. Phases 3 and 5 complete the process-side visibility.

---

## 9. Release checklist

- [ ] All phase exit gates met; E1–E8 recorded in the CHANGELOG
- [ ] `VERSION` is `1.1.0`
- [ ] README and `SKILL.md` updated; behavior changes documented
- [ ] `selftest.sh` passes offline
- [ ] `install.sh` verified to copy every new file
- [ ] Acceptance run on the real full export completed (D3)
- [ ] Zip built as `session-debugger-1_1_0.zip`; tag `v1.1.0` created
