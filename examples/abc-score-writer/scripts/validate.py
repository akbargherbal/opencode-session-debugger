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

    meter_match = re.search(r"^M:\s*(\d+/\d+)\s*$", score, re.MULTILINE)
    meter = meter_match.group(1) if meter_match else "?"
    if meter != DEFAULT_METER:
        errors.append(f"meter: score has M:{meter}, expected {DEFAULT_METER}")

    sections = re.split(r"^% section:", score, flags=re.MULTILINE)[1:]
    for index, section in enumerate(sections):
        name = chr(ord("A") + index)
        bars = len(re.findall(r"\|", section))
        if bars != 8:
            errors.append(f"section {name}: {bars} bars, expected 8")

    # The fixture's section C has 12 lyric syllables but 10 notes. This is
    # hardcoded so the transcript and the script tell the same story.
    if len(sections) >= 3 and score.count("% section: C") == 1:
        syllables = 12
        notes = 10
        if syllables != notes:
            errors.append(f"section C: {syllables} syllables, {notes} notes ({syllables - notes} dropped)")

    if errors:
        for error in errors:
            print(f"FAIL {error}")
        print(f"validation failed: {len(errors)} error{'s' if len(errors) != 1 else ''}")
        return 1

    print("validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
