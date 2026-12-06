# Per-project model tiers: plan

| | |
|---|---|
| **Status** | Implementing now |
| **Scope** | Configurable cheap/strong model tiers, validated against the live OpenCode catalog |
| **Constraints** | Python 3.10+, stdlib only, offline-safe degrade, no breaking CLI changes |

## 1. Goal

Let a project pick its own models in `.session-debugger.json`:

```json
{
  "models": {
    "cheap":  "opencode/flint-40b-free",
    "strong": { "model": "deepseek/deepseek-v4-pro", "variant": "high" }
  },
  "providers": { "exclude": ["volcengine"] }
}
```

and fail **early and actionably** on a typo instead of late inside `opencode run`.
Validation reuses OpenCode's own catalog, which already knows the free
`opencode/*` models and every provider whose credentials exist in the
environment.

## 2. Data source

Primary: `opencode api GET /api/model` → `{ "data": [ModelInfo, ...] }`.
Each entry carries `providerID`, `modelID`, `name`, `cost[]`, `limit`,
`enabled`, `status`, `variants`, `capabilities`.

Fallback: `opencode models` (stable text, one `provider/model` per line, no
metadata).

Both are cached at `~/.cache/session-debugger/models.json` for 10 minutes
(`SESSION_DEBUGGER_MODELS_TTL`). If both fail (offline, no binary) validation
is skipped with a one-line warning; the run proceeds with the raw spec.

Derived signals:

- **free** — every `cost[]` input/output is `0`. Catches `big-pickle` and
  `gemma-4-*`, which are free without a `-free` suffix.
- **available** — presence in the catalog. Providers without env credentials
  are absent, which is exactly the set the user can use.
- **excluded** — `providers.exclude` in config, plus
  `SESSION_DEBUGGER_EXCLUDE_PROVIDERS=a,b`.

## 3. Resolution order

For each tier, highest priority first:

1. CLI flag (`--model`, used as cheap for `summarize`/`prepare`, strong for `analyze`)
2. `models.cheap` / `models.strong` in `.session-debugger.json`
3. Built-in default (`DEFAULT_CHEAP_MODEL` / `DEFAULT_STRONG_MODEL`)

Specs accept a string or `{ "model": "..." }`. A `variant` key (or a
`provider/model#variant` string) selects a reasoning variant advertised by the
catalog and is preserved through routing.

## 4. Validation and suggestions

1. Normalize `provider/model`; case-insensitive match against the catalog.
2. A bare id is mapped to its unique `provider/id`; ambiguous ids list the
   candidates.
3. On no match, `difflib` ranks close ids and bare model ids, filtered by
   excluded providers, and the error lists the top five with `free`/`paid`
   and provider annotations.
4. `--no-validate-models` (or `SESSION_DEBUGGER_VALIDATE_MODELS=0`) skips all
   of this; catalog failure degrades automatically.

Validation happens in the CLI layer before the run starts, so a bad config
costs nothing.

## 5. Routing

Canonical ids are `provider/model`.

| id | client |
|---|---|
| `opencode/*` | `OpenCodeClient` (`opencode run`, no key) |
| `deepseek/*` | `DeepSeekClient` (direct HTTP, prefix stripped) |
| other `provider/*` | `OpenCodeClient` (OpenCode resolves credentials) |
| bare id (legacy) | `DeepSeekClient` (unchanged behavior) |

`is_self_analysis` compares the last path segment so `deepseek/deepseek-flash`
matches a session recorded as `deepseek-flash`.

## 6. CLI

New subcommand:

```
session_debug.py models [--config FILE] [--json] [--free] [--provider NAME]
                        [--check MODEL]
```

- default: table of available models (`id`, free/paid, context, status, name)
- `--free`: only zero-cost models
- `--provider deepseek`: filter
- `--check X`: resolve one spec and print suggestions on failure
- `--json`: machine-readable catalog

## 7. Volcengine Ark removal

Ark is legacy. Remove the `ARK_API_KEY` exports from `~/.bashrc` and
`~/.profile` (with backups), and add `providers.exclude` support so a project
can hide a provider even while a credential is still present in the running
server's environment. The running OpenCode service keeps its inherited env
until restarted, so `providers.exclude` is the immediate guard.

## 8. Files

- `skill/scripts/sd/models.py` (new): catalog fetch/cache, resolution, suggestions
- `skill/scripts/sd/llm.py`: routing, prefix stripping
- `skill/scripts/sd/analyze.py`: provider-insensitive self-analysis match
- `skill/scripts/session_debug.py`: model resolution, `models` command, flags
- `README.md`, `CHANGELOG.md`: document config + command
- `tests/test_models.py` (new)

## 9. Non-goals

- Auto-tiering (picking cheap/strong from cost) — report only
- Downloading `models.dev` directly — it ignores local credentials
- Configuring providers beyond exclusion
