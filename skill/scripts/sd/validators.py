"""Validator-run analysis (W4).

Validator output is often the most reliable progress signal in a long coding
session.  This module finds validator calls, parses their output (JSONL first,
legacy text as a fallback), and classifies what happened rule by rule across
runs: fixed, stuck, oscillating, regressed, never passed.

It also catches the dangerous case where a validator prints ``FAIL`` but exits
zero.  No LLM is involved.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from typing import Any

DEFAULT_VALIDATOR_PATTERN = r"validate|check|lint|verify"

FAIL_WORD_RE = re.compile(r"\b(FAIL|FAILED|ERROR)\b", re.IGNORECASE)
PASS_WORD_RE = re.compile(r"\b(PASS|PASSED|OK)\b", re.IGNORECASE)
LINE_RE = re.compile(r"^\s*(FAIL|FAILED|ERROR|PASS|PASSED|OK)\b[:\s]*(.*)$", re.IGNORECASE)
FRACTION_RE = re.compile(r"\b\d+(?:\.\d+)?/\d+(?:\.\d+)?\b")


def _call_text(call: dict[str, Any]) -> str:
    bits = [str(call.get("name") or ""), str(call.get("title") or "")]
    value = call.get("input")
    if isinstance(value, dict):
        for key in ("command", "path", "filePath", "pattern", "url"):
            if value.get(key) is not None:
                bits.append(str(value[key]))
        bits.append(json.dumps(value, ensure_ascii=False, sort_keys=True))
    elif value is not None:
        bits.append(str(value))
    # Deliberately do not scan the output here: a tool that merely prints a
    # document containing "validate" is not a validator run.
    return "\n".join(bits)


def _exit_code(call: dict[str, Any]) -> int | None:
    metadata = call.get("metadata")
    if isinstance(metadata, dict):
        for key in ("exit", "exitCode", "exit_code", "code", "status"):
            value = metadata.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
                return int(value)
    status = str(call.get("status") or "").lower()
    if status in ("error", "failed", "failure"):
        return 1
    if status in ("completed", "ok", "success"):
        return 0
    return None


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "pass", "passed", "ok", "1", "yes"):
            return True
        if lowered in ("false", "fail", "failed", "error", "0", "no"):
            return False
    return None


def _parse_jsonl(output: str) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        if "rules" in item and isinstance(item["rules"], list):
            candidates = [candidate for candidate in item["rules"] if isinstance(candidate, dict)]
        else:
            candidates = [item]
        for candidate in candidates:
            if "rule" not in candidate or "pass" not in candidate:
                continue
            passed = _as_bool(candidate.get("pass"))
            if passed is None:
                continue
            rules.append(
                {
                    "rule": str(candidate.get("rule") or "rule"),
                    "pass": passed,
                    "value": str(candidate.get("value") if candidate.get("value") is not None else ""),
                    "where": str(candidate.get("where") or candidate.get("location") or ""),
                    "message": str(candidate.get("message") or ""),
                }
            )
    return rules


def _parse_heuristic(output: str) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = LINE_RE.match(stripped)
        if not match:
            continue
        word = match.group(1).upper()
        rest = match.group(2).strip()
        passed = word in ("PASS", "PASSED", "OK")
        if ":" in rest:
            rule, value = rest.split(":", 1)
        else:
            parts = rest.split(None, 1)
            rule = parts[0] if parts else "validation"
            value = parts[1] if len(parts) > 1 else ""
        rule = " ".join(rule.split())[:120] or "validation"
        value = " ".join(value.split())[:200]
        if not value and FRACTION_RE.search(rest):
            value = FRACTION_RE.search(rest).group(0)
        rules.append(
            {
                "rule": rule,
                "pass": passed,
                "value": value,
                "where": "",
                "message": rest[:200],
            }
        )
    return rules


def _parse_output(output: str | None) -> tuple[str, list[dict[str, Any]], bool]:
    """Return ``(parse_mode, rules, semantic_fail)``."""
    if output is None:
        return "unknown", [], False
    text = str(output)
    rules = _parse_jsonl(text)
    if rules:
        semantic_fail = any(not rule["pass"] for rule in rules)
        return "jsonl", rules, semantic_fail
    rules = _parse_heuristic(text)
    if rules:
        semantic_fail = any(not rule["pass"] for rule in rules)
        return "heuristic", rules, semantic_fail
    # Average exit-code-style failure without parseable rule lines.
    semantic_fail = bool(FAIL_WORD_RE.search(text))
    return "heuristic", [], semantic_fail


def _run_status(exit_code: int | None, rules: list[dict[str, Any]], semantic_fail: bool) -> str:
    if exit_code is not None and exit_code != 0:
        return "fail"
    if semantic_fail or any(not rule["pass"] for rule in rules):
        return "fail"
    if exit_code == 0 or rules:
        return "pass"
    return "unknown"


def _flag(turn: dict[str, Any], flag: str) -> None:
    flags = turn.setdefault("flags", [])
    if flag not in flags:
        flags.append(flag)


def _classify_rule(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify one rule across the session's runs."""
    known = [entry for entry in entries if entry["pass"] is not None]
    entry = {
        "rule": entries[0]["rule"] if entries else "rule",
        "runs": entries,
        "status": "unknown",
        "fixed": False,
        "stuck": False,
        "oscillating": False,
        "regressed": False,
        "never_passed": False,
        "stuck_runs": [],
    }
    if not known:
        return entry

    # Consecutive identical failing values: the "Still 0" pattern.
    stuck_runs: list[str] = []
    sequence: list[dict[str, Any]] = []
    for current in known:
        if (
            sequence
            and current["run"] == sequence[-1]["run"] + 1
            and not current["pass"]
            and not sequence[-1]["pass"]
            and current["value"] == sequence[-1]["value"]
        ):
            sequence.append(current)
        else:
            if len(sequence) >= 3:
                stuck_runs.extend(item["run_id"] for item in sequence)
            sequence = [current]
    if len(sequence) >= 3:
        stuck_runs.extend(item["run_id"] for item in sequence)

    passes = [item["pass"] for item in known]
    transitions = sum(1 for left, right in zip(passes, passes[1:]) if left != right)
    has_fail = any(not value for value in passes)
    has_pass = any(value for value in passes)
    last = passes[-1]

    entry["fixed"] = bool(has_fail and last)
    entry["stuck"] = bool(stuck_runs and not last)
    entry["oscillating"] = transitions >= 3
    entry["regressed"] = bool(has_pass and not last)
    entry["never_passed"] = bool(has_fail and not has_pass)
    entry["stuck_runs"] = list(OrderedDict.fromkeys(stuck_runs))

    if entry["stuck"]:
        entry["status"] = "stuck"
    elif entry["oscillating"]:
        entry["status"] = "oscillating"
    elif entry["regressed"]:
        entry["status"] = "regressed"
    elif entry["fixed"]:
        entry["status"] = "fixed"
    elif entry["never_passed"]:
        entry["status"] = "never_passed"
    elif all(passes):
        entry["status"] = "passing"
    else:
        entry["status"] = "unknown"
    return entry


def analyze_validators(
    facts: dict[str, Any],
    *,
    pattern: str = DEFAULT_VALIDATOR_PATTERN,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Find validator runs and return ``(runs, summary)``."""
    try:
        validator_re = re.compile(pattern, re.IGNORECASE)
    except re.error:
        validator_re = re.compile(DEFAULT_VALIDATOR_PATTERN, re.IGNORECASE)

    runs: list[dict[str, Any]] = []
    for turn in facts.get("turns") or []:
        for call in turn.get("tool_calls") or []:
            haystack = _call_text(call)
            if not validator_re.search(haystack):
                continue
            output = call.get("output")
            truncated = bool(call.get("truncated")) or (
                not turn.get("content_complete", True) and output is None
            )
            exit_code = _exit_code(call)
            if truncated:
                parse_mode, rules, semantic_fail = "unknown", [], False
                status = "unknown"
            else:
                parse_mode, rules, semantic_fail = _parse_output(output)
                status = _run_status(exit_code, rules, semantic_fail)
            run_id = f"R{len(runs) + 1}"
            runs.append(
                {
                    "run": len(runs) + 1,
                    "run_id": run_id,
                    "turn": turn["index"],
                    "turn_id": turn["id"],
                    "command": _command_of(call),
                    "exit_code": exit_code,
                    "status": status,
                    "semantic_fail": bool(semantic_fail and exit_code == 0),
                    "truncated": truncated,
                    "parse_mode": parse_mode,
                    "rules": rules,
                }
            )

    # Per-rule sequences, preserving global run order.
    rule_entries: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
    for run in runs:
        if run["status"] == "unknown":
            continue
        for rule in run["rules"]:
            rule_entries.setdefault(rule["rule"], []).append(
                {
                    "rule": rule["rule"],
                    "run": run["run"],
                    "run_id": run["run_id"],
                    "turn": run["turn"],
                    "pass": bool(rule["pass"]),
                    "value": rule.get("value") or "",
                }
            )
    rule_summaries = [_classify_rule(entries) for entries in rule_entries.values()]

    # Turn flags.
    turns_by_index = {turn["index"]: turn for turn in facts.get("turns") or []}
    for run in runs:
        turn = turns_by_index.get(run["turn"])
        if turn is None:
            continue
        if run["status"] == "fail" or run["semantic_fail"]:
            _flag(turn, "validator_fail")
    stuck_run_ids = {
        run_id
        for summary in rule_summaries
        for run_id in summary.get("stuck_runs") or []
    }
    for run in runs:
        if run["run_id"] in stuck_run_ids:
            turn = turns_by_index.get(run["turn"])
            if turn is not None:
                _flag(turn, "validator_stuck")

    first_green = next(
        (
            run["run_id"]
            for run in runs
            if run["status"] == "pass" and not run["semantic_fail"]
        ),
        None,
    )
    summary: dict[str, Any] = {
        "runs": len(runs),
        "first_green_run": first_green,
        "semantic_fail": any(run["semantic_fail"] for run in runs),
        "semantic_fail_runs": [
            run["run_id"] for run in runs if run["semantic_fail"]
        ],
        "rules": rule_summaries,
        "parse_modes": {
            mode: sum(1 for run in runs if run["parse_mode"] == mode)
            for mode in ("jsonl", "heuristic", "unknown")
        },
        "turns_spent": _turns_between(facts, runs),
        "tokens_spent": _tokens_between(facts, runs),
        "between_runs": _between_runs(facts, runs),
    }
    return runs, summary


def _command_of(call: dict[str, Any]) -> str:
    value = call.get("input")
    if isinstance(value, dict) and value.get("command") is not None:
        return str(value["command"])
    if value is not None:
        return str(value)[:500]
    return str(call.get("title") or call.get("name") or "")


def _turns_between(facts: dict[str, Any], runs: list[dict[str, Any]]) -> int:
    if len(runs) < 1:
        return 0
    first = min(run["turn"] for run in runs)
    last = max(run["turn"] for run in runs)
    return max(0, last - first + 1)


def _tokens_between(facts: dict[str, Any], runs: list[dict[str, Any]]) -> int:
    if not runs:
        return 0
    first = min(run["turn"] for run in runs)
    last = max(run["turn"] for run in runs)
    return sum(
        int(turn.get("tokens", {}).get("total") or 0)
        for turn in facts.get("turns") or []
        if first <= turn.get("index", 0) <= last
    )


def _between_runs(facts: dict[str, Any], runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    turns = facts.get("turns") or []
    for left, right in zip(runs, runs[1:]):
        start, end = left["turn"], right["turn"]
        window = [
            turn for turn in turns if start <= turn.get("index", 0) <= end
        ]
        rows.append(
            {
                "from": left["run_id"],
                "to": right["run_id"],
                "turns": max(0, end - start),
                "tokens": sum(
                    int(turn.get("tokens", {}).get("total") or 0) for turn in window
                ),
            }
        )
    return rows


def annotate_validators(
    facts: dict[str, Any],
    *,
    pattern: str = DEFAULT_VALIDATOR_PATTERN,
) -> dict[str, Any]:
    runs, summary = analyze_validators(facts, pattern=pattern)
    facts["validator_runs"] = runs
    facts.setdefault("aggregates", {})["validator"] = summary
    return summary


def render_validator_grid(summary: dict[str, Any], *, max_chars: int = 4_000) -> str:
    """Render a compact rule × run grid, or an empty string when there are no runs."""
    if not summary or not summary.get("runs"):
        return ""
    runs = int(summary.get("runs") or 0)
    rules = summary.get("rules") or []
    lines = ["## Validator loop", ""]
    header = "| rule | " + " | ".join(f"R{index}" for index in range(1, runs + 1)) + " | status |"
    lines.append(header)
    lines.append("|" + "---|" * (runs + 2))
    for rule in rules:
        by_run = {entry["run"]: entry for entry in rule.get("runs") or []}
        cells = []
        for index in range(1, runs + 1):
            entry = by_run.get(index)
            if not entry:
                cells.append("—")
            elif entry["pass"]:
                cells.append("pass")
            else:
                value = entry.get("value") or "fail"
                cells.append("fail " + str(value)[:40])
        lines.append(
            "| "
            + str(rule.get("rule") or "rule").replace("|", "\\|")
            + " | "
            + " | ".join(cell.replace("|", "\\|") for cell in cells)
            + " | "
            + str(rule.get("status") or "unknown")
            + " |"
        )
    flags = []
    if summary.get("semantic_fail"):
        flags.append("exit-0 FAIL detected in " + ", ".join(summary.get("semantic_fail_runs") or []))
    if summary.get("first_green_run"):
        flags.append("first green run: " + str(summary["first_green_run"]))
    if flags:
        lines.append("")
        lines.append("- " + "; ".join(flags))
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 3] + "…"
    return text
