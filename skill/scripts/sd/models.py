"""Model catalog and per-project tier resolution.

OpenCode already maintains the list the user cares about: the free
``opencode/*`` models plus every provider whose credentials exist in the
environment.  ``opencode api GET /api/model`` exposes that list as JSON with
cost, limits and status, so the debugger can validate a project's model names
instead of failing late inside ``opencode run``.

This module is deliberately tolerant: if the catalog cannot be reached (no
binary, no server, offline) every resolver returns the user's raw spec and the
run continues.  Validation is a convenience, never a hard dependency.
"""

from __future__ import annotations

import difflib
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

DEFAULT_TTL = 600
CACHE_PATH = Path.home() / ".cache" / "session-debugger" / "models.json"
CATALOG_TIMEOUT = 20


class ModelCatalogError(RuntimeError):
    """The catalog could not be read."""


class ModelResolutionError(RuntimeError):
    """A configured model id does not exist or is ambiguous."""


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class ModelInfo:
    provider: str
    model: str
    name: str = ""
    cost_input: float | None = None
    cost_output: float | None = None
    context: int | None = None
    output_limit: int | None = None
    status: str = ""
    enabled: bool = True
    variants: list[str] = field(default_factory=list)
    variant: str | None = None

    @property
    def id(self) -> str:
        return f"{self.provider}/{self.model}"

    @property
    def spec(self) -> str:
        """The id OpenCode accepts, including an optional ``#variant``."""
        return f"{self.id}#{self.variant}" if self.variant else self.id

    @property
    def is_free(self) -> bool | None:
        """True when both token prices are zero; None when unknown."""
        if self.cost_input is None or self.cost_output is None:
            return None
        return self.cost_input == 0 and self.cost_output == 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "id": self.id,
            "name": self.name,
            "cost_input": self.cost_input,
            "cost_output": self.cost_output,
            "context": self.context,
            "output_limit": self.output_limit,
            "status": self.status,
            "enabled": self.enabled,
            "free": self.is_free,
            "variants": list(self.variants),
            "variant": self.variant,
        }


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _cost_pair(raw: Any) -> tuple[float | None, float | None]:
    """Return (input, output) from either API or models.dev cost shapes."""
    rows: list[dict[str, Any]] = []
    if isinstance(raw, list):
        rows = [row for row in raw if isinstance(row, dict)]
    elif isinstance(raw, dict):
        rows = [raw]
    if not rows:
        return None, None
    first = rows[0]
    return _number(first.get("input")), _number(first.get("output"))


def _variant_ids(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    ids: list[str] = []
    for row in raw:
        if isinstance(row, dict) and row.get("id"):
            ids.append(str(row["id"]))
    return ids


def _limit(raw: Any, key: str) -> int | None:
    if not isinstance(raw, dict):
        return None
    value = raw.get(key)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _model_from_api(row: dict[str, Any]) -> ModelInfo | None:
    provider = str(row.get("providerID") or "").strip()
    model = str(row.get("modelID") or "").strip()
    if not provider or not model:
        return None
    cost_in, cost_out = _cost_pair(row.get("cost"))
    return ModelInfo(
        provider=provider,
        model=model,
        name=str(row.get("name") or model),
        cost_input=cost_in,
        cost_output=cost_out,
        context=_limit(row.get("limit"), "context"),
        output_limit=_limit(row.get("limit"), "output"),
        status=str(row.get("status") or ""),
        enabled=bool(row.get("enabled", True)),
        variants=_variant_ids(row.get("variants")),
    )


def _parse_api(stdout: str) -> list[ModelInfo]:
    payload = json.loads(stdout)
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ModelCatalogError("unexpected /api/model payload")
    models = [m for m in (_model_from_api(row) for row in rows if isinstance(row, dict)) if m]
    if not models:
        raise ModelCatalogError("/api/model returned no usable models")
    return models


def _parse_cli(stdout: str) -> list[ModelInfo]:
    models: list[ModelInfo] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or "/" not in line or " " in line:
            continue
        provider, _, model = line.partition("/")
        if provider and model:
            models.append(ModelInfo(provider=provider, model=model, name=model))
    if not models:
        raise ModelCatalogError("opencode models returned no usable models")
    return models


def _run(command: list[str], timeout: int) -> str:
    binary = command[0]
    if not shutil.which(binary):
        raise ModelCatalogError(f"{binary} not found on PATH")
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise ModelCatalogError(f"{' '.join(command)} timed out") from error
    except OSError as error:
        raise ModelCatalogError(f"could not run {' '.join(command)}: {error}") from error
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise ModelCatalogError(f"{' '.join(command)} failed: {detail}")
    return proc.stdout


def _read_cache(ttl: float) -> list[ModelInfo] | None:
    try:
        payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    fetched = payload.get("fetched_at") if isinstance(payload, dict) else None
    if not isinstance(fetched, (int, float)) or time.time() - fetched > ttl:
        return None
    rows = payload.get("models")
    if not isinstance(rows, list):
        return None
    models = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            models.append(
                ModelInfo(
                    provider=str(row["provider"]),
                    model=str(row["model"]),
                    name=str(row.get("name") or row["model"]),
                    cost_input=_number(row.get("cost_input")),
                    cost_output=_number(row.get("cost_output")),
                    context=_limit(row, "context"),
                    output_limit=_limit(row, "output_limit"),
                    status=str(row.get("status") or ""),
                    enabled=bool(row.get("enabled", True)),
                    variants=[str(v) for v in row.get("variants") or []],
                )
            )
        except (KeyError, TypeError):
            continue
    return models or None


def _write_cache(models: list[ModelInfo]) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(
            json.dumps(
                {
                    "fetched_at": time.time(),
                    "models": [m.as_dict() for m in models],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def fetch_catalog(*, refresh: bool = False, timeout: int = CATALOG_TIMEOUT) -> list[ModelInfo] | None:
    """Return the available models, or None when no source can be reached.

    Order: fresh cache, the v2 HTTP API, then the stable text command.  The
    result is cached so repeated CLI invocations stay cheap.
    """
    ttl = _env_float("SESSION_DEBUGGER_MODELS_TTL", DEFAULT_TTL)
    if not refresh and ttl > 0:
        cached = _read_cache(ttl)
        if cached:
            return cached

    opener = os.environ.get("OPENCODE_BIN") or "opencode"
    attempts = [
        ([opener, "api", "GET", "/api/model"], _parse_api, True),
        ([opener, "models"], _parse_cli, False),
    ]
    for command, parser, cacheable in attempts:
        try:
            models = parser(_run(command, timeout))
        except (ModelCatalogError, json.JSONDecodeError):
            continue
        # The text command carries no cost/limit metadata, so don't let it
        # poison the rich cache for ten minutes.
        if cacheable:
            _write_cache(models)
        return models
    return None


# ---------------------------------------------------------------------------
# Exclusion and resolution
# ---------------------------------------------------------------------------


def excluded_providers(config: dict[str, Any] | None = None) -> set[str]:
    """Providers hidden from the catalog (legacy integrations, e.g. Ark)."""
    values: set[str] = set()
    raw_env = os.environ.get("SESSION_DEBUGGER_EXCLUDE_PROVIDERS", "")
    values.update(part.strip().lower() for part in raw_env.split(",") if part.strip())
    if config:
        providers = config.get("providers")
        if isinstance(providers, dict):
            rows = providers.get("exclude")
            if isinstance(rows, str):
                rows = [rows]
            if isinstance(rows, list):
                values.update(str(row).strip().lower() for row in rows if str(row).strip())
    return values


def filter_models(
    models: Iterable[ModelInfo],
    *,
    excluded: set[str] | None = None,
    free_only: bool = False,
    provider: str | None = None,
) -> list[ModelInfo]:
    excluded = excluded or set()
    result = []
    for model in models:
        if model.provider.lower() in excluded:
            continue
        if provider and model.provider.lower() != provider.lower():
            continue
        if free_only and model.is_free is not True:
            continue
        result.append(model)
    return result


def parse_spec(spec: Any, *, label: str = "model") -> str:
    """Accept ``"provider/model[#variant]"`` or ``{"model": ..., "variant": ...}``."""
    if isinstance(spec, str) and spec.strip():
        return spec.strip()
    if isinstance(spec, dict):
        value = spec.get("model") or spec.get("id")
        if isinstance(value, str) and value.strip():
            text = value.strip()
            variant = spec.get("variant")
            if variant and "#" not in text:
                text = f"{text}#{str(variant).strip()}"
            return text
    raise ModelResolutionError(
        f"{label} must be a model id or an object with a 'model' field, got {spec!r}"
    )


def split_variant(spec: str) -> tuple[str, str | None]:
    """Split ``provider/model#variant`` into its catalog id and variant."""
    base, separator, variant = spec.partition("#")
    return base.strip(), (variant.strip() or None) if separator else None


def _annotate(model: ModelInfo) -> str:
    if model.is_free is True:
        price = "free"
    elif model.is_free is False:
        price = f"${model.cost_input:g}/${model.cost_output:g}"
    else:
        price = "price?"
    context = f" ctx={model.context:,}" if model.context else ""
    return f"{model.id} ({price}{context})"


def suggestions(spec: str, models: Iterable[ModelInfo], limit: int = 5) -> list[ModelInfo]:
    """Rank catalog entries that look like what the user meant."""
    pool = list(models)
    lowered = spec.strip().lower()
    full = [m.id.lower() for m in pool]
    bare = [m.model.lower() for m in pool]

    ranked: list[ModelInfo] = []
    seen: set[str] = set()

    def add(matches: list[str], source: list[str]) -> None:
        for match in matches:
            index = source.index(match)
            model = pool[index]
            if model.id in seen:
                continue
            seen.add(model.id)
            ranked.append(model)

    add(difflib.get_close_matches(lowered, full, n=limit, cutoff=0.5), full)
    if "/" not in lowered:
        add(difflib.get_close_matches(lowered, bare, n=limit, cutoff=0.5), bare)
    if not ranked:
        for model in pool:
            if lowered and (lowered in model.id.lower() or lowered in model.model.lower()):
                if model.id not in seen:
                    seen.add(model.id)
                    ranked.append(model)
    return ranked[:limit]


def _resolve(spec: str, models: list[ModelInfo]) -> ModelInfo | None:
    lowered = spec.strip().lower()
    if "/" in lowered:
        for model in models:
            if model.id.lower() == lowered:
                return model
        return None

    matches = [model for model in models if model.model.lower() == lowered]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        options = ", ".join(sorted(model.id for model in matches))
        raise ModelResolutionError(
            f"model {spec!r} is ambiguous; use a provider-qualified id: {options}"
        )
    return None


def resolve_model(
    spec: Any,
    models: list[ModelInfo],
    *,
    excluded: set[str] | None = None,
    label: str = "model",
) -> ModelInfo:
    """Resolve one spec against the catalog, or raise with suggestions."""
    text = parse_spec(spec, label=label)
    base, variant = split_variant(text)
    pool = filter_models(models, excluded=excluded)
    model = _resolve(base, pool)
    if model is None:
        hints = suggestions(base, pool)
        message = f"{label} {base!r} is not an available model"
        if excluded:
            message += f" (excluded providers: {', '.join(sorted(excluded))})"
        if hints:
            message += "\n  did you mean:\n" + "\n".join(
                f"    {_annotate(hint)}" for hint in hints
            )
        else:
            message += "\n  run `session_debug.py models` to list available models"
        raise ModelResolutionError(message)
    if not model.enabled:
        raise ModelResolutionError(f"{label} {model.id!r} is present but disabled")
    if variant:
        if model.variants and variant not in model.variants:
            options = ", ".join(model.variants)
            raise ModelResolutionError(
                f"{label} {text!r}: unknown variant {variant!r}; "
                f"valid variants for {model.id}: {options}"
            )
        model = replace(model, variant=variant)
    return model


# ---------------------------------------------------------------------------
# Presentation
# ---------------------------------------------------------------------------


def format_catalog(models: Iterable[ModelInfo], *, excluded: set[str] | None = None) -> str:
    rows = filter_models(models, excluded=excluded)
    if not rows:
        return "no models available"
    rows.sort(key=lambda m: (m.provider, m.model))
    width = max(len(m.id) for m in rows)
    lines = []
    for model in rows:
        if model.is_free is True:
            price = "free"
        elif model.is_free is False:
            price = f"${model.cost_input:g}/${model.cost_output:g}"
        else:
            price = "-"
        context = f"{model.context:,}" if model.context else "-"
        status = model.status or "-"
        lines.append(
            f"{model.id:<{width}}  {price:>11}  {context:>12}  {status:<6}  {model.name}"
        )
    return "\n".join(lines)


def catalog_providers(models: Iterable[ModelInfo]) -> list[str]:
    return sorted({model.provider for model in models})
