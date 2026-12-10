#!/usr/bin/env python3
"""Vendored-copy gate. The review API imports the engine's comparator from
review-console/api/app/_vendor/compare.py. The copy is committed so the API
image builds from its own directory (a Git build cannot reach engine/), and
engine/src/dav/evaluator/compare.py stays the single source: this gate fails
when the two differ. Exit non-zero on any difference. Wire into CI."""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PAIRS = [("engine/src/dav/evaluator/compare.py", "review-console/api/app/_vendor/compare.py")]

bad = 0
for source, copy in PAIRS:
    a, b = ROOT / source, ROOT / copy
    if not b.exists() or a.read_bytes() != b.read_bytes():
        print(f"FAIL {copy} differs from {source}. Fix: cp {source} {copy}")
        bad += 1
print(f"{len(PAIRS)} vendored file(s) checked, {bad} out of date")
sys.exit(1 if bad else 0)
