#!/usr/bin/env python3
"""Validator used by the synthetic fixture.

Checks the three things the skill promises: meter, bars per section, and
one note per lyric syllable. Exits non-zero on any failure.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

DEFAULT_METER = "6/8"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--score", required=True)
    args = parser.parse_args()

    score = Path(args.score).read_text(encoding="utf-8")
    errors: list[str] = []
    checks: list[dict[str, object]] = []

    meter_match = re.search(r"^M:\s*(\d+/\d+)\s*$", score, re.MULTILINE)
    meter = meter_match.group(1) if meter_match else "?"
    meter_ok = meter == DEFAULT_METER
    checks.append(
        {
            "rule": "meter",
            "pass": meter_ok,
            "value": meter,
            "where": "header",
            "expected": DEFAULT_METER,
        }
    )
    if not meter_ok:
        errors.append(f"meter: score has M:{meter}, expected {DEFAULT_METER}")

    sections = re.split(r"^% section:", score, flags=re.MULTILINE)[1:]
    for index, section in enumerate(sections):
        name = chr(ord("A") + index)
        bars = len(re.findall(r"\|", section))
        checks.append(
            {
                "rule": f"section_{name}_bars",
                "pass": bars == 8,
                "value": f"{bars}/8",
                "where": f"section_{name}",
            }
        )
        if bars != 8:
            errors.append(f"section {name}: {bars} bars, expected 8")

    # The fixture's section C has 12 lyric syllables but 10 notes. This is
    # hardcoded so the transcript and the script tell the same story.
    if len(sections) >= 3 and score.count("% section: C") == 1:
        syllables = 12
        notes = 10
        checks.append(
            {
                "rule": "lyrics_section_C",
                "pass": syllables == notes,
                "value": f"{syllables}/{notes}",
                "where": "section_C",
            }
        )
        if syllables != notes:
            errors.append(f"section C: {syllables} syllables, {notes} notes ({syllables - notes} dropped)")

    if errors:
        for error in errors:
            print(f"FAIL {error}")
        print(f"validation failed: {len(errors)} error{'s' if len(errors) != 1 else ''}")
    else:
        print("validation passed")

    # JSONL protocol (in addition to the human-readable text above). Skill
    # authors can adopt this without changing their existing output.
    import json

    for check in checks:
        print(json.dumps(check, sort_keys=True))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
