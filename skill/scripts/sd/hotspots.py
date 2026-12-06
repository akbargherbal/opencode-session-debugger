"""Deterministic hotspot ranking and reasoning-window extraction (W2).

Long reasoning turns are where assumption drift usually happens.  The v1.0.0
summarizer saw only the head and tail of such a turn, which loses the middle
where the agent changes its mind.  This module ranks the most interesting turns
and extracts labelled windows around pivot markers (``wait``, ``actually``,
``recompute``, ...) so the summarizer and analyst can see them.
"""

from __future__ import annotations

import json
import re
import statistics
from pathlib import Path
from typing import Any, Iterable

DEFAULT_MARKERS: tuple[str, ...] = (
    "wait",
    "actually",
    "hmm",
    "oops",
    "mistake",
    "wrong",
    "still",
    "again",
    "instead",
    "doesn't",
    "violat",
    "mismatch",
    "recompute",
    "recalculate",
    "off by",
    "fix",
)

HEAD_CHARS = 600
TAIL_CHARS = 600
DEFAULT_RADIUS = 300
DEFAULT_MAX_WINDOWS = 6
DEFAULT_MAX_CHARS = 3500


def load_markers(path: str | Path | None) -> list[str]:
    """Load a marker list from JSON (list or ``{"markers": [...]}``) or text."""
    if not path:
        return list(DEFAULT_MARKERS)
    target = Path(path)
    text = target.read_text(encoding="utf-8")
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return [line.strip() for line in text.splitlines() if line.strip()] or list(DEFAULT_MARKERS)
    if isinstance(value, dict):
        value = value.get("markers") or []
    if isinstance(value, str):
        value = [value]
    markers = [str(item) for item in value if str(item).strip()]
    return markers or list(DEFAULT_MARKERS)


def _marker_positions(text: str, markers: Iterable[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for marker in markers:
        if not marker:
            continue
        for match in re.finditer(re.escape(marker), text, re.IGNORECASE):
            spans.append((match.start(), match.end()))
    return spans


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    spans = sorted(spans)
    merged = [list(spans[0])]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def windows(
    text: str,
    markers: Iterable[str] | None = None,
    radius: int = DEFAULT_RADIUS,
    max_windows: int = DEFAULT_MAX_WINDOWS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Return labelled head/tail/marker windows from ``text``.

    Marker windows are merged when they overlap.  Head and tail are always
    included, then marker windows are added in positional order until either
    ``max_windows`` marker windows or ``max_chars`` is reached.  Labels use the
    form ``[window @a–b of N]`` so a quote copied from a window can be checked
    against the raw turn by the evidence verifier.
    """
    if not text:
        return ""
    text = str(text)
    total = len(text)
    if total <= max_chars:
        return f"[window @0–{total} of {total}]\n{text}"

    marker_spans = _marker_positions(text, markers or DEFAULT_MARKERS)
    marker_intervals = _merge(
        [
            (max(0, start - radius), min(total, end + radius))
            for start, end in marker_spans
        ]
    )[:max_windows]

    head = (0, min(total, HEAD_CHARS))
    tail = (max(0, total - TAIL_CHARS), total)
    intervals = _merge([head, tail, *marker_intervals])

    def render() -> str:
        chunks = []
        for start, end in intervals:
            # Skip empty slices that can appear after merging at the edges.
            chunks.append(f"[window @{start}–{end} of {total}]\n{text[start:end]}")
        return "\n\n".join(chunks)

    # Drop marker windows from the end until the rendered block fits.  Head and
    # tail remain because they are the first and last merged intervals.
    while len(render()) > max_chars and len(intervals) > 2:
        intervals.pop(-2)
    rendered = render()
    if len(rendered) > max_chars:
        rendered = _clip(rendered, max_chars)
    return rendered


def _reasoning_text(turn: dict[str, Any]) -> str:
    chunks = []
    for part in turn.get("parts") or []:
        if part.get("type") == "reasoning" and part.get("text"):
            chunks.append(str(part["text"]))
    return "\n".join(chunks)


def _flag_reasons(turn: dict[str, Any]) -> list[str]:
    flags = set(turn.get("flags") or [])
    reasons = []
    for flag in ("repeated_call", "tool_error", "validator_stuck"):
        if flag in flags:
            reasons.append(f"flag:{flag}")
    return reasons


def rank_hotspots(
    facts: dict[str, Any],
    *,
    limit: int = 8,
    min_reasoning_tokens: int = 5_000,
    min_duration_ms: int = 30_000,
    relative_multiple: float = 5.0,
    min_relative_tokens: int = 1_500,
) -> list[dict[str, Any]]:
    """Return the top hotspot turns, deterministically ordered."""
    turns = facts.get("turns") or []
    nonzero = [t["tokens"]["reasoning"] for t in turns if t.get("tokens", {}).get("reasoning", 0) > 0]
    median = statistics.median(nonzero) if nonzero else 0

    ranked: list[dict[str, Any]] = []
    for turn in turns:
        tokens = int(turn.get("tokens", {}).get("reasoning") or 0)
        duration = turn.get("duration_ms")
        reasons: list[str] = []
        if tokens >= min_reasoning_tokens:
            reasons.append(f"reasoning_tokens>={min_reasoning_tokens}")
        if duration is not None and duration >= min_duration_ms:
            reasons.append(f"duration>={min_duration_ms}ms")
        if median and tokens >= relative_multiple * median and tokens >= min_relative_tokens:
            reasons.append(f"reasoning>={relative_multiple:g}x_median")
        reasons.extend(_flag_reasons(turn))
        if not reasons:
            continue
        ranked.append(
            {
                "turn": turn["index"],
                "turn_id": turn["id"],
                "reasons": reasons,
                "reasoning_tokens": tokens,
                "duration_ms": duration,
            }
        )

    ranked.sort(
        key=lambda row: (
            row["reasoning_tokens"],
            row["duration_ms"] or 0,
            -row["turn"],
        ),
        reverse=True,
    )
    return ranked[:limit]


def annotate_hotspots(
    facts: dict[str, Any],
    *,
    markers: Iterable[str] | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Write ``facts["hotspots"]`` and add the related turn flags."""
    hotspots = rank_hotspots(facts, limit=limit)
    # Re-ranking can change the set (for example after a custom validator
    # pattern); drop stale annotations before adding the new ones.
    for turn in facts.get("turns") or []:
        flags = turn.get("flags") or []
        turn["flags"] = [
            flag for flag in flags if flag not in ("hotspot", "window_unavailable")
        ]
    by_index = {turn["index"]: turn for turn in facts.get("turns") or []}
    for row in hotspots:
        turn = by_index.get(row["turn"])
        if turn is None:
            continue
        flags = turn.setdefault("flags", [])
        if "hotspot" not in flags:
            flags.append("hotspot")
        if not _reasoning_text(turn):
            row["window_unavailable"] = True
            if "window_unavailable" not in flags:
                flags.append("window_unavailable")
    facts["hotspots"] = hotspots
    return hotspots


def ensure_hotspots(
    facts: dict[str, Any],
    *,
    markers: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    if "hotspots" not in facts:
        return annotate_hotspots(facts, markers=markers)
    return facts.get("hotspots") or []


def hotspot_blocks(
    facts: dict[str, Any],
    *,
    markers: Iterable[str] | None = None,
    max_chars: int = 12_000,
) -> str:
    """Render hotspot turns and their reasoning windows for the analyst."""
    hotspots = ensure_hotspots(facts, markers=markers)
    if not hotspots:
        return ""
    turns = {turn["index"]: turn for turn in facts.get("turns") or []}
    chunks = []
    used = 0
    for row in hotspots:
        turn = turns.get(row["turn"])
        if turn is None:
            continue
        reasons = ", ".join(row.get("reasons") or [])
        header = (
            f"### T{row['turn']:02d} {row['turn_id']} — {reasons}; "
            f"reasoning {row.get('reasoning_tokens', 0):,} tokens, "
            f"duration {row.get('duration_ms')} ms"
        )
        reasoning = _reasoning_text(turn)
        if reasoning:
            body = windows(reasoning, markers, max_chars=min(2_500, max_chars - used))
        else:
            body = "(reasoning text unavailable in the export)"
        chunk = header + "\n" + body
        if used + len(chunk) > max_chars:
            remaining = max(0, max_chars - used)
            if remaining < 200:
                break
            chunk = _clip(chunk, remaining)
        chunks.append(chunk)
        used += len(chunk)
        if used >= max_chars:
            break
    return "\n\n".join(chunks)


def render_hotspots(
    facts: dict[str, Any],
    *,
    markers: Iterable[str] | None = None,
    max_chars_per_turn: int = 2_000,
) -> str:
    """Render a Markdown Hotspots section (empty string when there are none)."""
    hotspots = ensure_hotspots(facts, markers=markers)
    if not hotspots:
        return ""
    turns = {turn["index"]: turn for turn in facts.get("turns") or []}
    lines = ["## Hotspots", ""]
    for row in hotspots:
        turn = turns.get(row["turn"])
        if turn is None:
            continue
        reasons = ", ".join(row.get("reasons") or [])
        lines.append(
            f"### T{row['turn']:02d} `{row['turn_id']}` — {reasons}"
        )
        lines.append(
            f"- reasoning tokens: {row.get('reasoning_tokens', 0):,} | "
            f"duration: {row.get('duration_ms')} ms"
        )
        reasoning = _reasoning_text(turn)
        if not reasoning:
            lines.append("- reasoning text: unavailable in the export (`window_unavailable`)")
            lines.append("")
            continue
        body = windows(reasoning, markers, max_chars=max_chars_per_turn)
        for line in body.splitlines():
            lines.append("  " + line)
        lines.append("")
    return "\n".join(lines).rstrip()
