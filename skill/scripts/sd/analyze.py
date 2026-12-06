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
from .evidence import (
    has_verification,
    turn_text_index,
    verify_analysis,
)
from .hotspots import ensure_hotspots, hotspot_blocks, load_markers
from .llm import DEFAULT_STRONG_MODEL, LLMError, make_client, parse_json_object
from .outcome import outcome_block
from .validators import (
    DEFAULT_VALIDATOR_PATTERN,
    annotate_validators,
    render_validator_grid,
)

ANALYSIS_VERSION = "2026-12-06.1"
MAX_TRACE_CHARS = 80_000
MAX_HOTSPOT_CHARS = 12_000
MAX_VALIDATOR_CHARS = 4_000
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

ANALYSIS_INSTRUCTIONS = """Return exactly this JSON object (analysis schema v2):
{
  "verdict": "2-4 sentence summary of what happened and whether the skill worked",
  "confidence": 0.0,
  "findings": [
    {
      "id": "F1",
      "severity": "high|medium|low",
      "category": "detour|repeated_work|assumption_drift|skill_deviation|wasted_tokens|goal_drift|content_bug|outcome_mismatch|other",
      "turns": ["msg_..."],
      "evidence": [
        {
          "turn": "msg_...",
          "quote": "verbatim text copied from that turn (<=200 chars)",
          "source": "reasoning|text|tool_input|tool_output"
        }
      ],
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

Evidence rules:
- Every finding MUST have at least one evidence item.
- The quote must be copied verbatim from the visible text of that turn. Do not
  paraphrase, shorten with ellipses, or invent a quote. Keep it <=200 chars.
- `turns` is kept for compatibility; the verifier derives it from evidence.
- If a turn is truncated in the source, an unverifiable quote is marked
  `unverifiable_truncated`, not treated as a hallucination.

Category guidance:
- Use `outcome_mismatch` when the authoritative outcome check fails, times out,
  or finds the artifact missing while the agent claims success.
- Use `repeated_work` when the same validator failure is retried without a
  meaningful change, and `content_bug` for defects in the artifact itself.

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
    markers: list[str] | None = None,
) -> str:
    if "validator_runs" not in facts:
        annotate_validators(facts)
    ensure_hotspots(facts, markers=markers)
    trace = render_trace(
        facts,
        summaries,
        notable_only=True,
        markers=markers,
        include_hotspots=False,
        include_validators=False,
    )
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
    hotspots = hotspot_blocks(facts, markers=markers, max_chars=MAX_HOTSPOT_CHARS)
    if hotspots:
        sections.append("## HOTSPOTS (reasoning windows)\n" + hotspots)
    validators = render_validator_grid(
        (facts.get("aggregates") or {}).get("validator") or {},
        max_chars=MAX_VALIDATOR_CHARS,
    )
    if validators:
        sections.append("## VALIDATOR RUNS\n" + validators)
    outcome = outcome_block(facts)
    if outcome:
        sections.append("## OUTCOME CHECK\n" + outcome)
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
        evidence = []
        raw_evidence = item.get("evidence") or []
        if isinstance(raw_evidence, dict):
            raw_evidence = [raw_evidence]
        if isinstance(raw_evidence, str):
            raw_evidence = [{"turn": raw_evidence, "quote": "", "source": ""}]
        if isinstance(raw_evidence, list):
            for evidence_item in raw_evidence:
                if not isinstance(evidence_item, dict):
                    continue
                turn = str(evidence_item.get("turn") or evidence_item.get("turn_id") or "").strip()
                quote = " ".join(str(evidence_item.get("quote") or "").split())[:200]
                source = str(evidence_item.get("source") or "").strip().lower()
                if turn:
                    evidence.append({"turn": turn, "quote": quote, "source": source})
        # ``turns`` remains for compatibility; when evidence exists it is
        # derived from the union of evidence turns.
        if evidence:
            derived = []
            for evidence_item in evidence:
                if evidence_item["turn"] not in derived:
                    derived.append(evidence_item["turn"])
            turns = derived
        findings.append(
            {
                "id": str(item.get("id") or f"F{i + 1}"),
                "severity": str(item.get("severity") or "medium").lower(),
                "category": str(item.get("category") or "other").lower(),
                "turns": [str(t) for t in turns if str(t).strip()],
                "evidence": evidence,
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
    pass_number: int | str,
    analysis: dict[str, Any],
    llm: dict[str, Any],
) -> None:
    target = Path(path)
    stem = target.with_suffix("")
    partial = Path(f"{stem}.pass{pass_number}.json")
    write_json(partial, {"pass": pass_number, "analysis": analysis, "llm": llm})


def _model_id(model: Any) -> str:
    value = str(model or "").strip().lower()
    if "#" in value:
        value = value.split("#", 1)[0]
    if "/" in value:
        value = value.split("/", 1)[1]
    return value


def _session_model(facts: dict[str, Any]) -> str:
    model = (facts.get("meta") or {}).get("model") or {}
    if not isinstance(model, dict):
        return ""
    provider = str(model.get("provider") or "").strip()
    identifier = str(model.get("id") or model.get("model") or "").strip()
    if provider and identifier:
        return f"{provider}/{identifier}"
    return identifier


def is_self_analysis(model: str, facts: dict[str, Any]) -> bool:
    """True when the analysis model and the session model are the same id."""
    session_id = _model_id(_session_model(facts))
    return bool(session_id and _model_id(model) == session_id)


def _needs_evidence_repair(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    failed = []
    for finding in analysis.get("findings") or []:
        if not isinstance(finding, dict):
            continue
        if not finding.get("evidence"):
            failed.append(finding)
            continue
        if finding.get("verification") in ("unverified", "partial"):
            failed.append(finding)
    return failed


def _evidence_repair_prompt(prompt: str, analysis: dict[str, Any]) -> str:
    failed = _needs_evidence_repair(analysis)
    compact = json.dumps(failed, ensure_ascii=False, indent=2)[:12000]
    return (
        prompt
        + "\n\n## EVIDENCE VERIFICATION FAILED\n"
        + "The following findings either cite a turn that is not in the trace, "
        + "quote text that is not present verbatim, or have no evidence item:\n"
        + compact
        + "\n\nReturn only the full corrected JSON object. Keep the verified "
        + "findings unchanged. For each failed finding, either replace the "
        + "evidence with an exact quote (<=200 chars) copied from the visible "
        + "text of a real cited turn, or drop the finding. Do not invent a "
        + "quote or a turn ID."
    )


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
    allow_repair: bool = True,
    markers: list[str] | None = None,
    validator_pattern: str = DEFAULT_VALIDATOR_PATTERN,
    outcome: dict[str, Any] | None = None,
) -> dict[str, Any]:
    progress = progress or (lambda message: print(message, file=sys.stderr))
    if outcome is not None:
        from .outcome import apply_outcome

        apply_outcome(facts, outcome)
    # Recompute with the caller's pattern so a direct ``analyze`` run is not
    # stuck with whatever pattern produced an earlier facts file.
    annotate_validators(facts, pattern=validator_pattern)
    facts.pop("hotspots", None)
    ensure_hotspots(facts, markers=markers)
    client = make_client(model)
    skill_spec = load_skill_spec(skill_path)
    passes = []
    usage_rows = []
    index = turn_text_index(facts)
    self_analysis = is_self_analysis(model, facts)
    if self_analysis:
        progress(
            "  WARNING: analysis model equals session model "
            f"({_session_model(facts)}); correlated blind spots likely"
        )

    prompt = build_analysis_prompt(
        facts, summaries, skill_spec, allow_drills=True, markers=markers
    )
    last_prompt = prompt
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
    verify_analysis(analysis, facts, index)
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
            markers=markers,
        )
        last_prompt = prompt2
        progress(f"  analysis pass 2 (raw drill-down for {len(ids)} turns)")
        try:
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
        except LLMError as error:
            # The drill-down is optional; never throw away a verified pass 1
            # because the provider refused or timed out on pass 2.
            progress(f"  analysis pass 2 failed; keeping pass 1 ({error})")
        else:
            usage_rows.extend(used2)
            analysis = validate_analysis(parsed2)
            verify_analysis(analysis, facts, index)
            passes.append({"pass": 2, "analysis": analysis, "llm": used2[-1]})
            if partial_path:
                _write_partial(partial_path, 2, analysis, used2[-1])

    # At most one evidence-repair retry.  It is cheap next to losing an entire
    # analysis run because a model spliced a quote or invented a turn ID.
    if allow_repair and _needs_evidence_repair(analysis):
        failed = _needs_evidence_repair(analysis)
        progress(
            f"  evidence repair ({len(failed)} finding(s) failed verification)"
        )
        try:
            parsed_repair, used_repair = _call_json(
                client,
                model,
                ANALYSIS_SYSTEM,
                _evidence_repair_prompt(last_prompt, analysis),
                max_tokens=max_tokens,
                progress=progress,
                label="analysis-evidence-repair",
                effort=effort,
            )
            usage_rows.extend(used_repair)
            repaired = validate_analysis(parsed_repair)
            verify_analysis(repaired, facts, index)
            analysis = repaired
            passes.append(
                {
                    "pass": "evidence-repair",
                    "analysis": analysis,
                    "llm": used_repair[-1],
                }
            )
            if partial_path:
                _write_partial(partial_path, "evidence-repair", analysis, used_repair[-1])
        except LLMError as error:
            progress(f"  evidence repair failed; keeping the original analysis ({error})")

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
            "session_model": _session_model(facts),
            "session_model_detail": facts["meta"].get("model"),
            "self_analysis": self_analysis,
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

def _finding_lines(finding: dict[str, Any], *, badge: bool = True) -> list[str]:
    status = finding.get("verification")
    suffix = ""
    if badge and status and status != "legacy":
        suffix = f" `[{status}]`"
    lines = [
        f"### {finding['id']} — {finding['category']} ({finding['severity']}, "
        f"confidence {float(finding.get('confidence') or 0):.2f}){suffix}"
    ]
    if finding.get("turns"):
        lines.append("Turns: " + ", ".join(f"`{t}`" for t in finding["turns"]))
    lines.append("")
    lines.append(f"- **Observation:** {finding.get('observation') or '—'}")
    lines.append(f"- **Inference:** {finding.get('inference') or '—'}")
    evidence = finding.get("evidence") or []
    if evidence:
        lines.append("- **Evidence:**")
        for item in evidence:
            parts = [f"`{item.get('turn') or '?'}`"]
            if item.get("source"):
                parts.append(f"source={item['source']}")
            if item.get("status"):
                parts.append(f"status={item['status']}")
            quote = str(item.get("quote") or "")
            lines.append(
                "  - " + ", ".join(parts) + (f": \"{quote}\"" if quote else "")
            )
    lines.append("")
    return lines


def render_report(result: dict[str, Any], facts: dict[str, Any] | None = None) -> str:
    analysis = result["analysis"]
    meta = result.get("meta") or {}
    lines = ["# Session debug report", ""]
    lines.append(f"- Session: `{meta.get('session_id') or '?'}`")
    lines.append(f"- Source: `{meta.get('source') or '?'}`")
    lines.append(f"- Analyst: `{meta.get('model') or '?'}`")
    if meta.get("self_analysis"):
        lines.append(
            "> **Self-analysis:** analysis model equals session model; "
            "correlated blind spots likely."
        )
    if meta.get("degraded_source"):
        lines.append("- **Source degraded:** the export is truncated; confidence is capped.")
    if facts is not None and facts.get("outcome"):
        outcome = facts["outcome"]
        lines.append(
            f"- Outcome check: **{outcome.get('status') or '?'}**"
            + (
                f" (exit {outcome.get('exit_code')})"
                if outcome.get("exit_code") is not None
                else ""
            )
            + (f" — `{outcome.get('artifact')}`" if outcome.get("artifact") else "")
        )
    lines.append("")
    lines.append("## Verdict")
    lines.append("")
    lines.append(analysis.get("verdict") or "(no verdict)")
    lines.append("")
    lines.append(f"Confidence: {analysis.get('confidence', 0):.2f}")
    lines.append("")

    verification = analysis.get("verification") or {}
    show_verification = has_verification(analysis)
    lines.append("## Findings")
    lines.append("")
    if show_verification:
        total = int(verification.get("total") or 0)
        verified = int(verification.get("verified") or 0)
        lines.append(f"{verified} of {total} findings verified.")
        dropped = verification.get("dropped_turn_ids") or []
        if dropped:
            lines.append(
                "Dropped unknown turn IDs: "
                + ", ".join(f"`{turn}`" for turn in dropped)
            )
        lines.append("")
        main_findings = [
            finding
            for finding in analysis.get("findings") or []
            if finding.get("verification") != "unverified"
        ]
    else:
        main_findings = list(analysis.get("findings") or [])

    if not main_findings:
        lines.append("(none)")
    for finding in main_findings:
        lines.extend(_finding_lines(finding))

    unverified = [
        finding
        for finding in analysis.get("findings") or []
        if finding.get("verification") == "unverified"
    ]
    if show_verification and unverified:
        lines.append("## Unverified findings")
        lines.append("")
        lines.append(
            "These findings cite a missing turn or a quote that is absent from "
            "a complete turn. Confidence is capped at 0.30."
        )
        lines.append("")
        for finding in unverified:
            lines.extend(_finding_lines(finding, badge=False))

    lines.append("## Proposed skill changes")
    lines.append("")
    changes = list(analysis.get("skill_changes") or [])
    if show_verification:
        main_changes = [
            change
            for change in changes
            if change.get("verification") != "unverified"
        ]
    else:
        main_changes = changes
    if not main_changes:
        lines.append("(none)")
    for change in main_changes:
        lines.append(f"### `{change['file']}`")
        lines.append("")
        lines.append(f"- **Change:** {change.get('change') or '—'}")
        lines.append(f"- **Rationale:** {change.get('rationale') or '—'}")
        if change.get("evidence_turns"):
            lines.append("- **Evidence:** " + ", ".join(f"`{t}`" for t in change["evidence_turns"]))
        lines.append("")
    if show_verification:
        unverified_changes = [
            change for change in changes if change.get("verification") == "unverified"
        ]
        if unverified_changes:
            lines.append("### Unverified skill changes")
            lines.append("")
            for change in unverified_changes:
                lines.append(
                    f"- `{change['file']}`: {change.get('change') or '—'} "
                    "(no verifiable evidence turn)"
                )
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


def _keyword_condition(text: str, keywords: list[str], any_keywords: list[str]) -> bool:
    text = text.lower()
    if keywords and not all(keyword in text for keyword in keywords):
        return False
    if any_keywords and not any(keyword in text for keyword in any_keywords):
        return False
    return True


def _finding_text(finding: dict[str, Any]) -> str:
    return "\n".join(
        [
            str(finding.get("observation") or ""),
            str(finding.get("inference") or ""),
            str(finding.get("category") or ""),
        ]
    )


def _finding_turns(finding: dict[str, Any]) -> set[str]:
    turns = {str(turn) for turn in finding.get("turns") or [] if str(turn).strip()}
    for item in finding.get("evidence") or []:
        if isinstance(item, dict) and str(item.get("turn") or "").strip():
            turns.add(str(item["turn"]))
    return turns


def _change_text(change: dict[str, Any]) -> str:
    return "\n".join(
        [str(change.get("change") or ""), str(change.get("rationale") or "")]
    )


def _change_turns(change: dict[str, Any]) -> set[str]:
    return {
        str(turn)
        for turn in change.get("evidence_turns") or []
        if str(turn).strip()
    }


def validate_report(
    report: dict[str, Any],
    expected: dict[str, Any],
    *,
    match_mode: str = "finding",
) -> dict[str, Any]:
    """Cheap recall test: does the report surface each known fault?

    Expected format::

        {"faults": [
          {"id": "load-fallback", "description": "...",
           "keywords": ["skill", "fallback"], "turns": ["msg_..."]}
        ]}

    ``match_mode="finding"`` (the v1.1.0 default) requires one finding or skill
    change to contain the keyword condition *and* cite an expected turn.
    ``match_mode="legacy"`` reproduces v1.0.0, where the keyword could appear
    anywhere and any finding could supply the turn.
    """
    if match_mode not in ("finding", "legacy"):
        raise ValueError("match_mode must be 'finding' or 'legacy'")
    analysis = report.get("analysis") or report
    findings = [f for f in analysis.get("findings") or [] if isinstance(f, dict)]
    changes = [c for c in analysis.get("skill_changes") or [] if isinstance(c, dict)]

    entities: list[dict[str, Any]] = []
    for finding in findings:
        entities.append(
            {
                "kind": "finding",
                "id": str(finding.get("id") or "?"),
                "text": _finding_text(finding),
                "turns": _finding_turns(finding),
            }
        )
    for change in changes:
        entities.append(
            {
                "kind": "skill_change",
                "id": "change:" + str(change.get("file") or "?"),
                "text": _change_text(change),
                "turns": _change_turns(change),
            }
        )

    legacy_parts = [str(analysis.get("verdict") or "")]
    legacy_parts.extend(entity["text"] for entity in entities)
    legacy_parts.extend(
        " ".join(sorted(entity["turns"])) for entity in entities
    )
    haystack = "\n".join(legacy_parts)

    matches = []
    found = 0
    matched_finding_ids: set[str] = set()
    for fault in expected.get("faults") or []:
        keywords = [str(k).lower() for k in fault.get("keywords") or []]
        any_keywords = [str(k).lower() for k in fault.get("any_keywords") or []]
        wanted = {str(turn) for turn in fault.get("turns") or []}

        if match_mode == "legacy":
            keyword_hit = _keyword_condition(haystack, keywords, any_keywords)
            turn_hit = True
            if wanted:
                turn_hit = any(wanted & _finding_turns(finding) for finding in findings)
            hit = keyword_hit and turn_hit
            # In legacy mode the keyword may live anywhere (including the
            # verdict), so attribute the hit to every finding that supplied a
            # matching turn.  This keeps the old score and still reports which
            # entity carried the citation.
            matched_by = (
                [
                    str(finding.get("id") or "?")
                    for finding in findings
                    if not wanted or wanted & _finding_turns(finding)
                ]
                if hit
                else []
            )
        else:
            matched_by = []
            for entity in entities:
                if not _keyword_condition(entity["text"], keywords, any_keywords):
                    continue
                if wanted and not (wanted & entity["turns"]):
                    continue
                matched_by.append(entity["id"])
            hit = bool(matched_by)
            keyword_hit = any(
                _keyword_condition(entity["text"], keywords, any_keywords)
                for entity in entities
            )
            turn_hit = True if not wanted else any(
                wanted & entity["turns"] for entity in entities
            )

        if hit:
            found += 1
            matched_finding_ids.update(
                entity_id for entity_id in matched_by if not entity_id.startswith("change:")
            )
        matches.append(
            {
                "id": fault.get("id"),
                "description": fault.get("description"),
                "keywords": keywords,
                "any_keywords": any_keywords,
                "keyword_hit": keyword_hit,
                "turn_hit": turn_hit,
                "hit": hit,
                "matched_by": matched_by,
            }
        )

    total = len(matches)
    precision_proxy = (
        (len(matched_finding_ids) / len(findings)) if findings else None
    )
    return {
        "expected": total,
        "found": found,
        "recall": (found / total) if total else None,
        "precision_proxy": precision_proxy,
        "match_mode": match_mode,
        "matches": matches,
    }
