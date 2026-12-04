#!/usr/bin/env python3
"""Deterministic ABC composer used by the synthetic fixture.

The fixture wraps this script with fake tool output. Two bugs are intentional:

1. ``read_meter`` only recognises an explicit ``Meter:`` field, so a prose
   style line such as ``classical arabic maqam, 6/8`` falls back to 4/4.
2. The section-B line has seven bars, but the summary always prints 24 bars.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

DEFAULT_METER = "4/4"


def read_meter(seed: str) -> str:
    # BUG: only recognises an explicit `Meter:` field, not prose like "6/8".
    match = re.search(r"^Meter:\s*(\d+/\d+)\s*$", seed, re.MULTILINE)
    return match.group(1) if match else DEFAULT_METER


SCORE = """X:1
T:Ya Habibi
M:{meter}
L:1/8
Q:3/8=120
K:Dm
% section: A
D E F G A B | A G F E D2 | D E F G A B | A G F E D2 |
D E F G A B | A G F E D2 | D E F G A B | A G F E D2 |]
% section: B
F G A B c d | c B A G F2 | F G A B c d | c B A G F2 |
F G A B c d | c B A G F2 | F G A B c d |]
% section: C
A B c d e f | e d c B A2 | A B c d e f | e d c B A2 |
A B c d e f | e d c B A2 | A B c d e f | e d c B A2 |]
"""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    seed = Path(args.seed).read_text(encoding="utf-8")
    meter = read_meter(seed)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(SCORE.format(meter=meter), encoding="utf-8")
    # The summary is wrong on purpose: it reports 24 bars and 3 sections.
    print(f"Wrote {args.out} (M:{meter}, 3 sections, 24 bars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
