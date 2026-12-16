"""Demonstrate the research budget and availability safeguards."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

MUTATIONS = [
    (
        "object-cap",
        "scripts/survey_phase3_inputs.py",
        "OBJECT_LIMIT = 500",
        "OBJECT_LIMIT = 501",
        "tests/test_phase3_survey.py::test_a_five_hundred_and_first_survey_object_attempt_is_refused_before_network_access",
    ),
    (
        "byte-cap",
        "scripts/survey_phase3_inputs.py",
        "BYTE_LIMIT = 5_000_000_000",
        "BYTE_LIMIT = 5_000_000_001",
        "tests/test_phase3_survey.py::test_the_survey_byte_cap_includes_listing_responses_and_blocks_the_network_call",
    ),
    (
        "availability",
        "scripts/survey_phase3_inputs.py",
        "if modified - cycle > timedelta(hours=24):",
        "if False:",
        "tests/test_phase3_survey.py::test_later_archive_uploads_remain_availability_unknown_instead_of_using_cycle_time",
    ),
    (
        "cache",
        "scripts/survey_phase3_inputs.py",
        "if old and old[0] is not None and not old[1]:",
        "if False:",
        "tests/test_phase3_survey.py::test_cached_survey_responses_are_reused_without_spending_the_budget_twice",
    ),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    summary = []
    for name, filename, old, new, test in MUTATIONS:
        path = Path(filename)
        original = path.read_bytes()
        assert old in original.decode(), (name, old)
        command = [sys.executable, "-m", "pytest", test, "-q"]
        with tempfile.TemporaryDirectory() as cache:
            env = {**os.environ, "PYTHONPYCACHEPREFIX": cache}
            try:
                path.write_text(original.decode().replace(old, new))
                failed = subprocess.run(command, capture_output=True, text=True, env=env)
                (args.output / (name + "-failure.txt")).write_text(failed.stdout + failed.stderr)
                assert failed.returncode == 1 and "FAILED" in failed.stdout, name
            finally:
                path.write_bytes(original)
            # A fresh cache cannot retain a rapidly restored same-size mutant.
            with tempfile.TemporaryDirectory() as restored_cache:
                passed = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    env={**os.environ, "PYTHONPYCACHEPREFIX": restored_cache},
                )
            (args.output / (name + "-restored.txt")).write_text(passed.stdout + passed.stderr)
            assert passed.returncode == 0, name
            summary.append(
                {
                    "mutation": name,
                    "test": test,
                    "failure_exit": failed.returncode,
                    "restored_exit": passed.returncode,
                }
            )
            print(name, "failed as required; restored test passed", flush=True)
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
