"""Final-artifact outcome check (W3).

The process can look fine while the deliverable is broken.  This module runs a
user-supplied domain checker against the final artifact, records a deterministic
fact, and flags a final turn that claims success while the checker failed.

The check command is *never* derived from session content.  It comes from the
command line, or from an explicit ``.session-debugger.json`` config file.
``shell=False`` is used deliberately.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

SUCCESS_CLAIM_RE = re.compile(
    r"\b(pass(?:ed|es|ing)?|success(?:ful(?:ly)?)?|valid(?:ated|ation)?|"
    r"complete(?:d)?|done|working)\b",
    re.IGNORECASE,
)
def _find_package_root() -> Path:
    """Locate the repo/package root in both source and installed layouts."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (
            (parent / "VERSION").is_file()
            or (parent / ".package-version").is_file()
            or (parent / "examples").is_dir()
        ):
            return parent
    return here.parents[3] if len(here.parents) > 3 else here.parent


PACKAGE_ROOT = _find_package_root()
PRESET_DIR = Path(__file__).resolve().parent / "presets"


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load ``.session-debugger.json`` from the current directory.

    A missing or malformed config is not an error: the config is optional.  It
    is JSON rather than TOML because ``tomllib`` does not exist on Python 3.10.
    """
    target = Path(path) if path else Path.cwd() / ".session-debugger.json"
    if not target.exists():
        return {}
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def load_preset(name: str) -> dict[str, Any]:
    """Load a data-driven domain preset from ``sd/presets``."""
    target = Path(name)
    if not target.suffix:
        target = PRESET_DIR / f"{name}.json"
    if not target.exists():
        raise FileNotFoundError(f"unknown check preset: {name}")
    value = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"preset {target} must be a JSON object")
    return value


def artifact_fingerprint(path: str | os.PathLike[str] | None) -> dict[str, Any] | None:
    if not path:
        return None
    target = Path(path)
    if not target.exists() or not target.is_file():
        return {"path": str(target), "exists": False, "size": None, "sha256": None}
    data = target.read_bytes()
    return {
        "path": str(target),
        "exists": True,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _artifact_from_facts(facts: dict[str, Any]) -> str | None:
    """Return the last write/edit tool path, for explicit ``--artifact auto``."""
    for turn in reversed(facts.get("turns") or []):
        for call in reversed(turn.get("tool_calls") or []):
            value = call.get("input")
            if not isinstance(value, dict):
                continue
            name = str(call.get("name") or "").lower()
            if name not in ("write", "edit", "patch", "apply_patch", "multiedit"):
                continue
            for key in ("filePath", "path", "file"):
                if isinstance(value.get(key), str) and value[key].strip():
                    return value[key].strip()
    return None


def resolve_artifact(
    artifact: str | None,
    facts: dict[str, Any] | None = None,
) -> str | None:
    if artifact == "auto":
        return _artifact_from_facts(facts or {})
    return artifact


def _substitute(argv: list[str], values: dict[str, str]) -> list[str]:
    result = []
    for arg in argv:
        for key, value in values.items():
            arg = arg.replace("{" + key + "}", value)
        result.append(arg)
    return result


def run_outcome_check(
    artifact: str | os.PathLike[str] | None = None,
    command: str | None = None,
    *,
    timeout: int = 60,
    cwd: str | os.PathLike[str] | None = None,
    preset: str | dict[str, Any] | None = None,
    maqam: str | None = None,
    variables: dict[str, str] | None = None,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Run ``command`` against ``artifact`` and return a deterministic record.

    Returns ``None`` when no artifact and no command were supplied, so callers
    can omit the ``facts.outcome`` field entirely.
    """
    resolved = resolve_artifact(str(artifact) if artifact else None, facts)
    preset_value: dict[str, Any] = {}
    if isinstance(preset, dict):
        preset_value = preset
    elif preset:
        preset_value = load_preset(str(preset))
    if command is None:
        command = preset_value.get("command")
    if not resolved and not command:
        return None

    fingerprint = artifact_fingerprint(resolved) if resolved else None
    record: dict[str, Any] = {
        "artifact": resolved,
        "artifact_fingerprint": fingerprint,
        "command": command,
        "preset": preset_value.get("name") if preset_value else (preset if isinstance(preset, str) else None),
        "status": "artifact_missing",
        "exit_code": None,
        "duration_ms": None,
        "stdout": "",
        "stderr": "",
        "timeout_s": timeout,
        "cwd": str(cwd) if cwd else None,
    }
    if resolved and (fingerprint is None or not fingerprint.get("exists")):
        record["error"] = f"artifact not found: {resolved}"
        return record
    if not command:
        record["status"] = "failed"
        record["error"] = "no check command supplied"
        return record

    values = {
        "artifact": str(resolved or ""),
        "package": str(PACKAGE_ROOT),
    }
    if maqam:
        values["maqam"] = maqam
    if variables:
        values.update({str(key): str(value) for key, value in variables.items()})
    try:
        argv = _substitute(shlex.split(command), values)
    except ValueError as error:
        record["status"] = "failed"
        record["error"] = f"invalid check command: {error}"
        return record
    record["argv"] = argv

    started = time.time()
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        from .core import clip_text

        record["status"] = "timeout"
        record["duration_ms"] = int((time.time() - started) * 1000)
        record["stdout"] = clip_text(_decode(error.stdout))
        record["stderr"] = clip_text(_decode(error.stderr))
        return record
    except (OSError, ValueError) as error:
        record["status"] = "failed"
        record["duration_ms"] = int((time.time() - started) * 1000)
        record["stderr"] = str(error)
        return record

    from .core import clip_text

    record["duration_ms"] = int((time.time() - started) * 1000)
    record["exit_code"] = proc.returncode
    record["stdout"] = clip_text(proc.stdout or "")
    record["stderr"] = clip_text(proc.stderr or "")
    record["status"] = "ok" if proc.returncode == 0 else "failed"
    return record


def _decode(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def apply_outcome(facts: dict[str, Any], outcome: dict[str, Any] | None) -> None:
    """Attach an outcome record and flag a false success claim."""
    if not outcome:
        return
    facts["outcome"] = outcome
    if outcome.get("status") not in ("failed", "timeout"):
        return
    turns = facts.get("turns") or []
    if not turns:
        return
    final = turns[-1]
    text = "\n".join(
        str(part.get("text") or "")
        for part in final.get("parts") or []
        if part.get("type") in ("text", "reasoning")
    )
    if text and SUCCESS_CLAIM_RE.search(text):
        flags = final.setdefault("flags", [])
        if "claim_vs_outcome" not in flags:
            flags.append("claim_vs_outcome")


def outcome_block(facts: dict[str, Any], *, max_chars: int = 4_000) -> str:
    """Render the authoritative OUTCOME CHECK block for the analyst prompt."""
    outcome = facts.get("outcome")
    if not outcome:
        return ""
    lines = [
        "OUTCOME CHECK (authoritative):",
        f"- status: {outcome.get('status') or '?'}",
        f"- artifact: {outcome.get('artifact') or '?'}",
        f"- command: {outcome.get('command') or '?'}",
        f"- exit code: {outcome.get('exit_code') if outcome.get('exit_code') is not None else '?'}",
        f"- duration: {outcome.get('duration_ms')} ms",
    ]
    fingerprint = outcome.get("artifact_fingerprint") or {}
    if fingerprint.get("sha256"):
        lines.append(
            f"- artifact sha256: {fingerprint['sha256']} ({fingerprint.get('size')} bytes)"
        )
    if outcome.get("stdout"):
        lines.append("- stdout:\n```\n" + str(outcome["stdout"]) + "\n```")
    if outcome.get("stderr"):
        lines.append("- stderr:\n```\n" + str(outcome["stderr"]) + "\n```")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 3] + "…"
    return text


# Short aliases for callers that prefer the plan's wording.
run_check = run_outcome_check
