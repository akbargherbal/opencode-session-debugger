---
name: Session Debugger
description: Debug an AI agent skill by reconstructing a session trace, summarizing turns with a cheap model, and producing evidence-backed findings and skill edits.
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
   diagnosis is much weaker without it.
3. **Optional known-fault list** — if the user already knows what went wrong,
   use it as a recall test for the pipeline.

## Workflow

### 1. Prepare the trace

```sh
python scripts/session_debug.py prepare <session.json> \
  --out-dir out \
  --skill-name <skill-name>
```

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
- tool errors and non-zero exits.
- repeated reads or repeated commands.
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
### F1 — <category> (<severity>, confidence <0-1>)
Turns: `msg_...`
- Observation: what the trace shows, with concrete evidence.
- Inference: why it matters and the likely cause.

## Proposed skill changes
### `SKILL.md` (or a specific supporting file)
- Change: the exact edit.
- Rationale: which finding it addresses.
- Evidence: turn IDs.

## Open questions
Anything that needs a raw turn, a full export, or a user decision.
```

Rules:

- Every finding cites turn IDs.
- Separate observation from inference.
- Weigh tool results above the agent's stated reasoning.
- Do not blame the skill for a choice the evidence does not support; consider
  that the instruction may be missing or ambiguous.
- If the source is degraded, say so and cap confidence.
- Prefer 3-6 high-value findings over a long list of speculative ones.

### 5. Optional: automated analysis and recall test

For a batch/CI run, the bundled script can call a high-end model:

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
it as a smoke test rather than a substitute for the default run. Then:

```sh
python scripts/session_debug.py validate \
  out/<name>.analysis.json <expected-faults.json>
```

The validator reports recall, not precision. Use it to check that the pipeline
surfaces faults you already know about.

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
- Never invent a tool output, file content, error, or observation.
- Do not treat the agent's reasoning as faithful. It is a hint; tool results
  are stronger evidence.
- Do not send whole 60 KB tool outputs to the summarizer. The script clips head,
  tail, and error-looking lines.
- Cap drill-downs. A single-shot analysis plus five raw turns is the intended
  budget.

## Files

- `scripts/session_debug.py` — CLI (`extract`, `summarize`, `merge`,
  `prepare`, `drill`, `analyze`, `report`, `compare`, `validate`, `demo`).
- `scripts/sd/core.py` — input adapters, deterministic facts, aggregates,
  rendering.
- `scripts/sd/summarize.py` — cheap fan-out and cache.
- `scripts/sd/analyze.py` — optional high-end pass, report rendering, recall
  validation.
- `scripts/sd/llm.py` — minimal direct DeepSeek client.
