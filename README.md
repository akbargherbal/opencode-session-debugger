# Session Debugger

Debug an OpenCode agent **skill** by reviewing a real session: a deterministic
sidecar extracts facts, a cheap model summarizes each turn, and a high-end model
(or the OpenCode agent itself) reads the merged trace, drills into raw turns,
and produces evidence-backed findings plus concrete skill edits.

Nothing is tied to a particular skill domain. You supply a session export and
the skill directory; everything else has a default.

**Status:** v1.1.0 (quote-level evidence verification, hotspot reasoning windows,
validator-loop analysis, optional final-artifact check) plus the unreleased
per-project model config and the `models` command.

## Contents

- [Quick start](#quick-start)
- [Requirements](#requirements)
- [Install](#install)
- [Models](#models)
  - [Defaults](#defaults)
  - [Per-project config](#per-project-config)
  - [Validation and variants](#validation-and-variants)
  - [Listing available models](#listing-available-models)
- [Running](#running)
  - [Inside OpenCode](#inside-opencode)
  - [Command line](#command-line)
  - [Partial runs](#partial-runs)
- [Configuration reference](#configuration-reference)
- [Output](#output)
- [How it works](#how-it-works)
- [Trustworthy reports](#trustworthy-reports)
- [Final-artifact check](#final-artifact-check-optional)
- [Validator protocol for skill authors](#validator-protocol-for-skill-authors)
- [Troubleshooting](#troubleshooting)
- [Layout](#layout)
- [Limits](#limits)

## Quick start

Say your session export is `x.json`.

```sh
# 1. Install the skill for OpenCode (project or global):
./install.sh --project /path/to/your/project     # or: ./install.sh --global

# 2. Debug a session from the CLI (free defaults, no key):
./bin/debug-session x.json \
  --skill /path/to/your-skill \
  --analyze
```

That writes `./debug-out/<name>.trace.md` and `./debug-out/<name>.analysis.md`.

**In OpenCode**, after installing the skill, `cd` to the project and type:

```
Use session-debugger to debug x.json
```

The skill prepares the trace, reads it, drills into raw turns, and writes
`debug-out/x.trace.md` and `debug-out/x.report.md`. Inside OpenCode the agent is
the high-end model, so no `--analyze` call is needed.

**The only two inputs are the session and the skill directory.** If you omit
`--skill`, the analysis still reviews the session but cannot diagnose the skill.

## Requirements

- Python **3.10+** (standard library only — no `pip install`)
- No API key needed for the defaults (free `opencode/*` models). A
  `DEEPSEEK_API_KEY` is only required if you opt into paid DeepSeek models or
  use a bare legacy DeepSeek id.
- Bash on Linux/macOS. On Windows, use WSL.

## Install

| command | result |
|---|---|
| `./install.sh` | skill goes to `./.opencode/skills/session-debugger` |
| `./install.sh --project DIR` | skill goes to `DIR/.opencode/skills/session-debugger` |
| `./install.sh --global` | skill goes to `${XDG_CONFIG_HOME:-~/.config}/opencode/skills/session-debugger` |
| `./install.sh --with-config` | also writes a minimal `opencode.json` if the project has none |
| `./install.sh --force` | replace an existing installation |

OpenCode **auto-discovers** `.opencode/skills/`, so no `opencode.json` is
required. The included template is only `$schema`; add your own permissions or
extra skill paths if you want them.

## Models

The tool has two tiers:

| tier | used by | default |
|---|---|---|
| **cheap** | per-turn summaries in `prepare` / `summarize` | `opencode/flint-40b-free` |
| **strong** | optional `--analyze` batch pass | `opencode/deepseek-v4.1-flash-free` |

Inside OpenCode, you are the strong tier: the agent reads the trace and writes
the report, so only the cheap tier needs a model. Use `--analyze` for batch or
CI runs where no agent is in the loop.

### Defaults

The defaults are free and need no API key. They route through `opencode run`, so
the `opencode` CLI must be installed and able to run the requested model.

To use paid DeepSeek models directly, pass `--cheap-model deepseek/deepseek-flash`
and `--model deepseek/deepseek-v4-pro`, and set `DEEPSEEK_API_KEY`.

Free defaults, at a glance:

```
opencode/flint-40b-free            <- cheap tier
opencode/deepseek-v4.1-flash-free  <- strong tier (batch analysis)
```

Other free ids seen recently (may change): `opencode/hy4-flash-free`,
`opencode/nemotron-3.5-super-vl-free`, `opencode/nemotron-3.5-lightning-free`,
`opencode/big-pickle`, `opencode/mimo-v2.6-flash-free`, `opencode/iceman-free`.

The live list changes over time; ask the tool instead of trusting a hardcoded
snapshot.

Caveats:

- Free models go through `opencode run`, which adds ~6k input tokens per call.
  Free is free, so this only costs wall-clock time; a 17-turn session takes a
  minute or two.
- Summary quality tracks the model. The default cheap model (`flint-40b-free`)
  produced weaker, more generic summaries than `deepseek-flash` in testing; pass
  `--cheap-model opencode/deepseek-v4.1-flash-free` if you want tighter
  summaries at a bit more time.

### Per-project config

Pin the tiers in `.session-debugger.json` (in the project root, or point at it
with `--config FILE`). Copy [`config.json.example`](config.json.example) to
`.session-debugger.json`, or pass `--config config.json`:

```json
{
  "models": {
    "cheap":  "opencode/flint-40b-free",
    "strong": { "model": "deepseek/deepseek-v4-pro" }
  },
  "providers": { "exclude": ["volcengine"] }
}
```

Inside OpenCode you are the strong tier, so set `cheap` only and omit `strong`;
it is only used by the optional `--analyze` pass.
`config.json.example` is the minimal in-OpenCode form.

Resolution order per tier: CLI flag → config → built-in default.

### Validation and variants

Ids are `provider/model`. Append `#variant` to pick a reasoning variant that
OpenCode advertises for the model (for example
`opencode/deepseek-v4.1-flash-free#low`), or use the object form
`{"model": "...", "variant": "low"}`.

Ids are validated against OpenCode's live catalog, which lists the free
`opencode/*` models plus every provider whose credentials are in the
environment. A typo fails before any model call and suggests the closest real
ids:

```sh
$ python skill/scripts/session_debug.py models --check opencode/flint-40b-fre
error: model 'opencode/flint-40b-fre' is not an available model
  did you mean:
    opencode/flint-40b-free (free ctx=262,144)
    opencode/iceman-free (free ctx=262,144)
    ...
```

`providers.exclude` hides a provider even while its key is still present in the
running server's environment; `SESSION_DEBUGGER_EXCLUDE_PROVIDERS=a,b` does the
same from the environment. Set `--no-validate-models` or
`SESSION_DEBUGGER_VALIDATE_MODELS=0` to skip validation. If the catalog cannot
be reached, the tool prints a note and continues with the raw id. The catalog is
cached for ten minutes under `~/.cache/session-debugger/models.json`
(`SESSION_DEBUGGER_MODELS_TTL` seconds, `0` disables the cache).

### Listing available models

```sh
python skill/scripts/session_debug.py models              # available models
python skill/scripts/session_debug.py models --free       # zero-cost only
python skill/scripts/session_debug.py models --provider deepseek
python skill/scripts/session_debug.py models --json       # machine-readable
python skill/scripts/session_debug.py models --check ID   # validate one id
```

## Running

### Inside OpenCode

After `./install.sh`, open the project in OpenCode and ask:

> Use the session-debugger skill on `exports/session.json` with `./my-skill`.

The skill walks the agent through: prepare the trace → read the merged table →
drill into up to five raw turns → write the report and skill edits. The agent
uses the skill base directory OpenCode reports, so project and global installs
both work.

If you keep a model config outside the project, name it in the prompt and the
agent passes it through:

> Use the session-debugger skill; model config `/content/config.json`; session
> `@h_ds_debug.json`; skill `@my-skill.zip` (unzip it first). Do not run
> `analyze`; you are the high-end model.

### Command line

```sh
./bin/session-debug --help        # full CLI: extract, summarize, merge,
                                  # prepare, drill, analyze, models, report,
                                  # compare, validate, demo
./bin/debug-session SESSION --skill SKILL [--analyze]
./selftest.sh                     # offline self-check
./selftest.sh --online            # also checks the API key on two turns
```

### Partial runs

```sh
# deterministic only, no key, no network
./bin/debug-session session.json --skill my-skill --no-summaries

# cheap dry run: summarize the first 5 turns only
./bin/debug-session session.json --skill my-skill --limit 5

# analysis without the drill-down pass
./bin/debug-session session.json --skill my-skill --analyze --no-drill

# recall test against a file of known faults
./bin/debug-session session.json --skill my-skill --analyze \
  --expected known-faults.json

# check the final deliverable, then analyze the process and the product
./bin/debug-session session.json --skill my-skill --analyze \
  --artifact debug-out/final.abc \
  --check "python my-skill/scripts/validate.py --score {artifact}"
```

## Configuration reference

| setting | required | default | how |
|---|---|---|---|
| session | yes | — | positional argument |
| target skill | strongly recommended | — | `--skill <dir-or-SKILL.md>` |
| `DEEPSEEK_API_KEY` | only for paid DeepSeek models | — | `.env` or environment |
| `DEEPSEEK_BASE_URL` | no | `https://api.deepseek.com` | `.env` |
| summary cache | no | `~/.cache/session-debugger/summaries` | `SESSION_DEBUGGER_CACHE` or `--cache-dir` |
| cheap model | no | `models.cheap` in config, then `opencode/flint-40b-free` | `--cheap-model` / `--model` |
| analysis model | no | `models.strong` in config, then `opencode/deepseek-v4.1-flash-free` | `--model` |
| excluded providers | no | — | `providers.exclude` in config or `SESSION_DEBUGGER_EXCLUDE_PROVIDERS` |
| model validation | no | on when the catalog is reachable | `--no-validate-models` |
| reasoning effort | no | provider default | `--effort low\|high\|max` |
| hotspot markers | no | built-in English list | `--markers-file FILE` |
| validator detection | no | `validate\|check\|lint\|verify` | `--validator-pattern REGEX` |
| final artifact | no | off | `--artifact PATH` (or `auto`) |
| outcome checker | no | off | `--check "CMD {artifact}"` or `--check-preset NAME` |
| checker timeout | no | 60 s | `--check-timeout SEC` |
| config file | no | `.session-debugger.json` | `--config FILE` |

The defaults are free OpenCode models, so the tool works with **no API key**.
`.env` is loaded from the package directory and the current directory (current
directory wins). Exporting the variables also works.

## Output

| file | contents |
|---|---|
| `debug-out/<name>.facts.json` | deterministic facts: tools, statuses, exit codes, durations, tokens, context, truncation, repeated calls, hotspots, validator runs, outcome |
| `debug-out/<name>.summaries.json` | one structured summary per turn (intent, action, expected, observed, mismatch, verification, anchors) |
| `debug-out/<name>.trace.md` | the merged, human/LLM-readable table, hotspots, validator-loop grid and notable turn details |
| `debug-out/<name>.trace.jsonl` | one JSON object per turn |
| `debug-out/<name>.analysis.md` | `--analyze` output: verdict, evidence-verified findings, verification badges, proposed skill changes, open questions |
| `debug-out/<name>.report.md` | the report the OpenCode agent writes in the interactive workflow |

## How it works

1. **Deterministic extraction.** No LLM. Tool results, exit codes and token
   counts are authoritative and are never inferred from prose.
2. **Cheap per-turn summaries.** One call per turn to the cheap model (default
   `opencode/flint-40b-free`, free). Calls run in parallel and are cached by a
   hash of the exact prompt, so reruns are free and nothing is skill-specific.
   Hotspot turns use marker windows in the user prompt; non-hotspot prompts are
   byte-identical to v1.0.0, preserving old cache entries.
3. **Merge.** Facts and summaries are joined by message ID. Validator runs and
   hotspot windows are annotated before rendering.
4. **High-end analysis.** Either the OpenCode agent reads the trace, or
   `--analyze` calls the analysis model (default
   `opencode/deepseek-v4.1-flash-free`, free) once, with one optional capped
   drill-down pass over at most five raw turns.
5. **Verify and report.** Turn IDs and quotes are checked against the visible
   raw text. Unverified findings are demoted, a verification badge and summary
   line are added, and the outcome check (when supplied) is authoritative.

Cost on the bundled 17-turn fixture with the free defaults (via `opencode`):
summaries ~22.3k prompt + ~35.8k completion tokens; one default analysis pass
~15k prompt + ~3.1k completion + ~14k reasoning tokens. Free models cost no
money but add wall-clock time; the paid DeepSeek baseline is smaller.

## Trustworthy reports

- **Strict recall.** `validate` requires the keyword and the cited turn to occur
  in the *same* finding or skill change. Use `--match-mode legacy` to reproduce
  the old, looser v1.0.0 score for comparison. The output lists which finding
  matched each fault and an informational `precision_proxy`.
- **Evidence verification.** Analysis JSON schema v2 adds
  `findings[].evidence = [{turn, quote, source}]`. Quotes must exist in the
  visible turn text (NFKC-normalised, whitespace and case ignored). A missing
  turn is dropped; a missing quote on a complete turn moves the finding to
  **Unverified findings** and caps its confidence at 0.30. A quote that falls
  outside a truncated prefix is marked `unverifiable_truncated`, not failed.
  The analysis model gets one repair retry (`--no-repair` disables it).
- **Hotspot windows.** Long reasoning turns are ranked deterministically
  (reasoning tokens, duration, unusual size, repeated calls, tool errors,
  stuck validators). The summarizer and analyst see labelled head, tail and
  mid-text windows around pivot words (`wait`, `actually`, `recompute`, ...),
  so a mid-reasoning change of mind is no longer clipped away.
- **Validator loops.** Tool calls matching `--validator-pattern` are parsed as
  JSONL (preferred) or legacy PASS/FAIL text. The trace shows a rule × run grid
  and classifies rules as `fixed`, `stuck`, `oscillating`, `regressed` or
  `never_passed`. Exit 0 with a FAIL line is reported as a semantic failure.
- **Truncation-aware facts.** A truncated export no longer creates a false
  `x9 ?()` repeated-call signal. `tool_errors` stays an integer in JSON;
  `tool_errors_status` becomes `unknown_truncated` when the error count cannot
  be trusted.

## Final-artifact check (optional)

The process can look healthy while the deliverable is broken. Pass a
user-supplied checker and the tool records exit code, duration, clipped output,
and the artifact SHA-256/size in `facts.outcome`:

```sh
./bin/debug-session session.json \
  --artifact debug-out/final.abc \
  --check "python my-skill/scripts/validate.py --score {artifact}" \
  --check-timeout 60
```

The result is rendered in the trace header and supplied to the analysis as an
**authoritative** outcome block. If the final turn claims success while the
checker failed or timed out, the turn gets a heuristic `claim_vs_outcome` flag.
Presets live in `skill/scripts/sd/presets/`; `--check-preset abc-maqam` runs the
bundled example validator (add `--maqam kurd` for skills that take a maqam).

The same settings can live in `.session-debugger.json`:

```json
{
  "artifact": "out/final.abc",
  "check": "python my-skill/scripts/validate.py --score {artifact}",
  "check_timeout": 60
}
```

**Security:** the checker command comes only from the command line or an
explicit `.session-debugger.json`; it is never derived from session content.
It runs with `shell=False`, `shlex.split`, and a timeout. `--artifact auto`
uses the last `write`/`edit` path and is off by default.

## Validator protocol for skill authors

JSONL output is additive: keep your human-readable PASS/FAIL text if you like,
and print one object per rule. The analyzer prefers these lines:

```python
import json
print(json.dumps({"rule": "bar_duration", "pass": False,
                  "value": "7.5/8", "where": "verse_1:bar3"}))
```

Required keys are `rule` and `pass`; `value`, `where`, and `message` are
optional. A top-level `{"rules": [...]}` object also works. The bundled
`examples/abc-score-writer/scripts/validate.py` demonstrates both formats.

## Troubleshooting

**`prepare` refuses to summarize.** The export is truncated (common when a
session was clipped to save tokens). Use a full export, or pass
`--allow-degraded` and treat the result as low-confidence.

**No summaries were produced.** For the free defaults, make sure the `opencode`
CLI is installed and can run the requested model. For paid DeepSeek models, set
`DEEPSEEK_API_KEY` in `.env` or the environment. The wrapper falls back to a
deterministic trace and says so.

**A configured model is rejected.** The id is not in OpenCode's live catalog, or
it is ambiguous. Run `models --check <id>` to see ranked suggestions, or
`models --provider <provider>` to list what is available. A `#variant` must be
one the catalog advertises for that model.

**The config is ignored.** The tool reads `.session-debugger.json` from the
current directory, not from the skill directory. If the file lives elsewhere,
pass it explicitly: `prepare ... --config /path/to/config.json`.

**The skill is not listed in OpenCode.** Confirm the path is
`.opencode/skills/session-debugger/SKILL.md` (or the global equivalent) and use
the ID `session-debugger`, not the display name `Session Debugger`.

**A skill is attached as a zip.** The scripts do not read archives. Unzip it
first and point `--skill` at the directory containing `SKILL.md`.

**The analysis blames a script that is only a fixture stub.** The example's
`validate.py` scripts a failure; real skills read real files. See
`examples/README.md`.

**`python3` is missing but `python` exists.** Set `PYTHON=python` in the
environment; all wrappers honor it.

**A content bug is missing from the report.** Summaries are lossy by design.
Use `./bin/session-debug drill <session.json> <turn-id> --chars 9000` and check
the final artifact; then add the turn to `--expected` for the next run.

## Layout

```
session-debugger/
├── install.sh                 # install the skill for OpenCode
├── selftest.sh                # offline (and optional online) self-check
├── bin/
│   ├── debug-session          # one-command prepare (+ analyze)
│   └── session-debug          # full CLI
├── skill/                     # the actual skill (copied by install.sh)
│   ├── SKILL.md
│   └── scripts/
│       ├── session_debug.py
│       └── sd/
│           ├── core.py, summarize.py, analyze.py
│           ├── models.py, llm.py
│           ├── evidence.py, hotspots.py, validators.py, outcome.py
│           └── presets/abc-maqam.json
├── examples/                  # synthetic fixture and sample skill
├── tests/                     # deterministic unit tests (no API calls)
├── docs/                      # design and fix plans
├── config.json.example        # minimal per-project model config
├── .env.example
└── opencode.json.example
```

## Limits

- One session per run. Compare sessions with `./bin/session-debug compare`.
- Summaries are an index, not evidence. The evidence verifier checks that a
  quote exists, not that the inference is correct. Content-level bugs still
  need a drill-down and a final-artifact check.
- Large tool outputs are clipped head/tail/error-lines before summarization;
  hotspot reasoning windows are capped at roughly 3.5K chars per turn and 12K
  chars in the analysis prompt.
- Validator classification is deterministic and conservative. Truncated
  payloads are reported as `unknown` and excluded from stuck/oscillation
  inference.
- The outcome checker is user-supplied and domain-specific. It is not a
  general correctness proof of the artifact.
- The skill spec loader inlines text files up to 20 KB each and 40 KB total.
- The default analysis is single-shot. It will not chase a long chain of
  hypotheses; that is deliberate for cost and predictability.
