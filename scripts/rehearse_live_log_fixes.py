"""Run the local-only, simulated year-boundary reliability rehearsal."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from live_fixes_support import hash_reliability, year_boundary  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--scenario", choices=("year", "hash", "creation"), default="year")
    args = parser.parse_args()
    result = (
        year_boundary(args.output, args.source)
        if args.scenario == "year"
        else hash_reliability(args.output, creation=args.scenario == "creation")
    )
    (args.output / "report.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
