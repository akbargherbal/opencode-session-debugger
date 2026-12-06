from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skill" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from sd.analyze import (  # noqa: E402
    ANALYSIS_VERSION,
    analyze_facts,
    build_analysis_prompt,
    is_self_analysis,
    render_report,
    validate_analysis,
    validate_report,
)
from sd.core import _call_signature, extract_session, render_trace  # noqa: E402
from sd.evidence import (  # noqa: E402
    filter_anchors,
    norm,
    quote_in_turn,
    turn_text_index,
    verify_analysis,
)
from sd.hotspots import (  # noqa: E402
    annotate_hotspots,
    hotspot_blocks,
    windows,
)
from sd.outcome import (  # noqa: E402
    apply_outcome,
    load_config,
    outcome_block,
    resolve_artifact,
    run_outcome_check,
)
from sd.llm import LLMError  # noqa: E402
from sd.summarize import build_user_prompt  # noqa: E402
from sd.validators import render_validator_grid  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
SYNTHETIC = ROOT / "examples" / "synthetic_abc_session.json"
ARTIFACT = ROOT / "examples" / "artifacts" / "final.abc"
VALIDATOR = ROOT / "examples" / "abc-score-writer" / "scripts" / "validate.py"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class MeasurementIntegrityTests(unittest.TestCase):
    """Phase 1: W6, W7, W5."""

    @classmethod
    def setUpClass(cls):
        cls.expected = json.loads((ROOT / "examples" / "expected_faults.json").read_text())
        cls.vague = load_fixture("vague_report.json")

    def test_vague_report_is_zero_in_finding_mode(self):
        result = validate_report(self.vague, self.expected)
        self.assertEqual(result["found"], 0)
        self.assertEqual(result["expected"], 7)
        self.assertEqual(result["match_mode"], "finding")
        self.assertTrue(all(not match["hit"] for match in result["matches"]))

    def test_vague_report_is_seven_in_legacy_mode(self):
        result = validate_report(self.vague, self.expected, match_mode="legacy")
        self.assertEqual(result["found"], 7)
        self.assertEqual(result["recall"], 1.0)

    def test_match_reports_the_finding(self):
        result = validate_report(self.vague, self.expected, match_mode="legacy")
        self.assertTrue(any(match["matched_by"] for match in result["matches"]))
        self.assertIn("precision_proxy", result)

    def test_truncated_export_has_no_unknown_repeat(self):
        facts = extract_session(FIXTURES / "truncated_session.json")
        aggregates = facts["aggregates"]
        self.assertEqual(aggregates["tool_errors"], 0)
        self.assertEqual(aggregates["tool_errors_status"], "unknown_truncated")
        self.assertEqual(aggregates["tool_payloads_truncated"], 9)
        self.assertEqual(aggregates["repeated_unattributed"], 9)
        self.assertFalse(aggregates["repeated_tool_calls"])
        self.assertFalse(any("?()" in row["signature"] for row in aggregates["repeated_tool_calls"]))
        self.assertTrue(
            any("status_unverified" in turn["flags"] for turn in facts["turns"])
        )
        trace = render_trace(facts)
        self.assertIn("Tool errors: unknown (9 of 9 tool payloads truncated)", trace)
        self.assertNotIn("x9 ?()", trace)

    def test_signature_excludes_unknown_and_truncated(self):
        self.assertIsNone(_call_signature({"name": "?", "input": {}}))
        self.assertIsNone(_call_signature({"name": None, "input": {}}))
        self.assertIsNone(_call_signature({"name": "read", "truncated": True, "input": {"path": "x"}}))
        self.assertEqual(_call_signature({"name": "read", "input": {"path": "x"}}), "read(path=x)")

    def test_self_analysis_detection(self):
        facts = extract_session(SYNTHETIC)
        self.assertTrue(is_self_analysis("opencode/deepseek-v4.1-flash-free", facts))
        self.assertFalse(is_self_analysis("opencode/another-model", facts))

    def test_one_default_strong_model_definition(self):
        from sd import analyze, llm

        self.assertEqual(analyze.DEFAULT_STRONG_MODEL, llm.DEFAULT_STRONG_MODEL)

    def test_self_analysis_banner(self):
        result = {
            "meta": {
                "model": "opencode/deepseek-v4.1-flash-free",
                "session_model": "opencode/deepseek-v4.1-flash-free",
                "self_analysis": True,
            },
            "analysis": {
                "verdict": "v",
                "confidence": 0.5,
                "findings": [],
                "skill_changes": [],
            },
        }
        report = render_report(result)
        self.assertIn("Self-analysis", report)
        self.assertIn("correlated blind spots", report)


class EvidenceVerifierTests(unittest.TestCase):
    """Phase 2: W1."""

    @classmethod
    def setUpClass(cls):
        cls.facts = extract_session(SYNTHETIC)
        cls.index = turn_text_index(cls.facts)

    def test_fabricated_turn_and_quote(self):
        analysis = load_fixture("hallucinated_analysis.json")["analysis"]
        verify_analysis(analysis, self.facts, self.index)
        statuses = {finding["id"]: finding["verification"] for finding in analysis["findings"]}
        self.assertEqual(statuses["F1"], "unverified")
        self.assertEqual(statuses["F2"], "unverified")
        self.assertEqual(statuses["F3"], "verified")
        self.assertEqual(analysis["verification"]["dropped_turn_ids"], ["msg_does_not_exist"])
        self.assertEqual(analysis["findings"][0]["turns"], [])
        self.assertLessEqual(analysis["findings"][0]["confidence"], 0.3)

    def test_real_quote_with_whitespace_and_case(self):
        turn = self.index["msg_syn_0002"]
        self.assertTrue(
            quote_in_turn("Skill   not\nfound: abc-score-writer", turn, "tool_output")
        )
        self.assertTrue(quote_in_turn("SKILL NOT FOUND", turn))

    def test_norm_preserves_letters_and_diacritics(self):
        self.assertEqual(norm("  ＡＢＣ   ۱۲۳ "), "abc ۱۲۳")
        self.assertEqual(norm("مَرْحَبًا"), "مَرْحَبًا")

    def test_truncated_quote_is_unverifiable_not_failure(self):
        facts = extract_session(FIXTURES / "truncated_session.json")
        turn_id = facts["turns"][1]["id"]
        analysis = {
            "findings": [
                {
                    "id": "F1",
                    "turns": [turn_id],
                    "evidence": [
                        {
                            "turn": turn_id,
                            "quote": "this text is absent from the visible prefix",
                            "source": "reasoning",
                        }
                    ],
                    "confidence": 0.9,
                }
            ]
        }
        verify_analysis(analysis, facts)
        self.assertEqual(analysis["findings"][0]["verification"], "unverifiable_truncated")
        self.assertEqual(analysis["findings"][0]["confidence"], 0.9)

    def test_report_moves_unverified_findings(self):
        analysis = load_fixture("hallucinated_analysis.json")
        verify_analysis(analysis["analysis"], self.facts, self.index)
        report = render_report(analysis, self.facts)
        self.assertIn("1 of 3 findings verified.", report)
        self.assertIn("## Unverified findings", report)
        main = report.split("## Unverified findings")[0]
        self.assertIn("F3", main)
        self.assertNotIn("### F1", main)
        self.assertIn("`[verified]`", report)

    def test_legacy_analysis_renders_without_verification(self):
        result = {
            "meta": {},
            "analysis": {
                "verdict": "old format",
                "confidence": 0.5,
                "findings": [
                    {
                        "id": "F1",
                        "category": "other",
                        "severity": "low",
                        "turns": ["msg_syn_0002"],
                        "observation": "old observation",
                        "inference": "old inference",
                        "confidence": 0.5,
                    }
                ],
                "skill_changes": [],
            },
        }
        report = render_report(result)
        self.assertIn("old observation", report)
        self.assertNotIn("findings verified", report)
        self.assertNotIn("Unverified findings", report)

    def test_anchor_filtering(self):
        turn = self.index["msg_syn_0002"]
        anchors = filter_anchors(
            ["Skill not found: abc-score-writer", "This anchor is invented"], turn
        )
        self.assertEqual(anchors, ["Skill not found: abc-score-writer"])

    def test_failed_drill_pass_keeps_pass1(self):
        analysis = {
            "verdict": "skill load failed",
            "confidence": 0.7,
            "findings": [
                {
                    "id": "F1",
                    "severity": "high",
                    "category": "detour",
                    "turns": ["msg_syn_0002"],
                    "evidence": [
                        {
                            "turn": "msg_syn_0002",
                            "quote": "Skill not found: abc-score-writer",
                            "source": "tool_output",
                        }
                    ],
                    "observation": "The skill was not found.",
                    "inference": "The agent guessed instead of loading the skill.",
                    "confidence": 0.7,
                }
            ],
            "skill_changes": [],
            "drill_requests": [{"turn": "msg_syn_0003", "question": "what happened?"}],
        }
        used = {"usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        with mock.patch("sd.analyze.make_client", return_value=object()), mock.patch(
            "sd.analyze._call_json",
            side_effect=[(analysis, [used]), LLMError("free usage limit reached")],
        ):
            result = analyze_facts(
                extract_session(SYNTHETIC),
                {},
                skill_path="",
                drill=True,
                model="test/model",
                progress=lambda message: None,
            )
        self.assertEqual(len(result["passes"]), 1)
        self.assertEqual(result["analysis"]["findings"][0]["verification"], "verified")

    def test_analysis_version_and_evidence_derivation(self):
        self.assertNotEqual(ANALYSIS_VERSION, "2026-12-04.1")
        parsed = validate_analysis(
            {
                "findings": [
                    {
                        "id": "F1",
                        "evidence": [
                            {"turn": "msg_a", "quote": "a"},
                            {"turn": "msg_b", "quote": "b"},
                        ],
                    }
                ]
            }
        )
        self.assertEqual(parsed["findings"][0]["turns"], ["msg_a", "msg_b"])


class HotspotTests(unittest.TestCase):
    """Phase 3: W2."""

    @classmethod
    def setUpClass(cls):
        cls.facts = extract_session(FIXTURES / "long_reasoning_session.json")

    def test_pivot_is_in_hotspot_prompt_but_not_default_clip(self):
        turn = next(turn for turn in self.facts["turns"] if turn["id"] == "msg_long_hot")
        default_prompt = build_user_prompt(turn, user_request="x", skill_name="s")
        hotspot_prompt = build_user_prompt(
            turn, user_request="x", skill_name="s", hotspot=True
        )
        self.assertNotIn("rest ratio is wrong", default_prompt)
        self.assertIn("rest ratio is wrong", hotspot_prompt)
        self.assertIn("[window @", hotspot_prompt)

    def test_hotspot_ranking_and_metrics(self):
        self.assertEqual(self.facts["hotspots"][0]["turn_id"], "msg_long_hot")
        self.assertEqual(self.facts["hotspots"][0]["reasoning_tokens"], 6000)
        self.assertTrue(any("reasoning_tokens" in reason for reason in self.facts["hotspots"][0]["reasons"]))

    def test_non_hotspot_prompt_is_unchanged(self):
        turn = next(turn for turn in self.facts["turns"] if turn["id"] == "msg_long_normal")
        default_prompt = build_user_prompt(turn, user_request="x", skill_name="s")
        explicit_prompt = build_user_prompt(
            turn, user_request="x", skill_name="s", hotspot=False
        )
        self.assertEqual(default_prompt, explicit_prompt)
        self.assertNotIn("[window @", default_prompt)

    def test_window_cap(self):
        text = "wait " * 20_000
        out = windows(text, ["wait"], max_chars=3_500)
        self.assertLessEqual(len(out), 3_500)

    def test_window_unavailable_flag(self):
        facts = extract_session(FIXTURES / "long_reasoning_session.json")
        turn = next(turn for turn in facts["turns"] if turn["id"] == "msg_long_hot")
        turn["parts"] = [part for part in turn["parts"] if part.get("type") != "reasoning"]
        facts.pop("hotspots", None)
        hotspots = annotate_hotspots(facts)
        self.assertEqual(hotspots[0]["turn_id"], "msg_long_hot")
        self.assertTrue(hotspots[0].get("window_unavailable"))
        self.assertIn("window_unavailable", turn["flags"])

    def test_analysis_prompt_contains_hotspot_block(self):
        prompt = build_analysis_prompt(self.facts, {}, "spec")
        self.assertIn("## HOTSPOTS", prompt)
        self.assertIn("rest ratio is wrong", prompt)
        self.assertLessEqual(len(hotspot_blocks(self.facts)), 12_000)


class OutcomeTests(unittest.TestCase):
    """Phase 4: W3."""

    def test_exit_zero_and_exit_one(self):
        ok = run_outcome_check(
            ARTIFACT, f'{sys.executable} -c "print(\'ok\')"', timeout=10
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["exit_code"], 0)
        failed = run_outcome_check(
            ARTIFACT, f'{sys.executable} -c "import sys; sys.exit(7)"', timeout=10
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["exit_code"], 7)

    def test_timeout_and_missing_artifact(self):
        timeout = run_outcome_check(
            ARTIFACT,
            f'{sys.executable} -c "import time; time.sleep(2)"',
            timeout=1,
        )
        self.assertEqual(timeout["status"], "timeout")
        missing = run_outcome_check(
            ROOT / "does-not-exist.abc", f"{sys.executable} -c \"print(1)\""
        )
        self.assertEqual(missing["status"], "artifact_missing")

    def test_output_is_clipped(self):
        result = run_outcome_check(
            ARTIFACT,
            f'{sys.executable} -c "print(\'x\' * 12000)"',
            timeout=10,
        )
        self.assertLessEqual(len(result["stdout"]), 7_000)
        self.assertIn("[clipped", result["stdout"])

    def test_outcome_in_prompt_and_claim_flag(self):
        facts = extract_session(SYNTHETIC)
        outcome = run_outcome_check(
            ARTIFACT,
            f'{sys.executable} "{VALIDATOR}" --score {{artifact}}',
            timeout=10,
        )
        self.assertEqual(outcome["status"], "failed")
        apply_outcome(facts, outcome)
        final = facts["turns"][-1]
        self.assertIn("claim_vs_outcome", final["flags"])
        prompt = build_analysis_prompt(facts, {}, "spec")
        self.assertIn("OUTCOME CHECK (authoritative)", prompt)
        self.assertIn("OUTCOME CHECK", outcome_block(facts))
        trace = render_trace(facts)
        self.assertIn("Outcome check: **failed**", trace)

    def test_preset_runs(self):
        result = run_outcome_check(ARTIFACT, preset="abc-maqam", maqam="kurd", timeout=10)
        self.assertEqual(result["status"], "failed")
        self.assertIn(str(ARTIFACT), result["argv"])

    def test_auto_artifact_uses_last_write(self):
        facts = {
            "turns": [
                {
                    "tool_calls": [
                        {"name": "write", "input": {"filePath": "out/one.abc"}}
                    ]
                },
                {
                    "tool_calls": [
                        {"name": "edit", "input": {"path": "out/two.abc"}}
                    ]
                },
            ]
        }
        self.assertEqual(resolve_artifact("auto", facts), "out/two.abc")
        self.assertIsNone(resolve_artifact("auto", {"turns": []}))

    def test_successful_outcome_does_not_flag_final_turn(self):
        facts = extract_session(SYNTHETIC)
        apply_outcome(
            facts,
            {"status": "ok", "exit_code": 0, "artifact": "final.abc"},
        )
        self.assertNotIn("claim_vs_outcome", facts["turns"][-1]["flags"])


class ValidatorTests(unittest.TestCase):
    """Phase 5: W4."""

    @classmethod
    def setUpClass(cls):
        cls.facts = extract_session(FIXTURES / "validator_loop_session.json")
        cls.summary = cls.facts["aggregates"]["validator"]

    def test_five_run_classifications(self):
        self.assertEqual(self.summary["runs"], 5)
        self.assertEqual(self.summary["first_green_run"], "R4")
        rules = {rule["rule"]: rule for rule in self.summary["rules"]}
        self.assertEqual(rules["bar_duration"]["status"], "stuck")
        self.assertEqual(rules["bar_duration"]["stuck_runs"], ["R1", "R2", "R3"])
        self.assertEqual(rules["section_bars"]["status"], "fixed")
        self.assertEqual(rules["lyrics"]["status"], "regressed")
        self.assertEqual(rules["tempo"]["status"], "fixed")

    def test_exit_zero_with_fail_is_semantic_fail(self):
        self.assertTrue(self.summary["semantic_fail"])
        self.assertIn("R3", self.summary["semantic_fail_runs"])
        self.assertIn("R5", self.summary["semantic_fail_runs"])

    def test_turn_flags(self):
        flags = {turn["index"]: turn["flags"] for turn in self.facts["turns"]}
        self.assertIn("validator_stuck", flags[1])
        self.assertIn("validator_stuck", flags[3])
        self.assertNotIn("validator_stuck", flags[4])
        self.assertIn("validator_fail", flags[5])

    def test_legacy_text_parsing(self):
        facts = extract_session(FIXTURES / "validator_legacy_session.json")
        runs = facts["validator_runs"]
        self.assertEqual(runs[0]["parse_mode"], "heuristic")
        rules = {rule["rule"]: rule for rule in runs[0]["rules"]}
        self.assertFalse(rules["meter"]["pass"])
        self.assertTrue(rules["bars"]["pass"])

    def test_truncated_payload_is_unknown(self):
        facts = extract_session(FIXTURES / "validator_truncated_session.json")
        run = facts["validator_runs"][0]
        self.assertEqual(run["parse_mode"], "unknown")
        self.assertEqual(run["status"], "unknown")
        self.assertTrue(run["truncated"])
        self.assertEqual(facts["aggregates"]["validator"]["rules"], [])

    def test_grid_and_prompt(self):
        grid = render_validator_grid(self.summary)
        self.assertIn("## Validator loop", grid)
        self.assertIn("bar_duration", grid)
        prompt = build_analysis_prompt(self.facts, {}, "spec")
        self.assertIn("## VALIDATOR RUNS", prompt)
        self.assertIn("bar_duration", prompt)

    def test_no_validator_section_when_none(self):
        facts = extract_session(FIXTURES / "long_reasoning_session.json")
        self.assertEqual(facts["validator_runs"], [])
        self.assertNotIn("Validator loop", render_trace(facts))


class ReleaseTests(unittest.TestCase):
    """Phase 6: version, config and install packaging."""

    def test_version_is_1_1_0(self):
        self.assertEqual((ROOT / "VERSION").read_text().strip(), "1.1.0")

    def test_config_is_optional_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".session-debugger.json"
            self.assertEqual(load_config(path), {})
            path.write_text(
                json.dumps({"artifact": "out/final.abc", "check": "true"}),
                encoding="utf-8",
            )
            config = load_config(path)
            self.assertEqual(config["artifact"], "out/final.abc")
            self.assertEqual(config["check"], "true")
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(load_config(path), {})

    def test_install_copies_v110_modules_and_presets(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(
                ["bash", str(ROOT / "install.sh"), "--project", tmp],
                check=True,
                capture_output=True,
                text=True,
            )
            dest = Path(tmp) / ".opencode" / "skills" / "session-debugger"
            for name in ("evidence", "hotspots", "validators", "outcome"):
                self.assertTrue((dest / "scripts" / "sd" / f"{name}.py").is_file())
            self.assertTrue(
                (dest / "scripts" / "sd" / "presets" / "abc-maqam.json").is_file()
            )
            self.assertEqual(
                (dest / ".package-version").read_text().strip(),
                (ROOT / "VERSION").read_text().strip(),
            )


class GoldenTests(unittest.TestCase):
    """Phase 0: the v1.0.0 golden makes the W7 change visible."""

    def test_v100_truncated_golden_has_unknown_repeat(self):
        old = (ROOT / "tests" / "golden" / "v1.0.0" / "truncated.trace.md").read_text()
        self.assertIn("x9 ?()", old)
        self.assertNotIn("Tool errors: unknown", old)

    def test_v110_truncated_output_fixes_it(self):
        facts = extract_session(FIXTURES / "truncated_session.json")
        new = render_trace(facts)
        self.assertNotIn("x9 ?()", new)
        self.assertIn("Tool errors: unknown", new)


if __name__ == "__main__":
    unittest.main()
