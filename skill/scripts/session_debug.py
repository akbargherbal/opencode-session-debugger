#!/usr/bin/env python3
"""Session debugger CLI.

Typical workflow::

    # deterministic facts + cheap summaries + merged trace
    python session_debug.py prepare session.json --skill-name abc-score-writer

    # inspect / verify a specific turn
    python session_debug.py drill session.json msg_abc123

    # optional fully automated high-end pass (two calls max)
    python session_debug.py analyze out/session.facts.json \
        out/session.summaries.json --skill-md ../abc-score-writer/SKILL.md --drill

    # recall test against known faults
    python session_debug.py validate out/session.report.json expected.json

Extract, merge, drill, compare and report are deterministic. Only summarize
and analyze call an LLM.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

# Make ``sd`` importable when this file is executed directly.
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from sd.analyze import (  # noqa: E402
    analyze_facts,
    drill_evidence,
    load_skill_spec,
    render_report,
    validate_report,
)
from sd.core import (  # noqa: E402
    extract_session,
    facts_jsonl,
    load_json,
    render_trace,
    write_json,
)
from sd.hotspots import load_markers  # noqa: E402
from sd.outcome import apply_outcome, load_config, run_outcome_check  # noqa: E402
from sd.summarize import summarize_facts  # noqa: E402
from sd.llm import DEFAULT_CHEAP_MODEL, DEFAULT_STRONG_MODEL  # noqa: E402
from sd.models import (  # noqa: E402
    ModelResolutionError,
    catalog_providers,
    excluded_providers,
    fetch_catalog,
    filter_models,
    format_catalog,
    parse_spec,
    resolve_model,
)
from sd.validators import DEFAULT_VALIDATOR_PATTERN  # noqa: E402


def _strip_raw(facts: dict[str, Any]) -> dict[str, Any]:
    clean = dict(facts)
    clean["turns"] = []
    for turn in facts["turns"]:
        row = dict(turn)
        row.pop("raw", None)
        clean["turns"].append(row)
    return clean


def _stem(path: str | Path) -> str:
    return Path(path).stem


def _load_summaries(path: str | None) -> dict[str, dict[str, Any]]:
    if not path:
        return {}
    data = load_json(path)
    return data.get("summaries", data) if isinstance(data, dict) else {}


def _markers(args: argparse.Namespace) -> list[str] | None:
    path = getattr(args, "markers_file", None)
    return load_markers(path) if path else None


def _outcome_from_args(args: argparse.Namespace, facts: dict[str, Any]) -> dict[str, Any] | None:
    """Run a user-supplied artifact check, with optional config defaults."""
    config = load_config(getattr(args, "config", None))
    artifact = getattr(args, "artifact", None) or config.get("artifact")
    command = getattr(args, "check", None) or config.get("check")
    preset = getattr(args, "check_preset", None) or config.get("check_preset")
    maqam = getattr(args, "maqam", None) or config.get("maqam")
    timeout = getattr(args, "check_timeout", None) or config.get("check_timeout") or 60
    cwd = getattr(args, "check_cwd", None) or config.get("check_cwd")
    if not artifact and not command and not preset:
        return None
    return run_outcome_check(
        artifact,
        command,
        timeout=int(timeout),
        cwd=cwd,
        preset=preset,
        maqam=maqam,
        facts=facts,
    )


def cmd_extract(args: argparse.Namespace) -> int:
    facts = extract_session(
        args.session,
        validator_pattern=getattr(args, "validator_pattern", DEFAULT_VALIDATOR_PATTERN),
        markers=_markers(args),
    )
    outcome = _outcome_from_args(args, facts)
    apply_outcome(facts, outcome)
    if args.out:
        write_json(args.out, _strip_raw(facts))
    meta = facts["meta"]
    totals = facts["totals"]
    print(f"session: {meta['session_id']}  ({meta['format']})")
    print(
        f"turns: {meta['assistant_turns']}  messages: {meta['message_count']}  "
        f"wall: {meta['wall_ms']} ms  outcome: {meta.get('outcome')}"
    )
    print(
        f"tokens: total {totals['total']:,} | input {totals['input']:,} | "
        f"cache {totals['cache_read']:,} | output {totals['output']:,} | "
        f"reasoning {totals['reasoning']:,}"
    )
    if meta.get("degraded"):
        print("WARNING: " + " ".join(meta.get("notes", [])), file=sys.stderr)
    if args.out:
        print(f"wrote {args.out}")
    return 0


def _config(args: argparse.Namespace) -> dict[str, Any]:
    return load_config(getattr(args, "config", None))


def _validation_disabled(args: argparse.Namespace) -> bool:
    if getattr(args, "no_validate_models", False):
        return True
    value = os.environ.get("SESSION_DEBUGGER_VALIDATE_MODELS", "1").strip().lower()
    return value in {"0", "false", "no", "off"}


def _resolve_tier(args: argparse.Namespace, tier: str, default: str) -> str:
    """Resolve CLI flag → config → default and validate against the catalog."""
    config = _config(args)
    spec: Any = getattr(args, "model", None)
    if spec is None:
        models_config = config.get("models")
        if isinstance(models_config, dict):
            spec = models_config.get(tier)
    try:
        spec = parse_spec(spec if spec is not None else default, label=f"{tier} model")
    except ModelResolutionError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2)

    if _validation_disabled(args):
        return spec

    models = fetch_catalog()
    if not models:
        print(
            "note: OpenCode model catalog unavailable; skipping model validation",
            file=sys.stderr,
        )
        return spec
    try:
        model = resolve_model(
            spec,
            models,
            excluded=excluded_providers(config),
            label=f"{tier} model",
        )
    except ModelResolutionError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2)
    return model.spec


def cmd_models(args: argparse.Namespace) -> int:
    config = _config(args)
    excluded = excluded_providers(config)
    models = fetch_catalog(refresh=args.refresh)
    if not models:
        print(
            "error: could not read the OpenCode model catalog. Is `opencode` installed "
            "and its background service running?",
            file=sys.stderr,
        )
        return 2

    if args.check:
        try:
            model = resolve_model(
                args.check, models, excluded=excluded, label="model"
            )
        except ModelResolutionError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        price = "free" if model.is_free else "paid"
        print(f"ok: {model.spec} ({price}) — {model.name}")
        return 0

    rows = filter_models(
        models,
        excluded=excluded,
        free_only=args.free,
        provider=args.provider,
    )
    if args.json:
        print(json.dumps([model.as_dict() for model in rows], indent=2))
        return 0
    if not rows:
        print("no matching models", file=sys.stderr)
        return 1
    print(format_catalog(rows), flush=True)
    summary = f"{len(rows)} models, providers: {', '.join(catalog_providers(rows))}"
    if excluded:
        summary += f"; excluded: {', '.join(sorted(excluded))}"
    print(summary, file=sys.stderr)
    return 0


def cmd_summarize(args: argparse.Namespace) -> int:
    args.model = _resolve_tier(args, "cheap", DEFAULT_CHEAP_MODEL)
    facts = load_json(args.facts)
    meta = facts.get("meta") or {}
    skill_name = args.skill_name or meta.get("skill_name") or ""
    print(
        f"summarizing {meta.get('assistant_turns', len(facts.get('turns', [])))} turns "
        f"with {args.model} (jobs={args.jobs})",
        file=sys.stderr,
    )
    if meta.get("degraded") and not args.allow_degraded:
        print(
            "REFUSING: source is truncated, so summaries would describe only the visible "
            "prefixes. Pass --allow-degraded to override, or use a full export.",
            file=sys.stderr,
        )
        return 2
    result = summarize_facts(
        facts,
        model=args.model,
        skill_name=skill_name,
        cache_dir=args.cache_dir,
        jobs=args.jobs,
        limit=args.limit,
        only=args.only,
        max_chars=args.max_chars,
        max_tokens=args.max_tokens,
        use_cache=not args.no_cache,
        markers=_markers(args),
    )
    write_json(args.out, result)
    usage = result["usage"]
    print(
        f"summarized {result['meta']['turns_summarized']} turns; "
        f"calls={usage['calls']} cache_hits={usage['cache_hits']} "
        f"prompt={usage['prompt_tokens']:,} completion={usage['completion_tokens']:,} "
        f"reasoning={usage['reasoning_tokens']:,}",
        file=sys.stderr,
    )
    if result.get("errors"):
        print(f"errors: {json.dumps(result['errors'], indent=2)}", file=sys.stderr)
        return 2
    print(f"wrote {args.out}")
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    facts = load_json(args.facts)
    summaries = _load_summaries(args.summaries)
    trace = render_trace(facts, summaries, markers=_markers(args))
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(trace, encoding="utf-8")
    if args.jsonl:
        Path(args.jsonl).write_text(facts_jsonl(facts, summaries), encoding="utf-8")
    print(f"wrote {args.out}" + (f" and {args.jsonl}" if args.jsonl else ""))
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    facts = extract_session(
        args.session,
        validator_pattern=getattr(args, "validator_pattern", DEFAULT_VALIDATOR_PATTERN),
        markers=_markers(args),
    )
    outcome = _outcome_from_args(args, facts)
    apply_outcome(facts, outcome)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = args.name or _stem(args.session)
    facts_path = out_dir / f"{stem}.facts.json"
    trace_path = out_dir / f"{stem}.trace.md"
    jsonl_path = out_dir / f"{stem}.trace.jsonl"
    summaries_path = out_dir / f"{stem}.summaries.json"

    clean = _strip_raw(facts)
    write_json(facts_path, clean)

    summaries: dict[str, dict[str, Any]] = {}
    if not args.no_summaries:
        args.model = _resolve_tier(args, "cheap", DEFAULT_CHEAP_MODEL)
        meta = clean.get("meta") or {}
        skill_name = args.skill_name or meta.get("skill_name") or ""
        if meta.get("degraded") and not args.allow_degraded:
            print(
                "WARNING: source is truncated; running summaries anyway would produce "
                "low-confidence output. Pass --allow-degraded to do it, or use a full export.",
                file=sys.stderr,
            )
            print("Continuing with deterministic trace only.", file=sys.stderr)
        else:
            result = summarize_facts(
                clean,
                model=args.model,
                skill_name=skill_name,
                cache_dir=args.cache_dir,
                jobs=args.jobs,
                limit=args.limit,
                max_chars=args.max_chars,
                use_cache=not args.no_cache,
                markers=_markers(args),
            )
            summaries = result["summaries"]
            write_json(summaries_path, result)

    trace_path.write_text(
        render_trace(clean, summaries, markers=_markers(args)),
        encoding="utf-8",
    )
    jsonl_path.write_text(facts_jsonl(clean, summaries), encoding="utf-8")
    print(f"session: {clean['meta']['session_id']}")
    print(f"turns: {clean['meta']['assistant_turns']}")
    print(f"wrote {facts_path}")
    print(f"wrote {trace_path}")
    print(f"wrote {jsonl_path}")
    if summaries:
        print(f"wrote {summaries_path}")
    return 0


def cmd_drill(args: argparse.Namespace) -> int:
    facts = extract_session(args.session)
    wanted = set(args.turns)
    found = False
    for turn in facts["turns"]:
        if turn["id"] not in wanted and str(turn["index"]) not in wanted:
            continue
        found = True
        from sd.analyze import _raw_turn_text

        print(f"### T{turn['index']:02d} {turn['id']}")
        print(
            f"finish={turn.get('finish')} duration_ms={turn.get('duration_ms')} "
            f"context={turn.get('context_tokens')} flags={turn.get('flags')}"
        )
        print(f"visible_chars={turn.get('visible_chars')}/{turn.get('original_chars')}")
        print("")
        print(_raw_turn_text(turn, args.chars))
        print("")
    if not found:
        print(f"no matching turns: {args.turns}", file=sys.stderr)
        return 1
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    args.model = _resolve_tier(args, "strong", DEFAULT_STRONG_MODEL)
    facts = load_json(args.facts)
    summaries = _load_summaries(args.summaries)
    outcome = _outcome_from_args(args, facts)
    if outcome is not None:
        apply_outcome(facts, outcome)
    result = analyze_facts(
        facts,
        summaries,
        skill_path=args.skill_md,
        model=args.model,
        drill=args.drill,
        max_tokens=args.max_tokens,
        partial_path=args.out,
        effort=args.effort,
        allow_repair=not getattr(args, "no_repair", False),
        markers=_markers(args),
        validator_pattern=getattr(
            args, "validator_pattern", DEFAULT_VALIDATOR_PATTERN
        ),
        outcome=outcome,
    )
    write_json(args.out, result)
    report_md = Path(args.out).with_suffix(".md")
    report_md.write_text(render_report(result, facts), encoding="utf-8")
    usage = result["usage"]
    print(
        f"analysis: {len(result['analysis']['findings'])} findings, "
        f"{len(result['analysis']['skill_changes'])} skill changes; "
        f"passes={usage['calls']} prompt={usage['prompt_tokens']:,} "
        f"completion={usage['completion_tokens']:,}",
        file=sys.stderr,
    )
    print(f"wrote {args.out}")
    print(f"wrote {report_md}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    result = load_json(args.analysis)
    facts = load_json(args.facts) if args.facts else None
    text = render_report(result, facts)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(text, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


def _compare_table(facts_a: dict[str, Any], facts_b: dict[str, Any], name_a: str, name_b: str) -> str:
    def metric(facts: dict[str, Any], key: str) -> Any:
        if key in ("wall_ms", "assistant_turns", "message_count"):
            return facts["meta"].get(key)
        return facts["totals"].get(key)

    keys = [
        ("assistant_turns", "assistant turns"),
        ("message_count", "messages"),
        ("wall_ms", "wall ms"),
        ("total", "total tokens"),
        ("input", "input tokens"),
        ("cache_read", "cache-read tokens"),
        ("output", "output tokens"),
        ("reasoning", "reasoning tokens"),
    ]
    lines = [
        f"| metric | {name_a} | {name_b} | delta |",
        "|---|---:|---:|---:|",
    ]
    for key, label in keys:
        a, b = metric(facts_a, key), metric(facts_b, key)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            delta = b - a
            delta_text = f"{delta:+,}"
            if a and key in ("total", "input", "cache_read", "output", "reasoning", "wall_ms"):
                delta_text += f" ({(delta / a):+.1%})"
        else:
            delta_text = ""
        lines.append(f"| {label} | {a} | {b} | {delta_text} |")
    return "\n".join(lines)


def cmd_compare(args: argparse.Namespace) -> int:
    facts_a = load_json(args.facts_a)
    facts_b = load_json(args.facts_b)
    name_a = args.name_a or facts_a["meta"]["session_id"]
    name_b = args.name_b or facts_b["meta"]["session_id"]
    lines = [
        "# Session comparison",
        "",
        f"- A: `{name_a}` — {facts_a['meta'].get('user_request') or ''}",
        f"- B: `{name_b}` — {facts_b['meta'].get('user_request') or ''}",
        "",
        "## Session metrics",
        "",
        _compare_table(facts_a, facts_b, name_a, name_b),
        "",
        "## Per-turn context / output / finish",
        "",
        f"| # | {name_a} ctx | {name_a} out | {name_a} finish | {name_b} ctx | {name_b} out | {name_b} finish |",
        "|---:|---:|---:|---|---:|---:|---|",
    ]
    turns_a = facts_a["turns"]
    turns_b = facts_b["turns"]
    for i in range(max(len(turns_a), len(turns_b))):
        a = turns_a[i] if i < len(turns_a) else None
        b = turns_b[i] if i < len(turns_b) else None
        lines.append(
            "| {i} | {actx} | {aout} | {afin} | {bctx} | {bout} | {bfin} |".format(
                i=i + 1,
                actx=a["context_tokens"] if a else "",
                aout=a["tokens"]["output"] if a else "",
                afin=a.get("finish") if a else "",
                bctx=b["context_tokens"] if b else "",
                bout=b["tokens"]["output"] if b else "",
                bfin=b.get("finish") if b else "",
            )
        )
    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    report = load_json(args.report)
    expected = load_json(args.expected)
    result = validate_report(report, expected, match_mode=args.match_mode)
    print(json.dumps(result, indent=2))
    recall = result.get("recall")
    if recall is None:
        return 0
    return 0 if recall >= args.min_recall else 1


def cmd_demo(args: argparse.Namespace) -> int:
    root = SCRIPT_DIR.parents[3]
    sessions = [root / "truncated_chat_01.json", root / "truncated_chat_02.json"]
    missing = [str(p) for p in sessions if not p.exists()]
    if missing:
        print(f"demo files not found: {missing}", file=sys.stderr)
        return 1
    out = Path(args.out_dir)
    for session in sessions:
        facts = _strip_raw(extract_session(session))
        write_json(out / f"{session.stem}.facts.json", facts)
        (out / f"{session.stem}.trace.md").write_text(render_trace(facts), encoding="utf-8")
        (out / f"{session.stem}.trace.jsonl").write_text(facts_jsonl(facts), encoding="utf-8")
        print(f"wrote {out / (session.stem + '.trace.md')}")
    facts_a = load_json(out / f"{sessions[0].stem}.facts.json")
    facts_b = load_json(out / f"{sessions[1].stem}.facts.json")
    compare = _compare_table(
        facts_a, facts_b, sessions[0].stem, sessions[1].stem
    )
    (out / "comparison.md").write_text(
        "# Session comparison\n\n" + compare + "\n", encoding="utf-8"
    )
    print(f"wrote {out / 'comparison.md'}")
    return 0


def _add_outcome_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--artifact", help="final artifact to check, or 'auto'")
    parser.add_argument("--check", help="checker command; use {artifact} as the path")
    parser.add_argument("--check-timeout", type=int, default=None)
    parser.add_argument("--check-cwd")
    parser.add_argument("--check-preset")
    parser.add_argument("--maqam")
    parser.add_argument("--config", help="path to .session-debugger.json")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Debug an AI agent session by merging deterministic facts with cheap per-turn summaries."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("extract", help="extract deterministic facts (no LLM)")
    p.add_argument("session")
    p.add_argument("-o", "--out")
    p.add_argument("--validator-pattern", default=DEFAULT_VALIDATOR_PATTERN)
    p.add_argument("--markers-file")
    _add_outcome_args(p)
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("summarize", help="summarize each turn with the cheap model")
    p.add_argument("facts")
    p.add_argument("-o", "--out", required=True)
    p.add_argument(
        "--model",
        default=None,
        help=f"cheap-tier model id (default: models.cheap in config, then {DEFAULT_CHEAP_MODEL})",
    )
    p.add_argument("--config", help="path to .session-debugger.json")
    p.add_argument(
        "--no-validate-models",
        action="store_true",
        help="skip validation against the OpenCode model catalog",
    )
    p.add_argument("--skill-name", default="")
    p.add_argument("--jobs", type=int, default=6)
    p.add_argument("--limit", type=int)
    p.add_argument("--only", nargs="*")
    p.add_argument("--max-chars", type=int, default=7000)
    p.add_argument("--max-tokens", type=int, default=700)
    p.add_argument("--cache-dir")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--allow-degraded", action="store_true")
    p.add_argument("--markers-file")
    p.set_defaults(func=cmd_summarize)

    p = sub.add_parser("merge", help="merge facts and summaries into a trace")
    p.add_argument("facts")
    p.add_argument("summaries", nargs="?")
    p.add_argument("-o", "--out", required=True)
    p.add_argument("--jsonl")
    p.add_argument("--markers-file")
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser("prepare", help="extract + summarize + merge in one step")
    p.add_argument("session")
    p.add_argument("--out-dir", default="out")
    p.add_argument("--name")
    p.add_argument(
        "--model",
        default=None,
        help=f"cheap-tier model id (default: models.cheap in config, then {DEFAULT_CHEAP_MODEL})",
    )
    p.add_argument(
        "--no-validate-models",
        action="store_true",
        help="skip validation against the OpenCode model catalog",
    )
    p.add_argument("--skill-name", default="")
    p.add_argument("--jobs", type=int, default=6)
    p.add_argument("--limit", type=int)
    p.add_argument("--max-chars", type=int, default=7000)
    p.add_argument("--cache-dir")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--no-summaries", action="store_true")
    p.add_argument("--allow-degraded", action="store_true")
    p.add_argument("--validator-pattern", default=DEFAULT_VALIDATOR_PATTERN)
    p.add_argument("--markers-file")
    _add_outcome_args(p)
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("drill", help="print raw turn content for selected turns")
    p.add_argument("session")
    p.add_argument("turns", nargs="+", help="turn IDs or 1-based indexes")
    p.add_argument("--chars", type=int, default=9000)
    p.set_defaults(func=cmd_drill)

    p = sub.add_parser("analyze", help="optional high-end analysis (single shot + capped drill)")
    p.add_argument("facts")
    p.add_argument("summaries", nargs="?")
    p.add_argument("-o", "--out", default="out/analysis.json")
    p.add_argument("--skill-md")
    p.add_argument(
        "--model",
        default=None,
        help=f"strong-tier model id (default: models.strong in config, then {DEFAULT_STRONG_MODEL})",
    )
    p.add_argument(
        "--no-validate-models",
        action="store_true",
        help="skip validation against the OpenCode model catalog",
    )
    p.add_argument("--drill", action="store_true")
    p.add_argument("--max-tokens", type=int, default=8000)
    p.add_argument("--effort", choices=["low", "high", "max"], default=None)
    p.add_argument("--no-repair", action="store_true", help="disable the evidence-repair retry")
    p.add_argument("--markers-file")
    p.add_argument("--validator-pattern", default=DEFAULT_VALIDATOR_PATTERN)
    _add_outcome_args(p)
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser(
        "models", help="list and validate the models OpenCode can actually use"
    )
    p.add_argument("--config", help="path to .session-debugger.json")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--free", action="store_true", help="only zero-cost models")
    p.add_argument("--provider", help="only this provider")
    p.add_argument("--check", metavar="MODEL", help="validate one model id")
    p.add_argument("--refresh", action="store_true", help="ignore the cached catalog")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("report", help="render a report from an analysis JSON")
    p.add_argument("analysis")
    p.add_argument("--facts")
    p.add_argument("-o", "--out", default="out/report.md")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("compare", help="compare two extracted sessions")
    p.add_argument("facts_a")
    p.add_argument("facts_b")
    p.add_argument("--name-a")
    p.add_argument("--name-b")
    p.add_argument("-o", "--out")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("validate", help="recall test against known faults")
    p.add_argument("report")
    p.add_argument("expected")
    p.add_argument("--min-recall", type=float, default=0.0)
    p.add_argument(
        "--match-mode",
        choices=["finding", "legacy"],
        default="finding",
        help="strict same-finding match (default) or v1.0.0 legacy recall",
    )
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("demo", help="run the deterministic layer on the two sample sessions")
    p.add_argument("--out-dir", default="out")
    p.set_defaults(func=cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
