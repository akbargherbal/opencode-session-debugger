---
name: Session Debugger
description: Debug an AI agent skill by reconstructing a session trace, summarizing turns with a cheap model, verifying evidence quotes, surfacing hotspots and validator loops, and producing evidence-backed findings and skill edits.
---

# Session Debugger

Use this skill when the user wants to understand why an agent session went the
way it did, or wants to improve an agent skill based on real sessions. It is
designed for opencode sessions but accepts the flat message-list exports used
by the sample files.

The core idea: the deterministic sidecar owns facts; a cheap model supplies a
lossy, per-turn index of intent and expectation; the high-end model (you) reads
the index, drills into raw turns where it matters, and writes the diagnosis.

**Where commands run:** all `python scripts/...` commands below run from this
skill's base directory — the directory containing this `SKILL.md`. If the skill
is installed in the current project that is `.opencode/skills/session-debugger/`;
a global install lives under the OpenCode config directory. Use the base
directory OpenCode reports for this skill rather than guessing.

## Inputs to confirm first

1. **Session export** — a JSON list of messages, or a native `{info, parts}`
   export.
2. **Skill directory** — the directory containing the skill's `SKILL.md`. The
   diagnosis is much weaker without it. If the user attached a `.zip`, extract
   it first (for example `unzip -q skill.zip -d /tmp/skill/`) and use the
   extracted directory; the scripts do not read zip files.
3. **Model config** — optional path to a JSON config (for example
   `/content/config.json`). When the user names one, pass `--config PATH` to
   `prepare`; otherwise `.session-debugger.json` in the working directory is
   used. Inside OpenCode you are the high-end model, so configure the cheap
   tier only and skip `analyze`.
4. **Optional known-fault list** — if the user already knows what went wrong,
   use it as a recall test for the pipeline.

## Workflow

### 1. Prepare the trace

```sh
python scripts/session_debug.py prepare <session.json> \
  --out-dir out \
  --skill-name <skill-name> \
  --config <config.json>          # omit when .session-debugger.json is in cwd
```

Model tiers come from `models.cheap` / `models.strong` in the config, then the
built-in defaults; `--model` overrides both. A typical interactive config sets
only the cheap model, because the OpenCode agent itself is the strong tier:

```json
{
  "models": {
    "cheap": "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b"
  }
}
```

If a configured id is wrong, `prepare` stops before any model call and prints
near matches; run `python scripts/session_debug.py models --check <id>` to
debug it.

This writes:

- `out/<name>.facts.json` — deterministic facts and aggregates.
- `out/<name>.summaries.json` — cheap per-turn summaries.
- `out/<name>.trace.md` — the human/LLM-readable merged trace.
- `out/<name>.trace.jsonl` — one JSON object per turn.

If the source export is truncated, `prepare` refuses to summarize by default.
Use `--no-summaries` for a deterministic-only pass. Only pass
`--allow-degraded` when the user explicitly accepts low-confidence summaries.

### 2. Read the facts and the spec

Read `out/<name>.trace.md` and the skill's `SKILL.md` (plus any supporting
files that the trace references). Pay attention to:

- `mismatch=clear` rows: the agent expected one thing and observed another.
- `verification=assumed` rows: claims made without a checking tool call.
- tool errors and non-zero exits, plus `status_unverified` when every tool
  payload in a turn was truncated.
- repeated reads or repeated commands.
- the **Hotspots** section: long reasoning, repeated calls, tool errors and
  stuck validators, with labelled mid-reasoning windows.
- the **Validator loop** grid: rules that are `fixed`, `stuck`, `oscillating`,
  `regressed` or `never_passed`, and any exit-0 semantic failure.
- the outcome-check header when one was run: `ok`, `failed`, `timeout` or
  `artifact_missing`, and any `claim_vs_outcome` flag.
- context growth and turns with high reasoning but little output.
- the final turn versus the last successful verification.

### 3. Drill into the raw turns

Summaries are an index, not evidence. Before writing a finding about a
specific turn, inspect it:

```sh
python scripts/session_debug.py drill <session.json> <turn-id> [<turn-id> ...] --chars 9000
```

Cap this at roughly five turns per session. Prefer turns where a summary says
`mismatch=clear`, `verification=assumed`, or a tool returned an error. If the
raw content is truncated, do not infer what is missing.

### 4. Write the diagnosis

Write `out/<name>.report.md` with:

```markdown
# Session debug report

## Verdict
What happened, whether the skill worked, and the main reason.

## Findings
### F1 — <category> (<severity>, confidence <0-1>) [verified|partial|unverifiable_truncated]
Turns: `msg_...`
- Observation: what the trace shows, with concrete evidence.
- Inference: why it matters and the likely cause.
- Evidence: `msg_...` source=<reasoning|text|tool_input|tool_output>
  "<verbatim quote <=200 chars>" (verification: <status>)

## Proposed skill changes
### `SKILL.md` (or a specific supporting file)
- Change: the exact edit.
- Rationale: which finding it addresses.
- Evidence: turn IDs.

## Open questions
Anything that needs a raw turn, a full export, or a user decision.
```

Rules:

- Every finding cites turn IDs and at least one verbatim evidence quote from a
  visible turn. Do not paraphrase a quote or invent a turn ID.
- Mark each finding `verified`, `partial`, `unverifiable_truncated` or
  `unverified`. Quotes outside a truncated prefix are unverifiable, not wrong;
  quotes missing from a complete turn are unverified and belong in a separate
  **Unverified findings** section with confidence capped at 0.30.
- Separate observation from inference.
- Weigh tool results above the agent's stated reasoning.
- Do not blame the skill for a choice the evidence does not support; consider
  that the instruction may be missing or ambiguous.
- If the source is degraded, say so and cap confidence.
- Prefer 3-6 high-value findings over a long list of speculative ones.

### 5. Optional: automated analysis and recall test

For a batch/CI run, the bundled script can call a high-end model. **Inside
OpenCode, skip this step**: you are already the high-end model selected in the
status line (for example Nemotron Ultra at high effort), so writing the report
yourself is cheaper and better than spawning a nested `opencode run`.

```sh
python scripts/session_debug.py analyze \
  out/<name>.facts.json out/<name>.summaries.json \
  --skill-md <skill-dir> --drill \
  -o out/<name>.analysis.json
```

`--drill` allows at most one follow-up pass with raw evidence for up to five
turns. `--effort low|high|max` maps to the provider's reasoning effort; leave
it unset for the provider default. On the synthetic fixture, `--effort low`
was cheaper but asked for no drill-down and missed one known fault, so treat
it as a smoke test rather than a substitute for the default run. Analysis JSON
v2 adds evidence items and verification statuses; the script makes one repair
retry when evidence fails, unless `--no-repair` is passed.

To judge the product as well as the process, add an optional artifact check:

```sh
python scripts/session_debug.py analyze out/<name>.facts.json \
  out/<name>.summaries.json --skill-md <skill-dir> \
  --artifact out/final.abc \
  --check "python <skill-dir>/scripts/validate.py --score {artifact}"
```

Then score recall:

```sh
python scripts/session_debug.py validate \
  out/<name>.analysis.json <expected-faults.json>
```

`validate` is strict by default: one finding must contain the keyword
condition *and* cite an expected turn. `--match-mode legacy` reproduces the
v1.0.0 score. The result reports recall and an informational `precision_proxy`;
it is not a precision gate.

## Cost model

- Summaries: one call per turn to the cheap model (default
  `opencode/flint-40b-free`, free). On the synthetic 17-turn fixture the paid
  `deepseek-flash` baseline was ~12.8k prompt and ~2.8k completion tokens in
  ~4 seconds with six workers; the free models are slower but cost nothing.
- Caching: summaries are keyed by a hash of the exact prompt, so reruns and
  unchanged turns are free, including across different skills and projects.
  The cache lives in `~/.cache/session-debugger/summaries` by default; override
  it with `--cache-dir` or `SESSION_DEBUGGER_CACHE`.
- High-end: you are the high-end model. Read the merged trace, drill into a
  handful of turns, and stop. Do not re-summarize every turn yourself.
- The direct API path is deliberate: a fresh opencode agent call carries ~6k
  tokens of system prompt and tool definitions, which would dominate a
  per-turn summary.

## Guardrails

- Deterministic facts are authoritative. A summary never decides whether a tool
  failed.
- Summaries describe; they do not diagnose. Causal claims belong in your report.
- Never invent a tool output, file content, error, quote, turn ID, or
  observation.
- Do not treat the agent's reasoning as faithful. It is a hint; tool results
  are stronger evidence.
- When an outcome check ran, its exit status and artifact fingerprint are
  authoritative over the agent's claim that the deliverable works.
- Do not send whole 60 KB tool outputs to the summarizer. The script clips head,
  tail, and error-looking lines.
- Cap drill-downs. A single-shot analysis plus five raw turns is the intended
  budget.

## Files

- `scripts/session_debug.py` — CLI (`extract`, `summarize`, `merge`,
  `prepare`, `drill`, `analyze`, `models`, `report`, `compare`, `validate`,
  `demo`).
- `scripts/sd/models.py` — OpenCode catalog adapter, tier config validation and
  typo suggestions.
- `scripts/sd/core.py` — input adapters, deterministic facts, aggregates,
  rendering.
- `scripts/sd/summarize.py` — cheap fan-out, hotspot windows and cache.
- `scripts/sd/analyze.py` — optional high-end pass, evidence repair, report
  rendering, recall validation.
- `scripts/sd/evidence.py` — visible-text index and quote verification.
- `scripts/sd/hotspots.py` — deterministic hotspot ranking and window
  extraction.
- `scripts/sd/validators.py` — validator-run parsing and loop classification.
- `scripts/sd/outcome.py` — final-artifact check, presets and config.
- `scripts/sd/llm.py` — minimal direct DeepSeek client.
