"""Prove the implemented pre-download properties; restore every mutation."""

import argparse
import json
import os
import subprocess
from pathlib import Path

LAG = "src/kwb/ops/ndfd_lag.py"
TEST = "tests/test_ndfd_lag.py::"
CASES = [
    (
        "P9-exceptions",
        "src/kwb/ops/ndfd_backfill.py",
        "report.update(exception_status(report, exceptions))",
        "report.update(exception_status(report, []))",
        "tests/test_ndfd_backfill_exceptions.py::"
        "test_an_unlisted_backfill_failure_fails_a_listed_one_does_not_and_a_stale_exception_is_reported",
    ),
    (
        "P3-availability",
        "src/kwb/ops/ndfd_backfill.py",
        "available_at=point.available_at,",
        "available_at=point.available_at + timedelta(seconds=1),",
        "tests/test_ndfd_backfill.py::test_every_backfilled_row_records_lag_and_exact_filename_based_availability",
    ),
    (
        "P4-future-cutoff",
        "src/kwb/store.py",
        "def get_forecasts(self, station: str, as_of: datetime) -> list[NWSForecast]:\n"
        "        as_of = aware_utc(as_of)",
        "def get_forecasts(self, station: str, as_of: datetime) -> list[NWSForecast]:\n"
        "        as_of = aware_utc(as_of).replace(year=as_of.year + 1)",
        "tests/test_ndfd_backfill.py::test_forecast_reads_include_equality_and_never_return_future_rows",
    ),
    (
        "P5-idempotence",
        "src/kwb/store.py",
        "                return False",
        '                pq.write_table(pq.read_table(path), path, compression="snappy")\n'
        "                return False",
        "tests/test_ndfd_backfill.py::test_rerunning_the_same_backfill_preserves_table_bytes",
    ),
    (
        "P6-corrupt-object",
        "src/kwb/ops/ndfd_backfill.py",
        "                    failures.append(",
        "                    [].append(",
        "tests/test_ndfd_backfill.py::test_a_corrupt_object_is_reported_in_the_coverage_ledger",
    ),
    (
        "P1-startup-outage",
        LAG,
        '"censored_reason": reason,',
        '"censored_reason": None,',
        TEST + "test_censored_startup_and_outage_arrivals_never_enter_the_delay_sample",
    ),
    (
        "P1-delayed-arrival",
        LAG,
        'filename = ObjectInfo(key, 1, "arrival").filename_time\n        delay',
        'filename = ObjectInfo(key, 1, "arrival").filename_time\n'
        '        if filename < previous:\n            reason = "old_filename_rule"\n        delay',
        TEST + "test_a_continuously_observed_forty_minute_delay_enters_the_uncensored_sample",
    ),
    (
        "P2-percentile",
        LAG,
        "percentile(delays, q)",
        "percentile(delays, 0.5)",
        TEST + "test_lag_is_the_filename_based_99th_percentile_rounded_up_to_five_minutes",
    ),
    (
        "P2-rounding",
        LAG,
        'math.ceil(statistics["p99_seconds"] / 300)',
        'math.floor(statistics["p99_seconds"] / 300)',
        TEST + "test_lag_is_the_filename_based_99th_percentile_rounded_up_to_five_minutes",
    ),
    (
        "P2-anchor",
        LAG,
        "delay = (first_seen - filename).total_seconds()",
        "delay = (first_seen - filename - timedelta(minutes=14)).total_seconds()",
        TEST + "test_a_continuously_observed_forty_minute_delay_enters_the_uncensored_sample",
    ),
    (
        "P7-selection",
        "src/kwb/parse/ndfd.py",
        "availability <= as_of and",
        "True and",
        "tests/test_ndfd_points.py::test_forecasts_use_the_latest_eligible_issuance_covering_the_day_and_require_a_lag",
    ),
    (
        "P7-extraction",
        "src/kwb/parse/ndfd_decode.py",
        "value = field[cell.row, cell.column]",
        "value = field[cell.row, cell.column + 1]",
        "tests/test_ndfd_points.py::test_the_real_grib_fixture_decodes_to_the_recorded_station_value_sha256",
    ),
    (
        "P8-cap",
        "src/kwb/ops/ndfd_survey.py",
        'if report["total_bytes"] > CAP_BYTES:',
        "if False:",
        "tests/test_ndfd_survey.py::test_an_oversized_survey_stops_before_any_grib_download",
    ),
    (
        "P8-command-wiring",
        "src/kwb/ops/ndfd_survey.py",
        "        enforce_cap(report)",
        "        pass  # broken gate wiring",
        "tests/test_ndfd_survey.py::"
        "test_the_survey_command_publishes_the_report_and_refuses_an_oversized_inventory",
    ),
    (
        "measurement-share-gate",
        LAG,
        "share >= 0.5",
        "share >= 0.0",
        TEST + "test_the_measurement_gate_requires_at_least_half_the_seen_keys_to_be_uncensored",
    ),
]


def run(test):
    for bytecode in Path("src/kwb").rglob("*.pyc"):
        bytecode.unlink()
    result = subprocess.run(
        ["uv", "run", "--locked", "--group", "ndfd", "pytest", "-q", test],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
    )
    return {"exit_code": result.returncode, "output": result.stdout + result.stderr}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    results = []
    for name, filename, before, after, test in CASES:
        path = Path(filename)
        original = path.read_bytes()
        assert original.decode().count(before) == 1, name
        try:
            path.write_text(original.decode().replace(before, after))
            broken = run(test)
        finally:
            path.write_bytes(original)
        restored = run(test)
        record = {
            "property": name,
            "test": test,
            "mutation": after,
            "broken": broken,
            "restored": restored,
        }
        results.append(record)
        (args.output / "mutation-evidence.json").write_text(json.dumps(results, indent=2) + "\n")
        print(name, broken["exit_code"], restored["exit_code"], flush=True)
        assert broken["exit_code"] == 1 and restored["exit_code"] == 0, name


if __name__ == "__main__":
    main()
