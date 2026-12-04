from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skill" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from sd.analyze import validate_report  # noqa: E402
from sd.core import extract_session, facts_jsonl, render_trace  # noqa: E402
from sd.summarize import build_user_prompt, validate_summary  # noqa: E402


class SyntheticSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = ROOT / "examples" / "synthetic_abc_session.json"
        cls.facts = extract_session(cls.path)

    def test_turn_count_and_health(self):
        self.assertEqual(self.facts["meta"]["assistant_turns"], 17)
        self.assertEqual(self.facts["meta"]["message_count"], 19)
        self.assertFalse(self.facts["meta"]["degraded"])
        self.assertIn("abc score", self.facts["meta"]["user_request"].lower())

    def test_token_totals(self):
        totals = self.facts["totals"]
        self.assertGreater(totals["input"], 0)
        self.assertGreater(totals["cache_read"], 0)
        self.assertGreater(totals["output"], 0)
        self.assertEqual(
            totals["total"],
            totals["input"] + totals["cache_read"] + totals["output"] + totals["reasoning"],
        )

    def test_tool_names_and_errors(self):
        turn = self.facts["turns"][7]  # T08, the compose turn
        self.assertEqual(turn["id"], "msg_syn_0009")
        self.assertEqual(turn["tool_calls"][0]["name"], "bash")
        self.assertEqual(turn["tool_calls"][0]["status"], "completed")

        abc2midi = self.facts["turns"][9]  # T10
        self.assertEqual(abc2midi["tool_calls"][0]["name"], "bash")
        self.assertEqual(abc2midi["tool_calls"][0]["status"], "error")
        self.assertIn("tool_error", abc2midi["flags"])

    def test_repeated_tool_calls_are_detected(self):
        repeated = self.facts["aggregates"]["repeated_tool_calls"]
        signatures = " ".join(row["signature"] for row in repeated)
        self.assertIn("03_lyrics_and_style.txt", signatures)
        repeated_turns = [t["id"] for t in self.facts["turns"] if "repeated_call" in t["flags"]]
        self.assertIn("msg_syn_0008", repeated_turns)
        self.assertNotIn("msg_syn_0006", repeated_turns)

    def test_final_turn_is_stop(self):
        self.assertEqual(self.facts["turns"][-1]["finish"], "stop")
        self.assertEqual(self.facts["turns"][-1]["id"], "msg_syn_0018")

    def test_render_includes_every_turn(self):
        trace = render_trace(self.facts)
        for turn in self.facts["turns"]:
            self.assertIn(turn["id"], trace)
        self.assertIn("## Aggregates", trace)

    def test_jsonl_has_one_row_per_turn(self):
        rows = [json.loads(line) for line in facts_jsonl(self.facts).splitlines() if line]
        self.assertEqual(len(rows), 17)
        self.assertEqual(rows[0]["index"], 1)


class NativeFormatTests(unittest.TestCase):
    def test_info_parts_shape(self):
        data = {
            "id": "ses_native",
            "messages": [
                {
                    "info": {"id": "msg_u", "role": "user", "time": {"created": 1000}},
                    "parts": [{"type": "text", "text": "do the thing"}],
                },
                {
                    "info": {
                        "id": "msg_a",
                        "role": "assistant",
                        "time": {"created": 2000, "completed": 2500},
                        "tokens": {
                            "input": 100,
                            "output": 20,
                            "reasoning": 10,
                            "cache": {"read": 300, "write": 0},
                        },
                        "finish": "stop",
                        "modelID": "m",
                        "providerID": "p",
                    },
                    "parts": [
                        {"type": "reasoning", "text": "thinking"},
                        {
                            "type": "tool",
                            "tool": "bash",
                            "callID": "call_1",
                            "state": {
                                "status": "completed",
                                "input": {"command": "ls"},
                                "output": "a.txt",
                            },
                        },
                    ],
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "native.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            facts = extract_session(path)
        self.assertEqual(facts["meta"]["format"], "native")
        self.assertEqual(facts["meta"]["assistant_turns"], 1)
        turn = facts["turns"][0]
        self.assertEqual(turn["duration_ms"], 500)
        self.assertEqual(turn["tool_calls"][0]["name"], "bash")
        self.assertEqual(turn["context_tokens"], 400)


class SummaryValidationTests(unittest.TestCase):
    def test_bad_enums_become_unknown(self):
        summary = validate_summary(
            {
                "intent": "x",
                "mismatch": "catastrophe",
                "verification": "probably",
                "anchors": ["a" * 500, "", "b"],
            }
        )
        self.assertEqual(summary["mismatch"], "unknown")
        self.assertEqual(summary["verification"], "unknown")
        self.assertEqual(len(summary["anchors"]), 2)
        self.assertLessEqual(len(summary["anchors"][0]), 160)

    def test_missing_fields_become_placeholders(self):
        summary = validate_summary({})
        self.assertEqual(summary["observed"], "none")
        self.assertEqual(summary["expected"], "unknown")

    def test_prompt_carries_deterministic_flags(self):
        facts = extract_session(ROOT / "examples" / "synthetic_abc_session.json")
        turn = next(t for t in facts["turns"] if t["id"] == "msg_syn_0008")
        prompt = build_user_prompt(
            turn, user_request="x", skill_name="abc-score-writer"
        )
        self.assertIn("repeated_call", prompt)
        self.assertIn('"status": "ok"', prompt)


class ClientDispatchTests(unittest.TestCase):
    def test_opencode_models_need_no_key(self):
        from sd.llm import OpenCodeClient, make_client

        with mock.patch.dict(os.environ, {}, clear=True):
            client = make_client("opencode/flint-40b-free")
        self.assertIsInstance(client, OpenCodeClient)

    def test_deepseek_models_need_key(self):
        from sd.llm import LLMError, make_client

        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(LLMError):
                make_client("deepseek-flash")

    def test_parse_opencode_stream(self):
        from sd.llm import _parse_opencode_stream

        stream = (
            '{"type":"step_start","part":{"type":"step-start"}}\n'
            '{"type":"text","part":{"type":"text","text":"{\\"ok\\": true}"}}\n'
            '{"type":"step_finish","part":{"reason":"stop",'
            '"tokens":{"input":10,"output":2,"reasoning":0,'
            '"cache":{"read":0,"write":0}}}}'
        )
        result = _parse_opencode_stream(stream, "opencode/x", 0.0)
        self.assertEqual(result.text, '{"ok": true}')
        self.assertEqual(result.usage["prompt_tokens"], 10)
        self.assertEqual(result.usage["completion_tokens"], 2)


class RecallValidationTests(unittest.TestCase):
    def test_matching_fault_cites_turn(self):
        report = {
            "analysis": {
                "verdict": "The skill was not found and the agent fell back.",
                "findings": [
                    {
                        "id": "F1",
                        "category": "detour",
                        "turns": ["msg_syn_0002"],
                        "observation": "skill not found",
                        "inference": "fallback",
                    }
                ],
                "skill_changes": [],
            }
        }
        expected = {
            "faults": [
                {
                    "id": "skill-load",
                    "any_keywords": ["skill not found", "fallback"],
                    "turns": ["msg_syn_0002"],
                }
            ]
        }
        result = validate_report(report, expected)
        self.assertEqual(result["found"], 1)
        self.assertEqual(result["recall"], 1.0)

    def test_wrong_turn_does_not_match(self):
        report = {
            "analysis": {
                "verdict": "skill not found",
                "findings": [
                    {"id": "F1", "turns": ["msg_other"], "observation": "skill not found"}
                ],
            }
        }
        expected = {
            "faults": [
                {"id": "skill-load", "any_keywords": ["skill not found"], "turns": ["msg_syn_0002"]}
            ]
        }
        result = validate_report(report, expected)
        self.assertEqual(result["found"], 0)

    def test_fixture_has_known_faults(self):
        expected = json.loads((ROOT / "examples" / "expected_faults.json").read_text())
        self.assertEqual(len(expected["faults"]), 7)
        ids = [f["id"] for f in expected["faults"]]
        self.assertIn("false-success-claim", ids)


if __name__ == "__main__":
    unittest.main()
