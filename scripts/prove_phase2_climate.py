"""Run isolated production mutations, retaining failure/restoration transcripts."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

MUTATIONS = [
    (
        "raw-body",
        "src/kwb/collectors/climate.py",
        "**body_fields(body)",
        '**body_fields(b"{}")',
        "test_unmodified_responses_are_archived_before_parsing_and_reruns_preserve_identical_rows",
    ),
    (
        "availability",
        "src/kwb/parse/climate.py",
        "available_at=issue + timedelta(hours=24)",
        "available_at=env.received_at",
        "test_climate_highs_become_visible_exactly_twenty_four_hours_after_product_issue",
    ),
    (
        "inclusive",
        "src/kwb/store.py",
        "row.available_at > as_of",
        "row.available_at >= as_of",
        "test_climate_highs_become_visible_exactly_twenty_four_hours_after_product_issue",
    ),
    (
        "nonfinal-label",
        "src/kwb/schemas.py",
        "return self.high_f if self.is_final else None",
        "return self.high_f",
        "test_products_issued_before_climate_day_end_are_stored_but_never_used_as_labels",
    ),
    (
        "revision",
        "src/kwb/store.py",
        "climate_product_order(row) > climate_product_order(previous)",
        "climate_product_order(row) < climate_product_order(previous)",
        "test_later_products_preserve_earlier_as_of_values_and_conflicting_highs_raise",
    ),
    (
        "conflict",
        "src/kwb/store.py",
        "if identity in highs and highs[identity] != row.high_f:",
        "if False:",
        "test_later_products_preserve_earlier_as_of_values_and_conflicting_highs_raise",
    ),
    (
        "missing",
        "src/kwb/parse/climate.py",
        "[str(d) for d in days if d not in rows]",
        "[]",
        "test_missing_days_and_missing_highs_are_reported_without_filling",
    ),
    (
        "noninteger",
        "src/kwb/parse/climate.py",
        "response = ClimateResponseInput.model_validate(strict_json(env.body))",
        (
            "body = strict_json(env.body)\n"
            '                    for record in body["results"]:\n'
            '                        if not isinstance(record["high"], str):\n'
            '                            record["high"] = int(record["high"])\n'
            "                    response = ClimateResponseInput.model_validate(body)"
        ),
        "test_wrong_stations_duplicate_days_and_noninteger_highs_raise[decimal]",
    ),
    (
        "duplicate",
        "src/kwb/parse/climate.py",
        "if day in seen:",
        "if day in seen:\n                            continue\n                        if False:",
        "test_wrong_stations_duplicate_days_and_noninteger_highs_raise[duplicate]",
    ),
    (
        "cca",
        "src/kwb/parse/climate.py",
        "product_id=item.product,",
        'product_id=item.product.removesuffix("-CCA"),',
        "test_a_real_cca_product_parses_and_keeps_its_full_identity",
    ),
    (
        "same-time-correction",
        "src/kwb/schemas.py",
        "return row.issued_at, letter, row.received_at, row.source_id",
        "return row.issued_at, row.received_at, letter, row.source_id",
        "test_a_correction_sharing_its_originals_issue_time_is_returned_regardless_of_input_order",
    ),
    (
        "unknown-suffix",
        "src/kwb/schemas.py",
        "(?:-(?:AA|CC|RR)[A-X])?",
        "(?:-[A-Za-z0-9-]*)?",
        "test_an_unknown_suffix_raises",
    ),
    (
        "mixed-types",
        "src/kwb/schemas.py",
        "if key in types and types[key] != kind:",
        "if False:",
        "test_different_suffix_types_at_the_same_issue_time_raise",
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
        command = [sys.executable, "-m", "pytest", "tests/test_climate.py::" + test, "-q"]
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
