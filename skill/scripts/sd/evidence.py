"""Evidence indexing and verification (W1).

The deterministic sidecar is the only trustworthy source of session text.  This
module builds a per-turn index of the *visible* raw text, split by source, and
checks that every quotation in an analysis appears in that index.

Nothing here calls an LLM.  The same index is reused by the hotspot windows
(:mod:`sd.hotspots`) and by the validator-run analyzer
(:mod:`sd.validators`).
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Iterable

_WS_RE = re.compile(r"\s+")


def _json_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def _turn_sources(turn: dict[str, Any]) -> dict[str, str]:
    """Return the visible text of a facts turn grouped by source."""
    sources: dict[str, list[str]] = {
        "reasoning": [],
        "text": [],
        "tool_input": [],
        "tool_output": [],
    }
    for part in turn.get("parts") or []:
        part_type = part.get("type")
        if part_type == "reasoning":
            text = part.get("text")
            if text:
                sources["reasoning"].append(str(text))
        elif part_type == "text":
            text = part.get("text")
            if text:
                sources["text"].append(str(text))
        elif part_type == "tool":
            if part.get("input") is not None:
                sources["tool_input"].append(_json_text(part.get("input")))
            if part.get("output") is not None:
                sources["tool_output"].append(str(part.get("output")))
            title = part.get("title")
            if title:
                sources["tool_output"].append(str(title))
    return {key: "\n".join(values) for key, values in sources.items()}


def _is_truncated(turn: dict[str, Any]) -> bool:
    if not turn.get("content_complete", True):
        return True
    return any(bool(part.get("truncated")) for part in turn.get("parts") or [])


def turn_text_index(facts: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build ``{turn_id: visible text by source}`` for ``facts``.

    Each entry has the keys ``reasoning``, ``text``, ``tool_input``,
    ``tool_output``, ``all``, ``truncated``, ``complete``, ``original_chars``
    and ``index``.  ``all`` is the concatenation used for quote checks.
    """
    index: dict[str, dict[str, Any]] = {}
    for turn in facts.get("turns") or []:
        turn_id = str(turn.get("id") or "")
        if not turn_id:
            continue
        sources = _turn_sources(turn)
        all_text = "\n".join(
            text for text in sources.values() if text
        )
        truncated = _is_truncated(turn)
        index[turn_id] = {
            "id": turn_id,
            "turn": turn.get("index"),
            "reasoning": sources["reasoning"],
            "text": sources["text"],
            "tool_input": sources["tool_input"],
            "tool_output": sources["tool_output"],
            "all": all_text,
            "truncated": truncated,
            "complete": not truncated,
            "original_chars": turn.get("original_chars"),
            "visible_chars": turn.get("visible_chars"),
        }
    return index


def norm(text: Any) -> str:
    """Whitespace- and case-normalise text without stripping letters.

    NFKC is important for Arabic presentation forms and full-width punctuation.
    Diacritics and Arabic letters are deliberately preserved: both lyrics and
    file names occur in tool output, and stripping them would create false
    evidence matches.
    """
    if text is None:
        return ""
    value = unicodedata.normalize("NFKC", str(text))
    value = _WS_RE.sub(" ", value)
    return value.strip().casefold()


def _entry_sources(turn: dict[str, Any]) -> dict[str, str]:
    if all(key in turn for key in ("reasoning", "text", "tool_input", "tool_output")):
        return {
            "reasoning": str(turn.get("reasoning") or ""),
            "text": str(turn.get("text") or ""),
            "tool_input": str(turn.get("tool_input") or ""),
            "tool_output": str(turn.get("tool_output") or ""),
            "all": str(turn.get("all") or ""),
        }
    sources = _turn_sources(turn)
    sources["all"] = "\n".join(text for text in sources.values() if text)
    return sources


def quote_in_turn(quote: Any, turn: dict[str, Any], source: str | None = None) -> bool:
    """Return True when ``quote`` appears in the visible text of ``turn``.

    ``turn`` may be a facts turn or an entry produced by
    :func:`turn_text_index`.  If ``source`` is given it is tried first, then the
    whole visible turn, so a correct quote filed under the wrong source still
    verifies as evidence.
    """
    wanted = norm(quote)
    if not wanted:
        return False
    sources = _entry_sources(turn)
    if source and source in sources and wanted in norm(sources[source]):
        return True
    if wanted in norm(sources.get("all") or ""):
        return True
    return any(wanted in norm(text) for text in sources.values() if text)


def filter_anchors(anchors: Iterable[Any], turn: dict[str, Any]) -> list[str]:
    """Drop summarizer anchors that are not present verbatim in ``turn``."""
    result: list[str] = []
    for anchor in anchors or []:
        text = " ".join(str(anchor).split())[:160]
        if text and quote_in_turn(text, turn):
            result.append(text)
    return result


def _normalise_evidence(raw: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return items
    for item in raw:
        if isinstance(item, str):
            items.append({"turn": str(item), "quote": "", "source": ""})
            continue
        if not isinstance(item, dict):
            continue
        turn = str(item.get("turn") or item.get("turn_id") or "").strip()
        quote = " ".join(str(item.get("quote") or "").split())[:200]
        source = str(item.get("source") or "").strip().lower()
        items.append({"turn": turn, "quote": quote, "source": source})
    return items


def _as_turns(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, (list, tuple, set)):
        return [str(item) for item in raw if str(item).strip()]
    return []


def _status_for_items(item_statuses: list[str], has_quote: bool) -> str:
    if not item_statuses:
        return "unverified"
    if all(status == "verified" for status in item_statuses):
        return "verified"
    if any(status == "verified" for status in item_statuses):
        return "partial"
    if has_quote and all(status == "unverifiable_truncated" for status in item_statuses):
        return "unverifiable_truncated"
    return "unverified"


def verify_analysis(
    analysis: dict[str, Any],
    facts: dict[str, Any],
    index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Annotate findings and skill changes with verification status.

    Policy (from the v1.1.0 plan):

    * unknown turn IDs are removed and recorded in
      ``analysis["verification"]["dropped_turn_ids"]``;
    * ``unverified`` findings have confidence capped at ``0.3`` and are moved
      to the unverified section by the renderer;
    * a quote missing from a truncated turn is ``unverifiable_truncated`` and
      is not treated as a failure;
    * a skill change needs at least one valid evidence turn to stay in the main
      list.

    The function mutates and returns ``analysis`` for convenience.
    """
    if index is None:
        index = turn_text_index(facts)

    dropped: set[str] = set()
    counts = {
        "verified": 0,
        "partial": 0,
        "unverified": 0,
        "unverifiable_truncated": 0,
        "legacy": 0,
    }
    finding_status: dict[str, str] = {}

    findings = analysis.get("findings")
    if not isinstance(findings, list):
        findings = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        raw_evidence = finding.get("evidence")
        evidence = _normalise_evidence(raw_evidence)
        legacy_turns = _as_turns(finding.get("turns"))

        # Old-format analysis has turns but no evidence.  Keep it renderable
        # and out of the verification score.
        if not evidence:
            finding["verification"] = "legacy"
            counts["legacy"] += 1
            finding_status[str(finding.get("id") or "")] = "legacy"
            continue

        item_statuses: list[str] = []
        verified_evidence: list[dict[str, Any]] = []
        for item in evidence:
            turn_id = item.get("turn") or ""
            if not turn_id or turn_id not in index:
                if turn_id:
                    dropped.add(turn_id)
                item_statuses.append("unverified")
                continue
            entry = index[turn_id]
            quote = item.get("quote") or ""
            if quote:
                found = quote_in_turn(quote, entry, item.get("source") or None)
                if found:
                    status = "verified"
                elif entry.get("truncated"):
                    status = "unverifiable_truncated"
                else:
                    status = "unverified"
            else:
                # A turn-only evidence item can verify existence, but there is
                # no quote to check.  Treat it as verified only when the source
                # is complete; otherwise it is uncertain.
                status = "unverifiable_truncated" if entry.get("truncated") else "verified"
            item_statuses.append(status)
            verified_evidence.append({**item, "status": status})

        status = _status_for_items(
            item_statuses, has_quote=any(item.get("quote") for item in evidence)
        )
        finding["evidence"] = verified_evidence
        # The compatibility field is derived from the visible evidence.
        derived_turns = []
        for item in verified_evidence:
            turn_id = item.get("turn")
            if turn_id and turn_id not in derived_turns:
                derived_turns.append(turn_id)
        if derived_turns:
            finding["turns"] = derived_turns
        finding["turns"] = [
            turn for turn in _as_turns(finding.get("turns")) if turn not in dropped
        ]
        finding["verification"] = status
        finding["verification_items"] = item_statuses
        if status == "unverified":
            finding["confidence"] = min(float(finding.get("confidence") or 0.0), 0.3)
        counts[status] = counts.get(status, 0) + 1
        finding_status[str(finding.get("id") or "")] = status

    changes = analysis.get("skill_changes")
    if not isinstance(changes, list):
        changes = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        turns = _as_turns(change.get("evidence_turns"))
        known = [turn for turn in turns if turn in index]
        dropped.update(turn for turn in turns if turn not in index)
        change["evidence_turns"] = known
        if not turns:
            change["verification"] = "legacy"
            counts["legacy"] += 0
        elif known:
            change["verification"] = "verified" if len(known) == len(turns) else "partial"
        else:
            change["verification"] = "unverified"
        change["has_verified_evidence"] = bool(known)

    analysis["verification"] = {
        "dropped_turn_ids": sorted(dropped),
        "counts": counts,
        "verified": counts["verified"],
        "total": sum(
            counts[key]
            for key in ("verified", "partial", "unverified", "unverifiable_truncated")
        ),
        "findings": finding_status,
    }
    return analysis


def unverified_findings(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        finding
        for finding in analysis.get("findings") or []
        if isinstance(finding, dict) and finding.get("verification") == "unverified"
    ]


def verified_findings(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """Findings that belong in the main list.

    ``partial`` findings still have at least one verified evidence item, so they
    stay in the main list with a badge.  Only wholly unverified findings move.
    """
    return [
        finding
        for finding in analysis.get("findings") or []
        if isinstance(finding, dict) and finding.get("verification") != "unverified"
    ]


def has_verification(analysis: dict[str, Any]) -> bool:
    return any(
        isinstance(finding, dict) and finding.get("verification") not in (None, "legacy")
        for finding in analysis.get("findings") or []
    )
