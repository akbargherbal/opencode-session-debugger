# Changelog

All notable changes to Session Debugger are documented here.

## Unreleased

### Configurable, validated model tiers

- **Per-project tiers.** `.session-debugger.json` accepts
  `models.cheap` / `models.strong` (string or `{"model": ...}`). Resolution is
  CLI flag → config → built-in default. See `config.json.example`.
- **Catalog validation.** Tiers are checked against OpenCode's live catalog
  (`opencode api GET /api/model`, cached for ten minutes, `opencode models`
  fallback), which reflects the free `opencode/*` models and providers with
  credentials in the environment. Typos fail before any model call with ranked
  suggestions. `--no-validate-models` and
  `SESSION_DEBUGGER_VALIDATE_MODELS=0` skip it; an unreachable catalog degrades
  to a warning.
- **Provider exclusions.** `providers.exclude` in config (or
  `SESSION_DEBUGGER_EXCLUDE_PROVIDERS=a,b`) hides legacy providers such as
  Volcengine Ark even when a key is still present in the running server.
- **Reasoning variants.** A model id may carry `#low|high|max` (OpenCode's
  `provider/model#variant` syntax), or use `{"model": ..., "variant": ...}`.
  Variants are checked against the catalog and forwarded to `opencode run`;
  the direct DeepSeek client maps them to `reasoning_effort`.
- **New command.** `session_debug.py models [--free] [--provider NAME]
  [--json] [--check MODEL]` lists and validates available models.
- **Routing.** Canonical ids are `provider/model`: `opencode/*` and other
  providers route through `opencode run`; `deepseek/*` uses the direct HTTP
  client with the prefix stripped; bare ids keep the legacy DeepSeek behavior.

## v1.1.0 — 2026-12-06

Implements the v1.1.0 plan (`docs/PLAN-v1.1.0.md`): trustworthy metrics,
quote-level evidence verification, hotspot reasoning windows, validator-loop
analysis, and an optional final-artifact outcome check. Standard library only;
no new dependencies. Analysis JSON v2 is additive, and v1.0.0 reports still
render.

### Measurement integrity (W6, W7, W5)

- **W6 strict recall.** `validate` now requires the keyword condition and a
  cited expected turn to occur in the same finding or skill change. The
  default is `--match-mode finding`; `--match-mode legacy` reproduces the
  v1.0.0 score. Output adds `matched_by` per fault and an informational
  `precision_proxy`.
- **W6 labels.** `examples/expected_faults.json` now uses phrases or all-of
  keyword conditions instead of generic single words (`validation`, `failed`,
  `success`, `passed`).
- **W7 truncation-aware errors.** `aggregates.tool_errors` remains an integer.
  New `tool_payloads_truncated` and `tool_errors_status` (`known` /
  `unknown_truncated`) fields; the trace renders
  `Tool errors: unknown (K of M tool payloads truncated)` when no error can be
  verified. Turns whose tool payloads are all truncated get
  `status_unverified`.
- **W7 signature fix.** Unknown (`?`) or truncated tool calls no longer produce
  a `?()` signature. They are counted as `repeated_unattributed` and excluded
  from repeated-call analysis. The truncated fixture no longer reports a false
  `x9 ?()` repeat.
- **W5 model separation.** `DEFAULT_STRONG_MODEL` has one definition in
  `sd/llm.py`. Analysis metadata records `session_model` and `self_analysis`;
  using the same model id as the session prints a warning and adds a report
  banner. The v1.0.0 default model is unchanged (D1 remains deferred).

### Evidence verification (W1)

- New `sd/evidence.py`: per-turn visible-text index split by `reasoning`,
  `text`, `tool_input`, `tool_output`; NFKC plus whitespace/case normalization
  that preserves letters and diacritics; quote lookup.
- Analysis schema v2 adds `findings[].evidence = [{turn, quote, source}]`
  (quote <= 200 chars). `turns` is derived from evidence for compatibility.
  `ANALYSIS_VERSION` is now `2026-12-06.1`.
- `verify_analysis` assigns `verified`, `partial`, `unverified` or
  `unverifiable_truncated`. Unknown turn IDs are dropped and recorded;
  unverified findings are capped at 0.30 and moved to **Unverified findings**.
  Skill changes need a known evidence turn to stay in the main list.
- One evidence-repair retry is attempted by default (`--no-repair` disables
  it) and returns the failed items to the model. Summarizer anchors are
  filtered against the visible turn before rendering.
- The report shows a verification badge per finding and an
  `N of M findings verified` summary; old-format JSON renders without badges.

### Hotspot reasoning windows (W2)

- New `sd/hotspots.py`: deterministic ranking (reasoning tokens >= 5,000,
  duration >= 30 s, >= 5x the session median with a 1,500 floor, repeated
  calls, tool errors, stuck validators), top 8.
- `windows(text, markers, radius=300, max_windows=6, max_chars=3500)` always
  includes 600-char head and tail plus merged windows around pivot markers.
  Labels use `[window @a–b of N]` so quotes remain verifiable. Markers are
  overridable with `--markers-file`.
- Hotspot turns use windows in the summarizer; non-hotspot prompts remain
  byte-identical to v1.0.0, preserving cache hits. `trace.md` gains a
  **Hotspots** section and the analysis prompt gains a <= 12K-char hotspot
  block. Missing reasoning text produces `window_unavailable`.

### Final-artifact check (W3)

- New `sd/outcome.py` and CLI flags `--artifact`, `--check`,
  `--check-timeout`, `--check-cwd`, `--check-preset`, `--maqam`, `--config`.
  Available on `extract`, `prepare` and `analyze`, and passed through by
  `bin/debug-session`.
- Checks run with `shell=False`, `shlex.split` and a timeout. The record
  includes status (`ok`, `failed`, `timeout`, `artifact_missing`), exit code,
  duration, clipped stdout/stderr, artifact SHA-256 and size.
- The outcome is rendered in the trace header and supplied to the analysis as
  an authoritative `OUTCOME CHECK` block. A failed/timeout check plus a
  success-sounding final turn adds `claim_vs_outcome`. New finding category:
  `outcome_mismatch`.
- Optional `.session-debugger.json` (JSON, Python 3.10-compatible) supplies
  defaults. A data-driven preset ships at `sd/presets/abc-maqam.json`.
- Security: the checker is always user-supplied, never derived from session
  content. `--artifact auto` (last write/edit path) is opt-in.

### Validator-run analyzer (W4)

- New `sd/validators.py`: JSONL protocol (`rule`, `pass`, optional `value`,
  `where`, `message`, or a top-level `rules` list) with legacy PASS/FAIL text
  heuristics as fallback. Runs are discovered by
  `--validator-pattern` (default `validate|check|lint|verify`).
- Per rule: `fixed`, `stuck` (three consecutive failing runs with the same
  value), `oscillating`, `regressed`, `never_passed`. Per session: run count,
  first green run, semantic-fail runs, turns/tokens between runs.
- Exit 0 with a FAIL line sets `semantic_fail`; turns get `validator_fail` and
  `validator_stuck`. Stuck runs feed hotspot ranking.
- `facts.validator_runs` and `aggregates.validator` are added; `trace.md` gains
  a **Validator loop** grid and the analysis prompt a <= 4K-char grid. Sections
  are omitted when no validator runs exist. Truncated payloads are recorded as
  `unknown` and excluded from inference.
- `examples/abc-score-writer/scripts/validate.py` emits JSONL in addition to
  its human-readable output. README documents the protocol for skill authors.

### Tests and evaluation

- Offline suite: 59 tests (17 original + 42 new), stdlib `unittest`, about 1.4 s
  on the development machine.
- New fixtures: `vague_report.json`, `hallucinated_analysis.json`,
  `long_reasoning_session.json`, `validator_loop_session.json`,
  `validator_legacy_session.json`, `validator_truncated_session.json`,
  `truncated_session.json`, and `examples/artifacts/final.abc`.
- v1.0.0 golden outputs are recorded under `tests/golden/v1.0.0/`; the only
  intentional diff on the synthetic trace is new hotspot/validator/flag output.
- E1: one end-to-end run on the default analysis model produced 7/7 strict
  recall on the synthetic fixture (7 findings, all verified). The optional
  drill-down pass hit the provider's free-usage limit; the new fallback kept
  the verified pass-1 analysis instead of aborting.
- E2: vague report scores 0/7 in `finding` mode and 7/7 in `legacy` mode.
- E3: the fabricated-turn fixture produces zero unverified findings in the
  main report section.
- E4: 7/7 findings verified after verification (target >= 80%).
- E5: the planted mid-reasoning pivot appears in the hotspot prompt.
- E6: exit-0-with-FAIL is detected on the five-run fixture.
- E7: analysis prompt growth on the synthetic fixture with real summaries was
  +21.9%, under the <= 25% target.
- E8: deterministic suite runs in well under 5 s.

### Behavior changes

1. `validate` is stricter by default; `--match-mode legacy` restores v1.0.0.
2. `Tool errors` can read "unknown"; the JSON integer is unchanged.
3. Truncated or unnamed tool calls no longer count as repeated calls.
4. Analysis may take one extra repair call when evidence fails verification.

### Known limits

- The evidence verifier proves a quote exists, not that an inference is right.
- Validator classification is deterministic and conservative; truncated
  payloads are not guessed.
- The outcome checker is domain-specific and user-supplied.
- A/B model selection (D1) and the real full-export acceptance run (D3) still
  need the data/permission described in the plan; the v1.0.0 default analysis
  model is unchanged.

## v1.0.0 — 2026-12-04

- Initial release: deterministic facts, per-turn cheap summaries, merged trace,
  optional high-end analysis with one drill-down pass, report rendering and
  recall validation.
