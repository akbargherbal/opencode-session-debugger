"""Cheap, stateless per-turn summarization.

One call per assistant turn. The call is deliberately narrow: it receives the
user's request, the skill name, the deterministic facts for that turn, and the
visible turn content. It is told to describe, not judge, and to mark missing
information as ``unknown``.

The high-end model is the only consumer of these summaries. They are a lossy
index, not evidence.
"""

from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from .core import clip_text, sha256_text, write_json
from .evidence import filter_anchors
from .hotspots import ensure_hotspots, windows
from .llm import DEFAULT_CHEAP_MODEL, LLMError, make_client, parse_json_object

PROMPT_VERSION = "2026-12-04.2"

SUMMARY_SYSTEM = """You summarize one turn of an AI coding-agent session.
Describe what is there. Do not judge quality, diagnose causes, or speculate.
Output one compact JSON object and nothing else. Never invent a tool result,
file content, error, or observation that is not in the provided text.

The FACTS line is authoritative. Do not contradict it and do not re-derive
status, token counts, or durations from the prose.

Field rules:
- intent: what the agent is trying to accomplish in this turn (one sentence).
- action: the concrete action it takes (one sentence).
- expected: what the agent appears to expect will happen next. Quote or closely
  paraphrase only if the turn states or clearly implies it; otherwise "unknown".
- observed: what the tool result or environment actually returned in this turn.
  Include errors verbatim if present; otherwise "none".
- mismatch: compare expected with observed. One of "none", "possible", "clear",
  "unknown". Use "unknown" when expected is unknown or there is no observation.
- verification: "verified" if the turn shows the agent checking a claim against
  a tool result; "assumed" if it asserts something without checking; otherwise
  "unknown".
- anchors: 0-3 short verbatim snippets (<=120 chars each) copied from the text:
  error messages, key values, paths, or identifiers. Do not paraphrase anchors.
- notes: optional one sentence of neutral context, or "".
"""

SUMMARY_INSTRUCTIONS = """Return exactly this JSON shape:
{
  "intent": "string",
  "action": "string",
  "expected": "string",
  "observed": "string",
  "mismatch": "none|possible|clear|unknown",
  "verification": "verified|assumed|unknown",
  "anchors": ["string"],
  "notes": "string"
}
"""

VALID_MISMATCH = {"none", "possible", "clear", "unknown"}
VALID_VERIFICATION = {"verified", "assumed", "unknown"}


def _part_lines(
    turn: dict[str, Any],
    max_chars: int,
    *,
    hotspot: bool = False,
    markers: list[str] | None = None,
) -> str:
    lines: list[str] = []
    budget = max_chars
    for part in turn.get("parts") or []:
        part_type = part.get("type")
        if part_type in ("reasoning", "text"):
            raw = part.get("text") or ""
            if hotspot:
                text = windows(
                    str(raw),
                    markers,
                    max_chars=max(200, min(budget, 3_500)),
                )
            else:
                # Byte-identical to v1.0.0 for non-hotspot turns, preserving
                # the existing summary cache.
                text = clip_text(raw, max_chars=budget)
            label = "[reasoning]" if part_type == "reasoning" else "[assistant text]"
            lines.append(label + "\n" + text)
            budget -= len(text)
        elif part_type == "tool":
            head = f"[tool_call name={part.get('name') or 'unknown'} status={part.get('status') or 'unknown'}]"
            lines.append(head)
            if part.get("input") is not None:
                raw = json.dumps(part["input"], ensure_ascii=False)
                text = clip_text(raw, max_chars=max(400, budget // 2))
                lines.append("input: " + text)
                budget -= len(text)
            if part.get("output") is not None:
                text = clip_text(str(part["output"]), max_chars=max(800, budget))
                lines.append("[tool_result]\n" + text)
                budget -= len(text)
        if budget <= 0:
            lines.append("... [turn content clipped for summarization] ...")
            break
    return "\n\n".join(lines) if lines else "(no visible content)"


def build_user_prompt(
    turn: dict[str, Any],
    *,
    user_request: str,
    skill_name: str,
    max_chars: int = 7000,
    hotspot: bool = False,
    markers: list[str] | None = None,
) -> str:
    facts = {
        "index": turn.get("index"),
        "status": turn.get("status"),
        "finish": turn.get("finish"),
        "duration_ms": turn.get("duration_ms"),
        "tokens": turn.get("tokens"),
        "context_tokens": turn.get("context_tokens"),
        "content_truncated": not turn.get("content_complete", True),
        "visible_chars": turn.get("visible_chars"),
        "original_chars": turn.get("original_chars"),
        "flags": turn.get("flags") or [],
    }
    source_note = ""
    if not turn.get("content_complete", True):
        tr = turn.get("truncation") or {}
        source_note = (
            "\nSOURCE NOTE: the turn content below is truncated in the source export "
            f"({tr.get('visible_chars', '?')}/{tr.get('total_chars', '?')} chars visible). "
            "Describe only the visible prefix. Do not infer what is missing; use "
            '"unknown" where the missing text would be required.\n'
        )
    return (
        "TASK CONTEXT (fixed for every turn):\n"
        f"- User request: {user_request or 'unknown'}\n"
        f"- Skill: {skill_name or 'unknown'}\n\n"
        "TURN FACTS (authoritative; do not recompute):\n"
        f"{json.dumps(facts, ensure_ascii=False)}\n"
        f"{source_note}\n"
        "TURN CONTENT:\n"
        f"{_part_lines(turn, max_chars, hotspot=hotspot, markers=markers)}\n\n"
        f"{SUMMARY_INSTRUCTIONS}"
    )


def validate_summary(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("summary is not an object")

    def text(key: str, limit: int = 600) -> str:
        raw = value.get(key)
        if raw is None:
            return ""
        raw = " ".join(str(raw).split())
        return raw[:limit]

    summary = {
        "intent": text("intent") or "unknown",
        "action": text("action") or "unknown",
        "expected": text("expected") or "unknown",
        "observed": text("observed") or "none",
        "mismatch": text("mismatch", 20).lower(),
        "verification": text("verification", 20).lower(),
        "anchors": [],
        "notes": text("notes"),
    }
    if summary["mismatch"] not in VALID_MISMATCH:
        summary["mismatch"] = "unknown"
    if summary["verification"] not in VALID_VERIFICATION:
        summary["verification"] = "unknown"
    anchors = value.get("anchors") or []
    if isinstance(anchors, str):
        anchors = [anchors]
    if isinstance(anchors, list):
        summary["anchors"] = [
            " ".join(str(a).split())[:160]
            for a in anchors
            if str(a).strip()
        ][:3]
    return summary


def _repair_prompt(base_prompt: str, bad_reply: str, error: Exception) -> str:
    return (
        base_prompt
        + "\n\nYour previous reply was invalid: "
        + str(error)
        + "\nPrevious reply:\n"
        + bad_reply[:2000]
        + "\nReturn only the corrected JSON object."
    )


def summarize_one(
    client: DeepSeekClient,
    turn: dict[str, Any],
    *,
    user_request: str,
    skill_name: str,
    model: str,
    max_chars: int = 7000,
    max_tokens: int = 700,
    hotspot: bool = False,
    markers: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    prompt = build_user_prompt(
        turn,
        user_request=user_request,
        skill_name=skill_name,
        max_chars=max_chars,
        hotspot=hotspot,
        markers=markers,
    )
    last_error: Exception | None = None
    last_text = ""
    for attempt in range(2):
        result = client.chat(
            model,
            SUMMARY_SYSTEM,
            prompt if attempt == 0 else _repair_prompt(prompt, last_text, last_error or ValueError("invalid")),
            max_tokens=max_tokens,
            json_mode=True,
            disable_thinking=True,
            temperature=0.0,
        )
        last_text = result.text
        try:
            parsed = parse_json_object(result.text)
            summary = validate_summary(parsed)
            # Anchors must exist verbatim in the visible turn.  A fabricated
            # anchor is worse than no anchor.
            summary["anchors"] = filter_anchors(summary.get("anchors") or [], turn)
            return summary, result.as_dict()
        except Exception as error:  # malformed JSON / schema violation
            last_error = error
    raise LLMError(f"summarizer returned invalid JSON for turn {turn.get('id')}: {last_error}")


def _cache_key(
    model: str,
    prompt: str,
    *,
    user_request: str,
    skill_name: str,
) -> str:
    return sha256_text(
        json.dumps(
            {
                "version": PROMPT_VERSION,
                "model": model,
                "system": SUMMARY_SYSTEM,
                "prompt": prompt,
                "user_request": user_request,
                "skill_name": skill_name,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )


def summarize_facts(
    facts: dict[str, Any],
    *,
    model: str = DEFAULT_CHEAP_MODEL,
    skill_name: str = "",
    cache_dir: str | os.PathLike[str] | None = None,
    jobs: int = 6,
    limit: int | None = None,
    only: list[str] | None = None,
    max_chars: int = 7000,
    max_tokens: int = 700,
    use_cache: bool = True,
    markers: list[str] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    progress = progress or (lambda message: print(message, file=sys.stderr))
    user_request = facts["meta"].get("user_request") or ""
    # Default to a per-user cache so summarizing a second skill in a second
    # project reuses the same content-addressed entries instead of creating a
    # new cache inside each project.
    cache_dir = Path(
        cache_dir
        or os.environ.get("SESSION_DEBUGGER_CACHE")
        or (Path.home() / ".cache" / "session-debugger" / "summaries")
    )
    if use_cache:
        cache_dir.mkdir(parents=True, exist_ok=True)

    client = make_client(model)
    turns = list(facts["turns"])
    if only:
        wanted = set(only)
        turns = [t for t in turns if t["id"] in wanted or str(t["index"]) in wanted]
    if limit:
        turns = turns[:limit]

    results: dict[str, dict[str, Any]] = {}
    usage_rows: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    cache_hits = 0
    hotspot_ids = {
        row.get("turn_id")
        for row in ensure_hotspots(facts, markers=markers)
        if row.get("turn_id")
    }

    def work(turn: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any], bool]:
        is_hotspot = turn["id"] in hotspot_ids
        prompt = build_user_prompt(
            turn,
            user_request=user_request,
            skill_name=skill_name,
            max_chars=max_chars,
            hotspot=is_hotspot,
            markers=markers,
        )
        key = _cache_key(model, prompt, user_request=user_request, skill_name=skill_name)
        cache_path = cache_dir / f"{key}.json"
        if use_cache and cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            return turn["id"], cached["summary"], cached.get("llm", {}), True
        summary, llm = summarize_one(
            client,
            turn,
            user_request=user_request,
            skill_name=skill_name,
            model=model,
            max_chars=max_chars,
            max_tokens=max_tokens,
            hotspot=is_hotspot,
            markers=markers,
        )
        if use_cache:
            write_json(cache_path, {"summary": summary, "llm": llm, "turn_id": turn["id"]})
        return turn["id"], summary, llm, False

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {pool.submit(work, turn): turn for turn in turns}
        for future in as_completed(futures):
            turn = futures[future]
            try:
                turn_id, summary, llm, hit = future.result()
                results[turn_id] = summary
                usage_rows.append({"turn": turn["index"], "id": turn_id, **llm})
                if hit:
                    cache_hits += 1
                progress(
                    f"  summarized T{turn['index']:02d} {turn_id}"
                    + (" (cache)" if hit else "")
                )
            except Exception as error:
                errors[turn["id"]] = str(error)
                progress(f"  ERROR T{turn['index']:02d} {turn['id']}: {error}")

    usage = {
        "prompt_tokens": sum(int(r.get("usage", {}).get("prompt_tokens") or 0) for r in usage_rows),
        "completion_tokens": sum(int(r.get("usage", {}).get("completion_tokens") or 0) for r in usage_rows),
        "reasoning_tokens": sum(
            int((r.get("usage", {}).get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
            for r in usage_rows
        ),
        "cached_tokens": sum(
            int((r.get("usage", {}).get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            for r in usage_rows
        ),
        "calls": len(usage_rows),
        "cache_hits": cache_hits,
    }
    return {
        "meta": {
            "source": facts["meta"].get("file"),
            "session_id": facts["meta"].get("session_id"),
            "model": model,
            "prompt_version": PROMPT_VERSION,
            "skill_name": skill_name,
            "user_request": user_request,
            "turns_total": len(facts["turns"]),
            "turns_summarized": len(results),
            "degraded_source": facts["meta"].get("degraded", False),
        },
        "summaries": results,
        "usage": usage,
        "errors": errors,
        "turns": usage_rows,
    }
