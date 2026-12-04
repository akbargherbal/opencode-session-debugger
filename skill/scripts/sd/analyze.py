"""Optional high-end analysis and report rendering.

In normal use the opencode agent is the high-end model: ``prepare`` produces
the merged trace, the agent reads it, and ``drill`` fetches raw turns on
demand. This module exists for the fully automated path (CI, batch runs) and
for the two-pass "single shot + capped drill-down" loop.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from .core import facts_jsonl, render_trace, write_json
from .llm import LLMError, make_client, parse_json_object

ANALYSIS_VERSION = "2026-12-04.1"
DEFAULT_STRONG_MODEL = "opencode/deepseek-v4.1-flash-free"
MAX_TRACE_CHARS = 80_000
MAX_SPEC_CHARS = 40_000
MAX_DRILL_TURNS = 5
MAX_DRILL_CHARS = 9_000

ANALYSIS_SYSTEM = """You are a senior debugging analyst for AI agent skills.
You receive a skill specification, deterministic session facts, a turn-by-turn
trace summarized by a cheap model, and optionally raw evidence for a few turns.

Your job is to diagnose why the session went the way it did and propose
concrete improvements to the skill.

Epistemic rules:
- Deterministic facts (statuses, token counts, durations, tool status) are
  authoritative. Summaries are a lossy index; mark uncertainty.
- Weigh tool results above the agent's stated reasoning. Reasoning is a hint,
  not proof.
- Never invent a tool result, file content, error, or observation. If evidence
  is missing, say so.
- Separate observation ("the trace shows X") from inference ("this likely
  caused Y").
- Cite turn IDs for every finding. Prefer a few high-value findings over many
  speculative ones.
- If the source is degraded/truncated, say so explicitly and lower confidence.
- Do not blame the skill for a choice the evidence does not support. Consider
  that the skill may be ambiguous rather than ignored.

Treat setup and discoverability failures as findings when they cost turns: the
skill could not be loaded or registered, a required binary was missing, or a
path was wrong. Say whether the fix belongs in SKILL.md, in the skill's install
instructions, or in the environment. Reserve open_questions for things the
trace genuinely cannot answer.

Look for: detours and fallbacks, redundant/repeated work, assumption drift,
deviation from the skill's intended workflow, tokens spent without progress,
goal drift, and content-level bugs.
"""

ANALYSIS_INSTRUCTIONS = """Return exactly this JSON object:
{
  "verdict": "2-4 sentence summary of what happened and whether the skill worked",
  "confidence": 0.0,
  "findings": [
    {
      "id": "F1",
      "severity": "high|medium|low",
      "category": "detour|repeated_work|assumption_drift|skill_deviation|wasted_tokens|goal_drift|content_bug|other",
      "turns": ["msg_..."],
      "observation": "what the trace shows, with concrete evidence",
      "inference": "why it matters / likely cause",
      "confidence": 0.0
    }
  ],
  "skill_changes": [
    {
      "file": "SKILL.md or scripts/...",
      "change": "specific edit to make",
      "rationale": "why this edit follows from the findings",
      "evidence_turns": ["msg_..."]
    }
  ],
  "drill_requests": [
    {"turn": "msg_...", "question": "what to check in the raw turn"}
  ],
  "open_questions": ["..."]
}

Constraints:
- findings: at most 8.
- skill_changes: at most 6, concrete and local to the skill.
- drill_requests: at most 5; use them only when a summary is too ambiguous to
  support a finding. If no drill is needed, return [].
- Use only turn IDs that appear in the trace.
"""


def load_skill_spec(path: str | os.PathLike[str] | None) -> str:
    if not path:
        return "(no skill specification supplied; diagnose the session only, not the skill)"
    target = Path(path)
    if not target.exists():
        return f"(skill path not found: {target})"
    if target.is_dir():
        chunks = []
        used = 0
        skill_md = target / "SKILL.md"
        if skill_md.exists():
            text = skill_md.read_text(encoding="utf-8", errors="replace")
            chunks.append(f"=== {skill_md.name} ===\n{text}")
            used += len(text)

        files = sorted(
            p
            for p in target.rglob("*")
            if p.is_file()
            and p.name != "SKILL.md"
            and ".git" not in p.parts
            and "__pycache__" not in p.parts
        )
        included: list[str] = []
        skipped: list[str] = []
        text_suffixes = {".md", ".py", ".sh", ".toml", ".json", ".yaml", ".yml", ".txt", ".js", ".ts"}
        for file in files:
            rel = file.relative_to(target).as_posix()
            if file.suffix.lower() not in text_suffixes or file.stat().st_size > 20_000:
                skipped.append(rel)
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
            if used + len(text) > MAX_SPEC_CHARS:
                skipped.append(rel)
                continue
            chunks.append(f"=== {rel} ===\n{text}")
            included.append(rel)
            used += len(text)

        if included:
            chunks.append("=== included supporting files ===\n" + "\n".join(included))
        if skipped:
            chunks.append("=== supporting files not inlined ===\n" + "\n".join(skipped[:200]))
        text = "\n\n".join(chunks) or "(skill directory is empty)"
    else:
        text = target.read_text(encoding="utf-8", errors="replace")
    if len(text) > MAX_SPEC_CHARS:
        text = text[:MAX_SPEC_CHARS] + f"\n... [skill spec clipped at {MAX_SPEC_CHARS} chars] ..."
    return text


def _aggregates_block(facts: dict[str, Any]) -> str:
    return json.dumps(
        {
            "meta": facts["meta"],
            "totals": facts["totals"],
            "aggregates": facts["aggregates"],
        },
        ensure_ascii=False,
        indent=2,
    )


def build_analysis_prompt(
    facts: dict[str, Any],
    summaries: dict[str, dict[str, Any]],
    skill_spec: str,
    *,
    drill_evidence: str = "",
    allow_drills: bool = True,
) -> str:
    trace = render_trace(facts, summaries, notable_only=True)
    if len(trace) > MAX_TRACE_CHARS:
        trace = trace[:MAX_TRACE_CHARS] + f"\n... [trace clipped at {MAX_TRACE_CHARS} chars] ..."
    instructions = ANALYSIS_INSTRUCTIONS
    if not allow_drills:
        instructions = instructions.replace(
            '  "drill_requests": [\n    {"turn": "msg_...", "question": "what to check in the raw turn"}\n  ],\n',
            "",
        ).replace(
            "- drill_requests: at most 5; use them only when a summary is too ambiguous to\n"
            "  support a finding. If no drill is needed, return [].\n",
            "- This is the final pass; do not request more drill-downs.\n",
        )
    sections = [
        "## SKILL SPECIFICATION\n" + skill_spec,
        "## SESSION FACTS AND AGGREGATES\n```json\n" + _aggregates_block(facts) + "\n```",
        "## MERGED TRACE\n" + trace,
    ]
    if drill_evidence:
        sections.append("## RAW DRILL-DOWN EVIDENCE\n" + drill_evidence)
    sections.append("## OUTPUT\n" + instructions)
    return "\n\n".join(sections)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def validate_analysis(value: dict[str, Any]) -> dict[str, Any]:
    def text(key: str, limit: int = 4000) -> str:
        return " ".join(str(value.get(key) or "").split())[:limit]

    findings = []
    for i, item in enumerate(value.get("findings") or []):
        if not isinstance(item, dict):
            continue
        turns = item.get("turns") or []
        if isinstance(turns, str):
            turns = [turns]
        findings.append(
            {
                "id": str(item.get("id") or f"F{i + 1}"),
                "severity": str(item.get("severity") or "medium").lower(),
                "category": str(item.get("category") or "other").lower(),
                "turns": [str(t) for t in turns if str(t).strip()],
                "observation": " ".join(str(item.get("observation") or "").split())[:2500],
                "inference": " ".join(str(item.get("inference") or "").split())[:2500],
                "confidence": _safe_float(item.get("confidence")),
            }
        )
    changes = []
    for item in value.get("skill_changes") or []:
        if not isinstance(item, dict):
            continue
        turns = item.get("evidence_turns") or []
        if isinstance(turns, str):
            turns = [turns]
        changes.append(
            {
                "file": str(item.get("file") or "SKILL.md"),
                "change": " ".join(str(item.get("change") or "").split())[:2500],
                "rationale": " ".join(str(item.get("rationale") or "").split())[:2500],
                "evidence_turns": [str(t) for t in turns if str(t).strip()],
            }
        )
    drills = []
    for item in value.get("drill_requests") or []:
        if isinstance(item, str):
            drills.append({"turn": item, "question": "inspect this turn"})
        elif isinstance(item, dict):
            drills.append(
                {
                    "turn": str(item.get("turn") or ""),
                    "question": " ".join(str(item.get("question") or "").split())[:500],
                }
            )
    questions = value.get("open_questions") or []
    if isinstance(questions, str):
        questions = [questions]
    return {
        "verdict": text("verdict"),
        "confidence": _safe_float(value.get("confidence")),
        "findings": findings[:8],
        "skill_changes": changes[:6],
        "drill_requests": [d for d in drills if d["turn"]][:MAX_DRILL_TURNS],
        "open_questions": [str(q)[:500] for q in questions][:10],
    }


def drill_evidence(facts: dict[str, Any], turn_ids: list[str], max_chars: int = MAX_DRILL_CHARS) -> str:
    wanted = set(turn_ids[:MAX_DRILL_TURNS])
    chunks = []
    for turn in facts["turns"]:
        if turn["id"] not in wanted:
            continue
        chunks.append(
            f"### T{turn['index']:02d} {turn['id']}\n"
            f"facts: finish={turn.get('finish')} duration_ms={turn.get('duration_ms')} "
            f"tokens={json.dumps(turn.get('tokens'))} flags={turn.get('flags')}\n"
            f"visible_chars={turn.get('visible_chars')}/{turn.get('original_chars')}\n"
            "content:\n" + _raw_turn_text(turn, max_chars)
        )
    return "\n\n".join(chunks) if chunks else "(no matching turns)"


def _raw_turn_text(turn: dict[str, Any], max_chars: int) -> str:
    from .core import clip_text

    chunks = []
    budget = max_chars
    for part in turn.get("parts") or []:
        if part.get("type") in ("reasoning", "text"):
            text = clip_text(part.get("text") or "", max_chars=budget)
        elif part.get("type") == "tool":
            text = json.dumps(part, ensure_ascii=False, default=str)
            text = clip_text(text, max_chars=budget)
        else:
            continue
        chunks.append(f"[{part.get('type')}]\n{text}")
        budget -= len(text)
        if budget <= 0:
            chunks.append("... [drill evidence clipped] ...")
            break
    return "\n\n".join(chunks) if chunks else "(no visible content)"


def _call_json(
    client: DeepSeekClient,
    model: str,
    system: str,
    prompt: str,
    *,
    max_tokens: int,
    progress: Any,
    label: str,
    effort: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Call the model and parse JSON, with one repair attempt.

    High-end models occasionally emit an unescaped quote inside a long
    observation. A second, explicitly corrective call is cheaper than losing a
    two-minute analysis run.
    """
    result = client.chat(
        model,
        system,
        prompt,
        max_tokens=max_tokens,
        json_mode=True,
        temperature=0.0,
        reasoning_effort=effort,
    )
    try:
        return parse_json_object(result.text), [result.as_dict()]
    except Exception as error:
        progress(f"  {label}: invalid JSON ({error}); requesting a repair")
        repair_prompt = (
            prompt
            + "\n\nYour previous reply was invalid JSON: "
            + str(error)
            + "\nPrevious reply:\n"
            + result.text[:6000]
            + "\nReturn only the corrected JSON object, with every string properly escaped."
        )
        result2 = client.chat(
            model,
            system,
            repair_prompt,
            max_tokens=max_tokens,
            json_mode=True,
            temperature=0.0,
            reasoning_effort=effort,
        )
        try:
            return parse_json_object(result2.text), [result.as_dict(), result2.as_dict()]
        except Exception as error2:
            debug_path = Path("out") / f"failed-{label}.txt"
            debug_path.parent.mkdir(parents=True, exist_ok=True)
            debug_path.write_text(
                "=== first reply ===\n" + result.text + "\n\n=== repair reply ===\n" + result2.text,
                encoding="utf-8",
            )
            raise LLMError(
                f"{label}: model did not return valid JSON after a repair attempt "
                f"({error2}); raw replies saved to {debug_path}"
            ) from error2


def _write_partial(
    path: str | os.PathLike[str],
    pass_number: int,
    analysis: dict[str, Any],
    llm: dict[str, Any],
) -> None:
    target = Path(path)
    stem = target.with_suffix("")
    partial = Path(f"{stem}.pass{pass_number}.json")
    write_json(partial, {"pass": pass_number, "analysis": analysis, "llm": llm})


def analyze_facts(
    facts: dict[str, Any],
    summaries: dict[str, dict[str, Any]],
    *,
    skill_path: str | os.PathLike[str] | None = None,
    model: str = DEFAULT_STRONG_MODEL,
    drill: bool = False,
    max_tokens: int = 8000,
    progress: Any = None,
    partial_path: str | os.PathLike[str] | None = None,
    effort: str | None = None,
) -> dict[str, Any]:
    progress = progress or (lambda message: print(message, file=sys.stderr))
    client = make_client(model)
    skill_spec = load_skill_spec(skill_path)
    passes = []
    usage_rows = []

    prompt = build_analysis_prompt(facts, summaries, skill_spec, allow_drills=True)
    progress(f"  analysis pass 1 ({model}, {len(prompt):,} chars)")
    parsed, used = _call_json(
        client,
        model,
        ANALYSIS_SYSTEM,
        prompt,
        max_tokens=max_tokens,
        progress=progress,
        label="analysis-pass-1",
        effort=effort,
    )
    usage_rows.extend(used)
    analysis = validate_analysis(parsed)
    passes.append({"pass": 1, "analysis": analysis, "llm": used[-1]})
    if partial_path:
        _write_partial(partial_path, 1, analysis, used[-1])

    if drill and analysis["drill_requests"]:
        ids = [d["turn"] for d in analysis["drill_requests"]]
        evidence = drill_evidence(facts, ids)
        prompt2 = build_analysis_prompt(
            facts,
            summaries,
            skill_spec,
            drill_evidence=evidence,
            allow_drills=False,
        )
        progress(f"  analysis pass 2 (raw drill-down for {len(ids)} turns)")
        parsed2, used2 = _call_json(
            client,
            model,
            ANALYSIS_SYSTEM,
            prompt2,
            max_tokens=max_tokens,
            progress=progress,
            label="analysis-pass-2",
            effort=effort,
        )
        usage_rows.extend(used2)
        analysis = validate_analysis(parsed2)
        passes.append({"pass": 2, "analysis": analysis, "llm": used2[-1]})
        if partial_path:
            _write_partial(partial_path, 2, analysis, used2[-1])

    usage = {
        "prompt_tokens": sum(int(r.get("usage", {}).get("prompt_tokens") or 0) for r in usage_rows),
        "completion_tokens": sum(int(r.get("usage", {}).get("completion_tokens") or 0) for r in usage_rows),
        "reasoning_tokens": sum(
            int((r.get("usage", {}).get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
            for r in usage_rows
        ),
        "calls": len(usage_rows),
    }
    return {
        "meta": {
            "source": facts["meta"].get("file"),
            "session_id": facts["meta"].get("session_id"),
            "model": model,
            "analysis_version": ANALYSIS_VERSION,
            "skill_path": str(skill_path) if skill_path else None,
            "degraded_source": facts["meta"].get("degraded", False),
        },
        "analysis": analysis,
        "passes": passes,
        "usage": usage,
    }


# ---------------------------------------------------------------------------
# Report rendering and recall validation
# ---------------------------------------------------------------------------

def render_report(result: dict[str, Any], facts: dict[str, Any] | None = None) -> str:
    analysis = result["analysis"]
    meta = result.get("meta") or {}
    lines = ["# Session debug report", ""]
    lines.append(f"- Session: `{meta.get('session_id') or '?'}`")
    lines.append(f"- Source: `{meta.get('source') or '?'}`")
    lines.append(f"- Analyst: `{meta.get('model') or '?'}`")
    if meta.get("degraded_source"):
        lines.append("- **Source degraded:** the export is truncated; confidence is capped.")
    lines.append("")
    lines.append("## Verdict")
    lines.append("")
    lines.append(analysis.get("verdict") or "(no verdict)")
    lines.append("")
    lines.append(f"Confidence: {analysis.get('confidence', 0):.2f}")
    lines.append("")
    lines.append("## Findings")
    lines.append("")
    if not analysis.get("findings"):
        lines.append("(none)")
    for finding in analysis.get("findings") or []:
        lines.append(
            f"### {finding['id']} — {finding['category']} ({finding['severity']}, "
            f"confidence {finding['confidence']:.2f})"
        )
        if finding.get("turns"):
            lines.append("Turns: " + ", ".join(f"`{t}`" for t in finding["turns"]))
        lines.append("")
        lines.append(f"- **Observation:** {finding.get('observation') or '—'}")
        lines.append(f"- **Inference:** {finding.get('inference') or '—'}")
        lines.append("")
    lines.append("## Proposed skill changes")
    lines.append("")
    if not analysis.get("skill_changes"):
        lines.append("(none)")
    for change in analysis.get("skill_changes") or []:
        lines.append(f"### `{change['file']}`")
        lines.append("")
        lines.append(f"- **Change:** {change.get('change') or '—'}")
        lines.append(f"- **Rationale:** {change.get('rationale') or '—'}")
        if change.get("evidence_turns"):
            lines.append("- **Evidence:** " + ", ".join(f"`{t}`" for t in change["evidence_turns"]))
        lines.append("")
    if analysis.get("open_questions"):
        lines.append("## Open questions")
        lines.append("")
        for question in analysis["open_questions"]:
            lines.append(f"- {question}")
        lines.append("")
    if facts is not None:
        lines.append("## Session facts")
        lines.append("")
        totals = facts["totals"]
        lines.append(
            f"- Turns: {facts['meta']['assistant_turns']} | wall: {facts['meta'].get('wall_ms')} ms | "
            f"tokens: {totals['total']:,} (input {totals['input']:,}, cache {totals['cache_read']:,}, "
            f"output {totals['output']:,}, reasoning {totals['reasoning']:,})"
        )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def validate_report(report: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    """Cheap recall test: does the report surface each known fault?

    Expected format::

        {"faults": [
          {"id": "load-fallback", "description": "...",
           "keywords": ["skill", "fallback"], "turns": ["msg_..."]}
        ]}
    """
    analysis = report.get("analysis") or report
    haystack_parts = [analysis.get("verdict") or ""]
    for finding in analysis.get("findings") or []:
        haystack_parts.extend(
            [
                finding.get("observation") or "",
                finding.get("inference") or "",
                finding.get("category") or "",
                " ".join(finding.get("turns") or []),
            ]
        )
    for change in analysis.get("skill_changes") or []:
        haystack_parts.extend([change.get("change") or "", change.get("rationale") or ""])
    haystack = "\n".join(haystack_parts).lower()

    findings = analysis.get("findings") or []
    matches = []
    found = 0
    for fault in expected.get("faults") or []:
        keywords = [str(k).lower() for k in fault.get("keywords") or []]
        any_keywords = [str(k).lower() for k in fault.get("any_keywords") or []]
        keyword_hit = True
        if keywords:
            keyword_hit = all(k in haystack for k in keywords)
        if any_keywords:
            keyword_hit = keyword_hit and any(k in haystack for k in any_keywords)
        turn_hit = True
        if fault.get("turns"):
            wanted = {str(t) for t in fault["turns"]}
            turn_hit = any(wanted & set(str(t) for t in (f.get("turns") or [])) for f in findings)
        hit = keyword_hit and turn_hit
        if hit:
            found += 1
        matches.append(
            {
                "id": fault.get("id"),
                "description": fault.get("description"),
                "keywords": keywords,
                "any_keywords": any_keywords,
                "keyword_hit": keyword_hit,
                "turn_hit": turn_hit,
                "hit": hit,
            }
        )
    total = len(matches)
    return {
        "expected": total,
        "found": found,
        "recall": (found / total) if total else None,
        "matches": matches,
    }
