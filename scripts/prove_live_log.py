"""Run deliberate production faults one at a time; always restore original bytes."""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

LIVE = "src/kwb/ops/live_log.py"
STORE = "src/kwb/store.py"
SCORE = "src/kwb/eval/live_log.py"
CASES = json.loads(Path(__file__).with_name("live_log_mutations.json").read_text())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case")
    parser.add_argument("--from-case")
    parser.add_argument("--mutations", type=Path)
    parser.add_argument("--test-file", default="tests/test_live_log.py")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    active = args.from_case is None
    cases = json.loads(args.mutations.read_text()) if args.mutations else CASES
    for name, filename, old, new, test in cases:
        active = active or name == args.from_case
        if not active:
            continue
        if args.case and name != args.case:
            continue
        path = Path(filename)
        original = path.read_bytes()
        source = original.decode()
        if old not in source:
            raise RuntimeError("Mutation anchor missing: " + name)
        mutated = source.replace(old, new)
        if name == "missing-permanent":
            mutated = mutated.replace("min(now, stop)", "now")
        if name == "replay":
            mutated = mutated.replace(
                'if receipts[day]["status"] != "live":',
                'if receipts[day]["status"] not in {"live", "replay"}:',
            )
        command = [sys.executable, "-m", "pytest", args.test_file + "::" + test, "-q"]
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        }
        try:
            path.write_text(mutated)
            Path(importlib.util.cache_from_source(str(path))).unlink(missing_ok=True)
            result = subprocess.run(command, capture_output=True, text=True, env=env)
            (args.output / (name + "-broken.txt")).write_text(result.stdout + result.stderr)
            if result.returncode == 0:
                raise RuntimeError("Mutation did not bite: " + name)
        finally:
            path.write_bytes(original)
            Path(importlib.util.cache_from_source(str(path))).unlink(missing_ok=True)
        result = subprocess.run(command, capture_output=True, text=True, env=env)
        (args.output / (name + "-restored.txt")).write_text(result.stdout + result.stderr)
        if result.returncode:
            raise RuntimeError("Restored test failed: " + name)
        print(name + ": failed with fault; passed after restoration", flush=True)


if __name__ == "__main__":
    main()
