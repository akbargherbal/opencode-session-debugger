# Session Debugger 1.0.0

Debug an OpenCode agent **skill** by reviewing a real session: a deterministic
sidecar extracts facts, a cheap model summarizes each turn, and a high-end model
(or the OpenCode agent itself) reads the merged trace, drills into raw turns,
and produces evidence-backed findings plus concrete skill edits.

Nothing is tied to a particular skill domain. You supply a session export and
the skill directory; everything else has a default.

## Fastest path

Say your session export is `x.json`.

**In OpenCode** (after installing the skill once — see below):

1. `cd` to the project where you ran `./install.sh` and start OpenCode.
2. Type:

   ```
   Use session-debugger to debug x.json
   ```

That is the whole prompt. The skill prepares the trace, reads it, drills into
raw turns, and writes `debug-out/x.trace.md` and `debug-out/x.report.md`.

**Without OpenCode** (no install needed):

```sh
./bin/debug-session x.json --analyze        # full report, free defaults, no key
./bin/debug-session x.json                  # deterministic trace only
```

Add `--skill /path/to/your-skill` when you want the report to diagnose the
skill (recommended), not just the session.

## Requirements

- Python **3.10+** (standard library only — no `pip install`)
- No API key needed for the defaults (free `opencode/*` models). A
  `DEEPSEEK_API_KEY` is only required if you opt into the paid DeepSeek models.
- Bash on Linux/macOS. On Windows, use WSL.

## 60-second start

```sh
unzip session-debugger-1.0.0.zip
cd session-debugger

# 1. Install the skill for OpenCode (project or global):
./install.sh --project /path/to/your/project     # or: ./install.sh --global

# 2. (optional) no key needed for the free defaults. Only add one for DeepSeek:
# printf 'DEEPSEEK_API_KEY=%s\n' 'sk-...' > .env

# 3. Debug a session:
./bin/debug-session /path/to/session.json \
  --skill /path/to/your-skill \
  --analyze
```

That writes `./debug-out/<name>.trace.md` and `./debug-out/<name>.analysis.md`.
Open the report and apply the proposed skill changes.

**The only two inputs are the session and the skill directory.** If you omit
`--skill`, the analysis still reviews the session but cannot diagnose the skill.

## Install options

| command | result |
|---|---|
| `./install.sh` | skill goes to `./.opencode/skills/session-debugger` |
| `./install.sh --project DIR` | skill goes to `DIR/.opencode/skills/session-debugger` |
| `./install.sh --global` | skill goes to `${XDG_CONFIG_HOME:-~/.config}/opencode/skills/session-debugger` |
| `./install.sh --with-config` | also writes a minimal `opencode.json` if the project has none |
| `./install.sh --force` | replace an existing installation |

OpenCode **auto-discovers** `.opencode/skills/`, so no `opencode.json` is
required. The included template is only `$schema`; add your own permissions or
extra skill paths to it if you want them.

## Configuration

| setting | required | default | how |
|---|---|---|---|
| session | yes | — | positional argument |
| target skill | strongly recommended | — | `--skill <dir-or-SKILL.md>` |
| `DEEPSEEK_API_KEY` | only for paid DeepSeek models | — | `.env` or environment |
| `DEEPSEEK_BASE_URL` | no | `https://api.deepseek.com` | `.env` |
| summary cache | no | `~/.cache/session-debugger/summaries` | `SESSION_DEBUGGER_CACHE` or `--cache-dir` |
| cheap model | no | `opencode/flint-40b-free` | `--cheap-model` |
| analysis model | no | `opencode/deepseek-v4.1-flash-free` | `--model` |
| reasoning effort | no | provider default | `--effort low\|high\|max` |

The defaults are free OpenCode models, so the tool works with **no API key**.
`.env` is loaded from the package directory and the current directory (current
directory wins). Exporting the variables also works.

## Free OpenCode models (the defaults)

You do not need a DeepSeek key. Any `opencode/*` model works with no API key:

```
opencode/hy4-flash-free
opencode/flint-40b-free            <- default for the cheap/summarizer tier
opencode/deepseek-v4.1-flash-free  <- default for the high-end/analysis tier
opencode/nemotron-3.5-super-vl-free
opencode/nemotron-3.5-lightning-free
opencode/big-pickle
opencode/mimo-v2.6-flash-free
opencode/iceman-free
```

To go back to the paid DeepSeek models, pass `--cheap-model deepseek-flash`
and `--model deepseek-v4-pro` (plus `DEEPSEEK_API_KEY`).

| tier | how to use a free model |
|---|---|
| high-end (agent) | just run inside OpenCode — the agent uses whatever model is selected. No flag. |
| summaries | `--cheap-model opencode/flint-40b-free` |
| automated analysis | `--model opencode/deepseek-v4.1-flash-free` |

```sh
# fully free, no DEEPSEEK_API_KEY — these are the defaults:
./bin/debug-session x.json \
  --skill my-skill \
  --analyze
```

Caveats:

- Free models go through `opencode run`, which adds ~6k input tokens per call.
  Free is free, so this only costs wall-clock time; a 17-turn session takes a
  minute or two.
- Summary quality tracks the model. The default cheap model (`flint-40b-free`)
  produced weaker, more generic summaries than `deepseek-flash` in testing; pass
  `--cheap-model opencode/deepseek-v4.1-flash-free` if you want tighter
  summaries at a bit more time.

## Use inside OpenCode

After `./install.sh`, open the project in OpenCode and ask:

> Use the session-debugger skill on `exports/session.json` with `./my-skill`.

The skill walks the agent through: prepare the trace → read the merged table →
drill into up to five raw turns → write the report and skill edits. The agent
uses the skill base directory OpenCode reports, so project and global installs
both work.

## Use without OpenCode

```sh
./bin/session-debug --help        # full CLI: extract, summarize, merge,
                                  # prepare, drill, analyze, report, compare,
                                  # validate, demo
./bin/debug-session SESSION --skill SKILL [--analyze]
./selftest.sh                     # offline self-check
./selftest.sh --online            # also checks the API key on two turns
```

Useful partial runs:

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
```

## What you get

| file | contents |
|---|---|
| `debug-out/<name>.facts.json` | deterministic facts: tools, statuses, exit codes, durations, tokens, context, truncation, repeated calls |
| `debug-out/<name>.summaries.json` | one structured summary per turn (intent, action, expected, observed, mismatch, verification, anchors) |
| `debug-out/<name>.trace.md` | the merged, human/LLM-readable table plus notable turn details |
| `debug-out/<name>.trace.jsonl` | one JSON object per turn |
| `debug-out/<name>.analysis.md` | verdict, findings with turn IDs, proposed skill changes, open questions |

## How it works

1. **Deterministic extraction.** No LLM. Tool results, exit codes and token
   counts are authoritative and are never inferred from prose.
2. **Cheap per-turn summaries.** One call per turn to the cheap model (default
   `opencode/flint-40b-free`, free). Calls run in parallel and are cached by a
   hash of the exact prompt, so reruns are free and nothing is skill-specific.
3. **Merge.** Facts and summaries are joined by message ID.
4. **High-end analysis.** Either the OpenCode agent reads the trace, or
   `--analyze` calls the analysis model (default
   `opencode/deepseek-v4.1-flash-free`, free) once, with one optional capped
   drill-down pass over at most five raw turns.
5. **Report.** Findings cite turns, separate observation from inference, and
   propose edits to specific files.

Cost on the bundled 17-turn fixture: summaries ~12.8k prompt + ~2.8k completion
tokens in ~4 s; one default analysis ~8.9k prompt + ~8.9k completion tokens.

## Troubleshooting

**`prepare` refuses to summarize.** The export is truncated (common when a
session was clipped to save tokens). Use a full export, or pass
`--allow-degraded` and treat the result as low-confidence.

**No summaries were produced.** `DEEPSEEK_API_KEY` is missing; the wrapper
falls back to a deterministic trace and says so. Add it to `.env`.

**The skill is not listed in OpenCode.** Confirm the path is
`.opencode/skills/session-debugger/SKILL.md` (or the global equivalent) and use
the ID `session-debugger`, not the display name `Session Debugger`.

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
│       └── sd/{core,summarize,analyze,llm}.py
├── examples/                  # synthetic 7-fault fixture, safe to delete
├── tests/                     # deterministic unit tests (no API calls)
├── .env.example
└── opencode.json.example
```

## Limits

- One session per run. Compare sessions with `./bin/session-debug compare`.
- Summaries are an index, not evidence. Content-level bugs need a drill-down
  and a final-artifact check.
- Large tool outputs are clipped head/tail/error-lines before summarization.
- The skill spec loader inlines text files up to 20 KB each and 40 KB total.
- The default analysis is single-shot. It will not chase a long chain of
  hypotheses; that is deliberate for cost and predictability.
