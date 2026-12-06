"""Deterministic side of the session debugger.

This module never calls an LLM. It turns an exported session into a stable
facts object and renders the merged trace that the high-end model reads.

Supported input shapes
----------------------
* The flat export used by the sample files: a list of messages with string
  fields such as ``time``, ``tokens``, ``content`` and ``model``.
* A native opencode-style list of ``{info, parts}`` message objects.

The flat sample exports are themselves truncated (the attachment pipeline
replaced most of each body with ``[truncated: N more chars, M total]``). The
extractor records that fact instead of pretending the visible prefix is the
whole message.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

from .evidence import filter_anchors, turn_text_index
from .hotspots import annotate_hotspots, ensure_hotspots, render_hotspots
from .validators import (
    DEFAULT_VALIDATOR_PATTERN,
    annotate_validators,
    render_validator_grid,
)

TRUNC_RE = re.compile(r"\[truncated: ([\d,]+) more chars, ([\d,]+) total\]")
CREATED_RE = re.compile(r'"created"\s*:\s*(\d+)')
FIRST_TOKEN_RE = re.compile(r'"firstToken"\s*:\s*(\d+)')
COMPLETED_RE = re.compile(r'"completed"\s*:\s*(\d+)')
PART_TYPE_RE = re.compile(r'^\s*\[\s*\{\s*"type"\s*:\s*"([^"]+)"')
PART_TEXT_RE = re.compile(r'"text"\s*:\s*"(.*)', re.DOTALL)
PART_ID_RE = re.compile(r'"(?:id|callID)"\s*:\s*"([^"]+)"')
PART_NAME_RE = re.compile(r'"(?:tool|name)"\s*:\s*"([^"]+)"')

ERROR_HINTS = re.compile(
    r"(traceback|exception|error\b|failed\b|failure|not found|no such file|"
    r"permission denied|exit code|exit status|stderr|fatal|panic|undefined|"
    r"is not a function|cannot read)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Small parsing helpers
# ---------------------------------------------------------------------------

def maybe_json(value: Any) -> tuple[Any, bool]:
    """Return ``(parsed, complete)`` for a value that may be JSON text."""
    if isinstance(value, (dict, list)):
        return value, True
    if isinstance(value, str):
        try:
            return json.loads(value), True
        except Exception:
            return None, False
    return None, False


def truncation_info(text: Any) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    match = TRUNC_RE.search(text)
    if not match:
        return None
    more = int(match.group(1).replace(",", ""))
    total = int(match.group(2).replace(",", ""))
    prefix = text[: match.start()]
    return {
        "more_chars": more,
        "total_chars": total,
        "visible_chars": len(prefix),
        "prefix": prefix,
        "ratio": (len(prefix) / total) if total else None,
    }


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+", value.replace(",", ""))
        if match:
            return int(match.group(0))
    return None


def _first_int(pattern: re.Pattern[str], text: Any) -> int | None:
    if not isinstance(text, str):
        return None
    match = pattern.search(text)
    return int(match.group(1)) if match else None


def _as_int(value: Any) -> int:
    return _int_or_none(value) or 0


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def clip_text(text: str, max_chars: int = 6000, error_lines: int = 1200) -> str:
    """Keep head, tail and error-looking lines from a large tool result.

    The summarizer should not receive a 60 KB blob. This keeps the useful
    parts while leaving a visible marker for everything removed.
    """
    if text is None:
        return ""
    text = str(text)
    if len(text) <= max_chars:
        return text

    head_len = max_chars // 2
    tail_len = max_chars // 4
    head = text[:head_len]
    tail = text[-tail_len:]
    middle = text[head_len:-tail_len]
    kept_errors: list[str] = []
    for line in middle.splitlines():
        if ERROR_HINTS.search(line):
            kept_errors.append(line)
            if sum(len(x) + 1 for x in kept_errors) >= error_lines:
                break
    parts = [head]
    if kept_errors:
        parts.append("\n... [error-looking lines from clipped middle] ...\n")
        parts.append("\n".join(kept_errors))
    parts.append(f"\n... [clipped {len(middle)} chars] ...\n")
    parts.append(tail)
    return "".join(parts)


# ---------------------------------------------------------------------------
# Input normalisation
# ---------------------------------------------------------------------------

def _load_raw(path: str | os.PathLike[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, dict):
        for key in ("messages", "items", "data"):
            if isinstance(data.get(key), list):
                return data[key], {k: v for k, v in data.items() if k != key}
        if all(isinstance(v, dict) for v in data.values()):
            return list(data.values()), {}
        raise ValueError(f"{path}: object does not contain a message list")
    if isinstance(data, list):
        return data, {}
    raise ValueError(f"{path}: expected a JSON list or object")


def _normalise_tokens(raw: Any) -> dict[str, int]:
    tokens, _ = maybe_json(raw)
    if not isinstance(tokens, dict):
        tokens = {}
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    input_tokens = _as_int(tokens.get("input", tokens.get("prompt_tokens")))
    output = _as_int(tokens.get("output", tokens.get("completion_tokens")))
    reasoning = _as_int(tokens.get("reasoning", tokens.get("reasoning_tokens")))
    cache_read = _as_int(cache.get("read", tokens.get("cache_read")))
    cache_write = _as_int(cache.get("write", tokens.get("cache_write")))
    return {
        "input": input_tokens,
        "output": output,
        "reasoning": reasoning,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "prompt_total": input_tokens + cache_read,
        "total": input_tokens + cache_read + output + reasoning,
    }


def _normalise_time(raw: Any) -> dict[str, int | None]:
    value, complete = maybe_json(raw)
    if isinstance(value, dict):
        return {
            "created": _int_or_none(value.get("created")),
            "first_token": _int_or_none(value.get("firstToken") or value.get("first_token")),
            "completed": _int_or_none(value.get("completed")),
        }
    return {
        "created": _first_int(CREATED_RE, raw),
        "first_token": _first_int(FIRST_TOKEN_RE, raw),
        "completed": _first_int(COMPLETED_RE, raw),
    }


def _normalise_model(raw: Any) -> dict[str, Any] | None:
    value, complete = maybe_json(raw)
    if isinstance(value, dict):
        return {
            "id": value.get("id") or value.get("modelID") or value.get("model"),
            "provider": value.get("providerID") or value.get("provider"),
            "variant": value.get("variant"),
        }
    return None


def _part_from_prefix(prefix: str) -> list[dict[str, Any]]:
    """Best-effort part extraction from a truncated ``content`` string."""
    type_match = PART_TYPE_RE.match(prefix)
    if not type_match:
        return []
    part_type = type_match.group(1)
    part: dict[str, Any] = {"type": part_type, "truncated": True}
    id_match = PART_ID_RE.search(prefix)
    if id_match:
        part["call_id"] = id_match.group(1)
    name_match = PART_NAME_RE.search(prefix)
    if name_match:
        part["name"] = name_match.group(1)
    text_match = PART_TEXT_RE.search(prefix)
    if text_match:
        text = text_match.group(1)
        # The truncator appends a literal ellipsis after the visible prefix.
        text = re.sub(r"\.\.\.\s*$", "", text).rstrip()
        part["text"] = text
    return [part]


def _normalise_parts(raw: Any) -> tuple[list[dict[str, Any]], bool, dict[str, Any] | None]:
    value, complete = maybe_json(raw)
    if complete and isinstance(value, list):
        parts: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            part_type = item.get("type")
            part: dict[str, Any] = {"type": part_type}
            if part_type in ("reasoning", "text"):
                part["text"] = item.get("text") or ""
            elif part_type == "tool":
                state = item.get("state") if isinstance(item.get("state"), dict) else {}
                part.update(
                    {
                        "call_id": item.get("callID") or item.get("id"),
                        "name": item.get("tool") or item.get("name"),
                        "status": state.get("status"),
                        "input": state.get("input"),
                        "output": state.get("output"),
                        "title": state.get("title"),
                        "metadata": state.get("metadata"),
                        "time": state.get("time"),
                        "truncated": bool(item.get("truncated") or state.get("truncated")),
                    }
                )
            elif part_type in ("step-start", "step-finish", "snapshot", "patch"):
                part.update({k: v for k, v in item.items() if k != "type"})
            else:
                part.update({k: v for k, v in item.items() if k != "type"})
            parts.append(part)
        return parts, True, None

    if isinstance(raw, list):
        # Partially parsed list (rare); treat items as parts.
        return [p for p in raw if isinstance(p, dict)], False, None

    if isinstance(raw, str):
        info = truncation_info(raw)
        prefix = info["prefix"] if info else raw
        return _part_from_prefix(prefix), False, info

    if isinstance(raw, dict):
        return [raw], True, None
    return [], False, None


def _message_role(message: dict[str, Any]) -> str:
    if isinstance(message.get("info"), dict):
        return str(message["info"].get("role") or "unknown")
    role = message.get("role") or message.get("type") or "unknown"
    return str(role)


def _normalise_message(message: dict[str, Any]) -> dict[str, Any]:
    """Flatten one message from either supported shape."""
    info = message.get("info") if isinstance(message.get("info"), dict) else message
    role = _message_role(message)

    if "parts" in message:
        raw_parts = message.get("parts")
        time_raw = info.get("time")
        tokens_raw = info.get("tokens")
        model_raw = info.get("model")
        finish = info.get("finish")
    else:
        raw_parts = message.get("content")
        time_raw = message.get("time")
        tokens_raw = message.get("tokens")
        model_raw = message.get("model")
        finish = message.get("finish") or message.get("rawFinish")

    parts, complete, trunc = _normalise_parts(raw_parts)
    if role == "user" and not parts:
        text = message.get("text")
        if isinstance(text, str) and text:
            parts = [{"type": "text", "text": text}]
            complete = True

    time_info = _normalise_time(time_raw)
    tokens = _normalise_tokens(tokens_raw)
    model = _normalise_model(model_raw)

    # Agent/provider sometimes live on the flat message itself.
    agent = info.get("agent") if isinstance(info, dict) else None
    if agent in (0, "0"):
        agent = None
    if model is None and info.get("modelID"):
        model = {
            "id": info.get("modelID"),
            "provider": info.get("providerID"),
            "variant": info.get("variant"),
        }

    visible_chars = sum(
        len(str(p.get("text") or p.get("output") or "")) for p in parts
    )
    original_chars = visible_chars
    if trunc:
        # Measure the visible prefix of the *serialized* content, not just the
        # extracted text, so the ratio matches what the export actually kept.
        visible_chars = trunc["visible_chars"]
        original_chars = trunc["total_chars"]

    return {
        "id": str(info.get("id") or message.get("id") or ""),
        "role": role,
        "agent": agent,
        "model": model,
        "finish": finish,
        "time": time_info,
        "tokens": tokens,
        "parts": parts,
        "content_complete": complete,
        "truncation": trunc,
        "visible_chars": visible_chars,
        "original_chars": original_chars,
        "raw": message,
    }


def _part_text(part: dict[str, Any]) -> str:
    if part.get("type") in ("reasoning", "text"):
        return str(part.get("text") or "")
    if part.get("type") == "tool":
        state_bits = []
        if part.get("name"):
            state_bits.append(f"tool={part['name']}")
        if part.get("status"):
            state_bits.append(f"status={part['status']}")
        if part.get("input") is not None:
            state_bits.append("input=" + json.dumps(part["input"], ensure_ascii=False)[:1200])
        if part.get("output") is not None:
            state_bits.append("output=" + str(part["output"])[:3000])
        return "\n".join(state_bits)
    return ""


def _tool_exit_error(part: dict[str, Any]) -> bool:
    status = str(part.get("status", "")).lower()
    if status in ("error", "failed", "failure"):
        return True
    metadata = part.get("metadata")
    if isinstance(metadata, dict):
        for key in ("exit", "exitCode", "exit_code", "code"):
            value = metadata.get(key)
            if isinstance(value, int) and value != 0:
                return True
    return False


def _turn_status(turn: dict[str, Any]) -> str:
    tool_parts = [p for p in turn["parts"] if p.get("type") == "tool"]
    if any(_tool_exit_error(p) for p in tool_parts):
        return "error"
    if turn.get("finish"):
        return "ok"
    return "unknown"


def _turn_flags(turn: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    if not turn["content_complete"]:
        flags.append("content_truncated")
    if not turn["parts"]:
        flags.append("no_visible_content")
    if turn["finish"] in ("tool-calls", "tool_calls"):
        flags.append("tool_step")
    if turn["finish"] == "stop":
        flags.append("final_step")
    if turn["tokens"]["output"] == 0:
        flags.append("zero_output")
    if turn["tokens"]["reasoning"] > 0:
        flags.append("reasoning_present")
    tool_parts = [p for p in turn["parts"] if p.get("type") == "tool"]
    if tool_parts and all(p.get("truncated") for p in tool_parts):
        flags.append("tool_payload_truncated")
        # Every tool result this turn was clipped in the source export, so the
        # absence of an error is not evidence that the call succeeded.
        flags.append("status_unverified")
    if any(_tool_exit_error(p) for p in tool_parts):
        flags.append("tool_error")
    return flags


SIGNATURE_KEYS = ("filePath", "path", "command", "pattern", "url", "id")


def _call_signature(call: dict[str, Any]) -> str | None:
    """A stable fingerprint for "the agent did the same thing again".

    Only the arguments that identify the target are used, so re-running the
    same read or command for the same file collapses to one signature even if
    cosmetic fields differ.

    Returns ``None`` for an unknown tool name or a truncated payload.  Those
    calls cannot be attributed, and collapsing them into ``?()`` was the source
    of a false "repeated call" signal on truncated exports.
    """
    name = str(call.get("name") or "").strip()
    if not name or name == "?" or call.get("truncated"):
        return None
    value = call.get("input")
    parts: list[str] = []
    if isinstance(value, dict):
        for key in SIGNATURE_KEYS:
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                parts.append(f"{key}={item.strip()}")
        if not parts:
            try:
                parts.append(json.dumps(value, sort_keys=True, ensure_ascii=False)[:400])
            except (TypeError, ValueError):
                parts.append(str(value)[:400])
    elif value is not None:
        parts.append(str(value)[:400])
    return f"{name}({'; '.join(parts)})"


def _tool_calls(turn: dict[str, Any]) -> list[dict[str, Any]]:
    calls = []
    for part in turn["parts"]:
        if part.get("type") != "tool":
            continue
        calls.append(
            {
                "call_id": part.get("call_id"),
                "name": part.get("name"),
                "status": part.get("status"),
                "title": part.get("title"),
                "truncated": bool(part.get("truncated")),
                "input": part.get("input"),
                "output": part.get("output"),
                "metadata": part.get("metadata"),
            }
        )
    return calls


# ---------------------------------------------------------------------------
# Session extraction
# ---------------------------------------------------------------------------

def extract_session(
    path: str | os.PathLike[str],
    *,
    validator_pattern: str = DEFAULT_VALIDATOR_PATTERN,
    markers: Iterable[str] | None = None,
) -> dict[str, Any]:
    raw_messages, container = _load_raw(path)
    messages = [_normalise_message(m) for m in raw_messages if isinstance(m, dict)]
    messages.sort(key=lambda m: (m["time"]["created"] is None, m["time"]["created"] or 0))

    assistant = [m for m in messages if m["role"] == "assistant"]
    user_messages = [m for m in messages if m["role"] == "user"]
    idle_messages = [m for m in messages if m["role"] in ("idle", "system")]
    started = next((m["time"]["created"] for m in messages if m["time"]["created"]), None)
    ended = next(
        (m["time"]["created"] for m in reversed(messages) if m["time"]["created"]), None
    )
    if idle_messages:
        idle_created = next(
            (m["time"]["created"] for m in reversed(idle_messages) if m["time"]["created"]),
            None,
        )
        if idle_created:
            ended = idle_created

    user_request = "\n\n".join(
        text
        for m in user_messages
        for text in [next((p.get("text") for p in m["parts"] if p.get("type") == "text"), "")]
        if text
    ).strip()

    model = next((m["model"] for m in assistant if m["model"]), None)
    agent = next((m["agent"] for m in assistant if m["agent"]), None)
    outcome = next((m["raw"].get("outcome") for m in reversed(messages) if m["raw"].get("outcome")), None)

    turns: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    current_request = 0
    for message in messages:
        if message["role"] == "user":
            current_request += 1
            continue
        if message["role"] == "assistant":
            index = len(turns) + 1
            created = message["time"]["created"]
            turn = {
                "index": index,
                "id": message["id"],
                "role": "assistant",
                "request_index": max(current_request, 1),
                "created": created,
                "first_token": message["time"]["first_token"],
                "completed": message["time"]["completed"],
                "finish": message["finish"],
                "agent": message["agent"],
                "model": message["model"],
                "tokens": message["tokens"],
                "context_tokens": message["tokens"]["prompt_total"],
                "parts": message["parts"],
                "content_complete": message["content_complete"],
                "truncation": message["truncation"],
                "visible_chars": message["visible_chars"],
                "original_chars": message["original_chars"],
                "tool_calls": [],
                "tool_results": [],
                "flags": [],
                "snippet": "",
                "raw_ref": f"{Path(path).name}#{message['id']}",
            }
            turn["flags"] = _turn_flags(turn)
            turn["status"] = _turn_status(turn)
            turn["tool_calls"] = _tool_calls(turn)
            turn["tool_results"] = [
                {
                    "call_id": c["call_id"],
                    "status": c["status"],
                    "output": c["output"],
                    "truncated": c["truncated"],
                }
                for c in turn["tool_calls"]
                if c["output"] is not None or c["status"] is not None
            ]
            turn["snippet"] = _turn_snippet(turn)
            turns.append(turn)
            by_id[turn["id"]] = turn
        elif message["role"] in ("tool", "tool_result"):
            # Attach a separate tool-result message to the previous turn.
            if turns:
                target = turns[-1]
                for part in message["parts"]:
                    if part.get("type") in ("tool", "tool_result", "text"):
                        target["parts"].append(part)
                        output = part.get("output") or part.get("text")
                        if output is not None:
                            target["tool_results"].append(
                                {
                                    "call_id": part.get("call_id"),
                                    "status": part.get("status"),
                                    "output": output,
                                    "truncated": bool(part.get("truncated")) or not message["content_complete"],
                                }
                            )
                target["flags"] = _turn_flags(target)
                target["status"] = _turn_status(target)
                target["tool_calls"] = _tool_calls(target)

    # Durations: a turn lasts until the next message was created. The last turn
    # lasts until the idle marker (or until the end of the session).
    ordered_created = [m["time"]["created"] for m in messages if m["time"]["created"]]
    for pos, turn in enumerate(turns):
        start = turn["created"]
        if start is None:
            turn["duration_ms"] = None
            turn["gap_before_ms"] = None
            continue
        next_created = next(
            (t for t in ordered_created if t is not None and t > start),
            ended,
        )
        turn["duration_ms"] = (next_created - start) if next_created else None
        previous = next((t for t in reversed(ordered_created) if t is not None and t < start), None)
        turn["gap_before_ms"] = (start - previous) if previous else None

    # A turn's own completion time is more accurate than "time until next
    # message" when the export provides it.
    for turn in turns:
        if turn["created"] and turn["completed"] and turn["completed"] >= turn["created"]:
            turn["duration_ms"] = turn["completed"] - turn["created"]

    totals = {
        "input": sum(t["tokens"]["input"] for t in turns),
        "output": sum(t["tokens"]["output"] for t in turns),
        "reasoning": sum(t["tokens"]["reasoning"] for t in turns),
        "cache_read": sum(t["tokens"]["cache_read"] for t in turns),
        "cache_write": sum(t["tokens"]["cache_write"] for t in turns),
        "prompt_total": sum(t["tokens"]["prompt_total"] for t in turns),
        "total": sum(t["tokens"]["total"] for t in turns),
        "cost": sum(
            float(t.get("cost") or 0)
            for t in raw_messages
            if isinstance(t, dict) and isinstance(t.get("cost"), (int, float))
        ),
    }

    truncated_turns = sum(1 for t in turns if not t["content_complete"])
    visible_chars = sum(t["visible_chars"] for t in turns)
    original_chars = sum(t["original_chars"] for t in turns)
    degraded = truncated_turns > 0
    meta = {
        "file": str(path),
        "session_id": str(container.get("id") or Path(path).stem),
        "format": "native" if any("parts" in m for m in raw_messages if isinstance(m, dict)) else "flat-export",
        "started_at": started,
        "ended_at": ended,
        "wall_ms": (ended - started) if started and ended else None,
        "message_count": len(messages),
        "assistant_turns": len(turns),
        "user_messages": len(user_messages),
        "user_request": user_request,
        "model": model,
        "agent": agent,
        "outcome": outcome,
        "degraded": degraded,
        "truncated_turns": truncated_turns,
        "visible_chars": visible_chars,
        "original_chars": original_chars,
        "visible_ratio": (visible_chars / original_chars) if original_chars else None,
        "source_truncated": degraded,
        "notes": [],
    }
    if degraded:
        meta["notes"].append(
            f"{truncated_turns}/{len(turns)} assistant turns are truncated in the source "
            f"({visible_chars:,}/{original_chars:,} visible chars, "
            f"{(visible_chars / original_chars if original_chars else 0):.2%}). "
            "Summaries built from this file are low-confidence."
        )

    facts = {
        "meta": meta,
        "totals": totals,
        "turns": turns,
    }
    facts["aggregates"] = aggregate(facts)
    for repeated in facts["aggregates"]["repeated_tool_calls"]:
        for occurrence in repeated["occurrences"][1:]:
            turn = by_id.get(occurrence["id"])
            if turn is not None and "repeated_call" not in turn["flags"]:
                turn["flags"].append("repeated_call")

    # Validator runs come before hotspots because ``validator_stuck`` is one of
    # the hotspot triggers.
    annotate_validators(facts, pattern=validator_pattern)
    annotate_hotspots(facts, markers=markers)
    return facts


def _turn_snippet(turn: dict[str, Any]) -> str:
    for part in turn["parts"]:
        if part.get("type") in ("reasoning", "text") and part.get("text"):
            return " ".join(str(part["text"]).split())[:220]
        if part.get("type") == "tool" and part.get("name"):
            return f"tool call: {part['name']}"
    if turn["parts"]:
        return f"part: {turn['parts'][0].get('type')}"
    return ""


# ---------------------------------------------------------------------------
# Aggregates
# ---------------------------------------------------------------------------

def _percentile(values: Iterable[float], pct: float) -> float | None:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    position = (len(values) - 1) * pct
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(values[int(position)])
    weight = position - lower
    return float(values[lower] * (1 - weight) + values[upper] * weight)


def aggregate(facts: dict[str, Any]) -> dict[str, Any]:
    turns = facts["turns"]
    durations = [t["duration_ms"] for t in turns if t["duration_ms"] is not None]
    contexts = [t["context_tokens"] for t in turns]
    outputs = [t["tokens"]["output"] for t in turns]
    reasoning = [t["tokens"]["reasoning"] for t in turns]

    def top(key, n=5):
        rows = sorted(turns, key=lambda t: key(t) or 0, reverse=True)[:n]
        return [
            {
                "index": t["index"],
                "id": t["id"],
                "value": key(t),
                "finish": t["finish"],
                "snippet": t["snippet"][:100],
            }
            for t in rows
        ]

    finish_counts: dict[str, int] = {}
    for turn in turns:
        key = str(turn["finish"] or "unknown")
        finish_counts[key] = finish_counts.get(key, 0) + 1

    gaps = []
    for turn in turns:
        gap = turn.get("gap_before_ms")
        if gap and gap > 0:
            threshold = _percentile(
                [t.get("gap_before_ms") for t in turns if t.get("gap_before_ms")],
                0.9,
            )
            if threshold and gap >= threshold:
                gaps.append({"turn": turn["index"], "id": turn["id"], "gap_ms": gap})

    total_duration = sum(d for d in durations if d)
    calls = [
        call
        for turn in turns
        for call in (turn.get("tool_calls") or [])
    ]
    tool_calls = len(calls)
    tool_errors = sum(1 for call in calls if _tool_exit_error(call))
    tool_payloads_truncated = sum(1 for call in calls if call.get("truncated"))
    tool_errors_status = (
        "unknown_truncated"
        if tool_payloads_truncated and not tool_errors
        else "known"
    )
    truncated = [t["index"] for t in turns if not t["content_complete"]]

    signatures: dict[str, list[dict[str, Any]]] = defaultdict(list)
    repeated_unattributed = 0
    for turn in turns:
        for call in turn.get("tool_calls") or []:
            signature = _call_signature(call)
            if signature is None:
                repeated_unattributed += 1
                continue
            signatures[signature].append({"turn": turn["index"], "id": turn["id"]})
    repeated = [
        {"signature": signature, "count": len(rows), "occurrences": rows}
        for signature, rows in signatures.items()
        if len(rows) > 1
    ]
    repeated.sort(key=lambda row: (-row["count"], row["occurrences"][0]["turn"]))

    return {
        "wall_ms": facts["meta"].get("wall_ms"),
        "turn_duration_sum_ms": total_duration,
        "duration_mean_ms": (sum(durations) / len(durations)) if durations else None,
        "duration_p50_ms": _percentile(durations, 0.5),
        "duration_p90_ms": _percentile(durations, 0.9),
        "context_start": contexts[0] if contexts else None,
        "context_peak": max(contexts) if contexts else None,
        "context_end": contexts[-1] if contexts else None,
        "context_growth": (contexts[-1] - contexts[0]) if len(contexts) >= 2 else None,
        "output_sum": sum(outputs),
        "reasoning_sum": sum(reasoning),
        "reasoning_share": (sum(reasoning) / sum(outputs + reasoning)) if sum(outputs + reasoning) else None,
        "finish_counts": finish_counts,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_payloads_truncated": tool_payloads_truncated,
        "tool_errors_status": tool_errors_status,
        "repeated_unattributed": repeated_unattributed,
        "truncated_turns": truncated,
        "top_by_context": top(lambda t: t["context_tokens"]),
        "top_by_reasoning": top(lambda t: t["tokens"]["reasoning"]),
        "top_by_output": top(lambda t: t["tokens"]["output"]),
        "top_by_duration": top(lambda t: t["duration_ms"]),
        "large_gaps": gaps[:10],
        "repeated_tool_calls": repeated[:10],
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _fmt_ms(ms: int | None) -> str:
    if ms is None:
        return "?"
    if ms < 1000:
        return f"{ms}ms"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{int(minutes)}m{seconds:04.1f}s"
    hours, minutes = divmod(minutes, 60)
    return f"{int(hours)}h{int(minutes):02d}m"


def _fmt_int(value: int | None) -> str:
    if value is None:
        return "?"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def _one_line(text: Any, limit: int = 180) -> str:
    if text is None:
        return ""
    text = " ".join(str(text).split())
    return text[: limit - 1] + "…" if len(text) > limit else text


def _cell(text: Any, limit: int = 90) -> str:
    """Make a value safe for a Markdown table cell."""
    return _one_line(text, limit).replace("|", "\\|")


def _summary_line(summary: dict[str, Any] | None) -> str:
    if not summary:
        return "summary=—"
    return (
        f"summary: intent={_one_line(summary.get('intent'), 140)} | "
        f"action={_one_line(summary.get('action'), 140)} | "
        f"expected={_one_line(summary.get('expected'), 140)} | "
        f"observed={_one_line(summary.get('observed'), 140)} | "
        f"mismatch={summary.get('mismatch', 'unknown')} | "
        f"verification={summary.get('verification', 'unknown')}"
    )


def render_trace(
    facts: dict[str, Any],
    summaries: dict[str, dict[str, Any]] | None = None,
    *,
    notable_only: bool = False,
    markers: Iterable[str] | None = None,
    include_hotspots: bool = True,
    include_validators: bool = True,
) -> str:
    summaries = summaries or {}
    if "validator_runs" not in facts:
        annotate_validators(facts)
    ensure_hotspots(facts, markers=markers)
    meta = facts["meta"]
    agg = facts["aggregates"]
    totals = facts["totals"]

    lines = []
    lines.append(f"# Session trace: {meta['session_id']}")
    lines.append("")
    lines.append(f"- Source: `{meta['file']}`")
    lines.append(f"- User request: {_one_line(meta.get('user_request'), 400)}")
    model = meta.get("model") or {}
    lines.append(
        f"- Model: {model.get('provider') or '?'}/{model.get('id') or '?'}"
        f"{('/' + model['variant']) if model.get('variant') else ''}"
    )
    outcome = facts.get("outcome")
    if outcome:
        exit_code = outcome.get("exit_code")
        lines.append(
            f"- Outcome check: **{outcome.get('status') or '?'}**"
            + (f" (exit {exit_code})" if exit_code is not None else "")
            + (f" in {_fmt_ms(outcome.get('duration_ms'))}" if outcome.get("duration_ms") is not None else "")
            + (f" — `{outcome.get('artifact')}`" if outcome.get("artifact") else "")
        )
    lines.append(
        f"- Wall time: {_fmt_ms(meta.get('wall_ms'))} | "
        f"turns: {meta['assistant_turns']} | "
        f"messages: {meta['message_count']} | outcome: {meta.get('outcome') or '?'}"
    )
    lines.append(
        f"- Tokens: total {_fmt_int(totals['total'])} | "
        f"input {_fmt_int(totals['input'])} | cache_read {_fmt_int(totals['cache_read'])} | "
        f"output {_fmt_int(totals['output'])} | reasoning {_fmt_int(totals['reasoning'])}"
    )
    if meta.get("degraded"):
        lines.append("")
        lines.append("> **DEGRADED SOURCE.** " + " ".join(meta.get("notes", [])))
    if agg.get("tool_errors"):
        lines.append(f"- Tool errors (from tool status): {agg['tool_errors']}")
    elif agg.get("tool_errors_status") == "unknown_truncated":
        lines.append(
            f"- Tool errors: unknown ({agg.get('tool_payloads_truncated', 0)} "
            f"of {agg.get('tool_calls', 0)} tool payloads truncated)"
        )
    if agg.get("repeated_unattributed"):
        lines.append(
            f"- Unattributed calls: {agg['repeated_unattributed']} "
            "(unknown tool name or truncated payload; excluded from repeat analysis)"
        )
    if agg.get("large_gaps"):
        gaps = ", ".join(f"T{g['turn']}={_fmt_ms(g['gap_ms'])}" for g in agg["large_gaps"])
        lines.append(f"- Large inter-turn gaps: {gaps}")

    lines.append("")
    lines.append("## Aggregates")
    lines.append("")
    lines.append(f"- Turn duration: mean {_fmt_ms(agg.get('duration_mean_ms'))}, "
                 f"p50 {_fmt_ms(agg.get('duration_p50_ms'))}, p90 {_fmt_ms(agg.get('duration_p90_ms'))}")
    lines.append(f"- Context: start {_fmt_int(agg.get('context_start'))}, "
                 f"peak {_fmt_int(agg.get('context_peak'))}, end {_fmt_int(agg.get('context_end'))}, "
                 f"growth {_fmt_int(agg.get('context_growth'))}")
    lines.append(f"- Output/reasoning: {_fmt_int(agg.get('output_sum'))} / {_fmt_int(agg.get('reasoning_sum'))}")
    lines.append(f"- Finish counts: {json.dumps(agg.get('finish_counts'), sort_keys=True)}")
    if agg.get("top_by_context"):
        top = ", ".join(f"T{t['index']}={_fmt_int(t['value'])}" for t in agg["top_by_context"][:3])
        lines.append(f"- Largest contexts: {top}")
    if agg.get("top_by_duration"):
        top = ", ".join(f"T{t['index']}={_fmt_ms(t['value'])}" for t in agg["top_by_duration"][:3])
        lines.append(f"- Slowest turns: {top}")
    if agg.get("repeated_tool_calls"):
        lines.append(f"- Repeated tool calls: {len(agg['repeated_tool_calls'])} signature(s)")
        for row in agg["repeated_tool_calls"][:5]:
            where = ", ".join(f"T{o['turn']}" for o in row["occurrences"])
            lines.append(f"  - x{row['count']} {_cell(row['signature'], 120)} ({where})")

    if include_hotspots:
        hotspot_text = render_hotspots(facts, markers=markers)
        if hotspot_text:
            lines.append("")
            lines.append(hotspot_text)

    if include_validators:
        validator_text = render_validator_grid(
            (facts.get("aggregates") or {}).get("validator") or {}
        )
        if validator_text:
            lines.append("")
            lines.append(validator_text)

    lines.append("")
    lines.append("## Turns")
    lines.append("")
    header = (
        "| # | id | dur | ctx | out | rsn | status | finish | flags | intent | expected | observed | mismatch | verify |"
    )
    lines.append(header)
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for turn in facts["turns"]:
        summary = summaries.get(turn["id"]) or {}
        lines.append(
            "| {idx} | `{id}` | {dur} | {ctx} | {out} | {rsn} | {status} | {finish} | {flags} | {intent} | {expected} | {observed} | {mismatch} | {verify} |".format(
                idx=turn["index"],
                id=turn["id"],
                dur=_fmt_ms(turn.get("duration_ms")),
                ctx=_fmt_int(turn.get("context_tokens")),
                out=_fmt_int(turn["tokens"]["output"]),
                rsn=_fmt_int(turn["tokens"]["reasoning"]),
                status=turn.get("status") or "?",
                finish=turn.get("finish") or "?",
                flags=_cell(", ".join(turn.get("flags") or []) or "—"),
                intent=_cell(summary.get("intent"), 90) or "—",
                expected=_cell(summary.get("expected"), 90) or "—",
                observed=_cell(summary.get("observed"), 90) or "—",
                mismatch=_cell(summary.get("mismatch", "—"), 20),
                verify=_cell(summary.get("verification", "—"), 20),
            )
        )

    # Detail blocks: factual excerpt plus anchors. Keep all turns; the excerpt
    # is the visible prefix only, never a fabricated reconstruction.
    lines.append("")
    lines.append("## Turn details")
    if notable_only:
        lines.append("")
        lines.append("(Details for notable turns only. Use `drill <turn-id>` for any other turn.)")
    detail_turns = facts["turns"]
    if notable_only:
        detail_turns = [
            t
            for t in facts["turns"]
            if t is facts["turns"][-1]
            or any(
                f in (t.get("flags") or [])
                for f in (
                    "tool_error",
                    "content_truncated",
                    "final_step",
                    "zero_output",
                    "status_unverified",
                    "claim_vs_outcome",
                    "validator_fail",
                    "validator_stuck",
                    "hotspot",
                )
            )
            or (summaries.get(t["id"]) or {}).get("mismatch") in ("clear", "possible")
            or (summaries.get(t["id"]) or {}).get("verification") == "assumed"
        ]
    for turn in detail_turns:
        summary = summaries.get(turn["id"]) or {}
        lines.append("")
        lines.append(
            f"### T{turn['index']:02d} `{turn['id']}` — {turn.get('status') or '?'}, "
            f"{turn.get('finish') or '?'}, {_fmt_ms(turn.get('duration_ms'))}, "
            f"ctx {_fmt_int(turn.get('context_tokens'))}"
        )
        flags = ", ".join(turn.get("flags") or [])
        lines.append(f"- flags: {flags or 'none'}")
        if turn.get("truncation"):
            tr = turn["truncation"]
            lines.append(
                f"- source truncation: {tr['visible_chars']:,}/{tr['total_chars']:,} chars visible"
            )
        for part in turn["parts"]:
            ptype = part.get("type")
            if ptype in ("reasoning", "text"):
                text = str(part.get("text") or "")
                if text:
                    label = "reasoning" if ptype == "reasoning" else "text"
                    lines.append(f"- {label}: {_one_line(text, 500)}")
            elif ptype == "tool":
                label = part.get("name") or "tool"
                status = part.get("status")
                lines.append(
                    f"- tool `{label}`" + (f" status={status}" if status else "")
                    + (" [payload truncated]" if part.get("truncated") else "")
                )
                if part.get("output") is not None:
                    lines.append(f"  - output: {_one_line(part['output'], 700)}")
        lines.append("- " + _summary_line(summary))
        anchors = summary.get("anchors") or []
        if anchors:
            # Only render anchors that exist verbatim in the visible turn.
            anchors = filter_anchors(anchors, turn)
            if anchors:
                lines.append("- anchors: " + " | ".join(_one_line(a, 160) for a in anchors[:3]))

    return "\n".join(lines).rstrip() + "\n"


def facts_jsonl(facts: dict[str, Any], summaries: dict[str, dict[str, Any]] | None = None) -> str:
    summaries = summaries or {}
    rows = []
    for turn in facts["turns"]:
        row = dict(turn)
        row.pop("raw", None)
        row["summary"] = summaries.get(turn["id"])
        rows.append(json.dumps(row, ensure_ascii=False, sort_keys=True))
    return "\n".join(rows) + "\n"


def write_json(path: str | os.PathLike[str], value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def load_json(path: str | os.PathLike[str]) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)
