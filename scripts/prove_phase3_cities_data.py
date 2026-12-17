"""Break each multi-city boundary, save its failure, and restore exact source bytes."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    store = "src/kwb/store.py"
    cities = "src/kwb/ops/cities_data.py"
    nbm = "src/kwb/collectors/nbm_text.py"
    schemas = "src/kwb/schemas.py"
    parse = "src/kwb/parse/nbm_text.py"
    forecast = "src/kwb/forecast/baseline2.py"
    mutants = [
        (
            "cli-completed-response",
            "src/kwb/collectors/climate.py",
            [("if (station, year) in completed:", "if False:")],
            "resuming_cli_acquisition",
        ),
        (
            "disk-growth-cap",
            "src/kwb/ops/download_budget.py",
            [('if state["high_water"] + reserved + extra > self.cap:', "if False:")],
            "data_workers_share_disk",
        ),
        (
            "disk-free-floor",
            "src/kwb/ops/download_budget.py",
            [("if free - reserved - extra < self.floor:", "if False:")],
            "data_workers_share_disk",
        ),
        (
            "disk-before-nbm",
            nbm,
            [("if self.budget:", "if False:")],
            "data_disk_stop",
        ),
        (
            "final-archive-accounting",
            cities,
            [("if chosen is not None and", "if False and")],
            "final_archive_recovery",
        ),
        (
            "cached-only-ndfd",
            "src/kwb/collectors/ndfd_cache.py",
            [
                (
                    'if self.db.execute("SELECT 1 FROM objects WHERE key=?", '
                    "(obj.key,)).fetchone() is None:",
                    "if False:",
                ),
                (
                    "return self.fetch_object(obj, cached_only=True)",
                    "return self.fetch_object(obj, cached_only=False)",
                ),
            ],
            "cached_only_ndfd_reads",
        ),
        (
            "ndfd-inclusive-availability",
            store,
            [("WHERE station = ? AND available_at <= ?", "WHERE station = ? AND available_at < ?")],
            "multi_station_ndfd_accessors",
        ),
        (
            "standard-time",
            "src/kwb/stations.py",
            [
                (
                    "return climate_day(get_station(name), day)",
                    "start, end = climate_day(get_station(name), day)\n"
                    "    shift = __import__('datetime').timedelta(hours=1)\n"
                    "    return start + shift, end + shift",
                )
            ],
            "each_station_climate_day",
        ),
        (
            "overnight",
            forecast,
            [
                (
                    "start, _end = climate_bounds(row.station, row.target_date)",
                    "start, _end = climate_bounds('KNYC', row.target_date)",
                )
            ],
            "overnight_temperatures",
        ),
        (
            "nbm-station-filter",
            store,
            [
                ("if not station_matches:", "if False:"),
                (
                    "WHERE station=? AND available_at<=? ORDER BY target_date,cycle_at,key,etag",
                    "WHERE (? IS NOT NULL) AND available_at<=? "
                    "ORDER BY target_date,cycle_at,key,etag",
                ),
            ],
            "every_forecast_and_climate_accessor",
        ),
        (
            "nbm-time-boundary",
            store,
            [
                (
                    "WHERE station=? AND available_at<=? ORDER BY target_date,cycle_at,key,etag",
                    "WHERE station=? AND available_at<? ORDER BY target_date,cycle_at,key,etag",
                )
            ],
            "every_forecast_and_climate_accessor",
        ),
        (
            "climate-station-filter",
            store,
            [
                (
                    "return [r for r in self._climate_rows() "
                    "if r.station == station and r.available_at <= as_of]",
                    "return [r for r in self._climate_rows() if r.available_at <= as_of]",
                )
            ],
            "real_cli_products",
        ),
        (
            "wrong-nbm-station",
            parse,
            [
                ('h[1] == station.encode("ascii")', 'h[1] == b"KPHL"'),
                ("station != expected_station or product", "product"),
            ],
            "wrong_station_nbm",
        ),
        (
            "wrong-cli-product",
            schemas,
            [
                (
                    "if re.fullmatch(cli_product_pattern(self.station), self.product_id) is None:",
                    "if False:",
                )
            ],
            "wrong_station_nbm",
        ),
        (
            "wrong-grid-cell",
            "src/kwb/parse/ndfd_decode.py",
            [
                (
                    "if not (cell.column - 0.5 <= fx < cell.column + 0.5 "
                    "and cell.row - 0.5 <= fy < cell.row + 0.5):",
                    "if False:",
                )
            ],
            "wrong_station_nbm",
        ),
        (
            "coverage-boundary",
            cities,
            [("unusable=len(union) >= 103", "unusable=len(union) >= 104")],
            "every_city_product",
        ),
        (
            "coverage-accounting",
            cities,
            [("if len(keys) != len(set(keys)) or set(keys) != expected:", "if False:")],
            "every_city_product",
        ),
        (
            "completed-run",
            cities,
            [
                (
                    "if old:\n            accounted.append(json.loads(old[0]))",
                    "if False:\n            accounted.append(json.loads(old[0]))",
                )
            ],
            "completed_multi_city_runs",
        ),
        (
            "survey-metadata",
            schemas,
            [("if missing != self.original_client_receipt_missing:", "if False:")],
            "missing_survey_client_times",
        ),
        (
            "station-range-cap",
            nbm,
            [("if station_spent + limit + 1 > SEARCH_CAP:", "if False:")],
            "per_station_and_aggregate",
        ),
        (
            "aggregate-range-cap",
            nbm,
            [("if spent + limit + 1 > OBJECT_SEARCH_CAP:", "if False:")],
            "per_station_and_aggregate",
        ),
        (
            "aggregate-whole-file",
            nbm,
            [("if merged == [(0, object_size - 1)]:", "if False:")],
            "shared_object_ranges",
        ),
        (
            "shared-range-resume",
            nbm,
            [
                (
                    "if old:\n                    with gzip.open(old[0],",
                    "if False:\n                    with gzip.open(old[0],",
                )
            ],
            "shared_object_ranges",
        ),
        (
            "station-distance-seed",
            cities,
            [('return nyc + closest["distance"],', "return nyc,")],
            "station_seeds",
        ),
        (
            "native-exception-count",
            cities,
            [
                (
                    "if any(sum(s == station for s, d in result) > 10 for station in CITIES):",
                    "if any(sum(s == station for s, d in result) > 11 for station in CITIES):",
                )
            ],
            "only_evidenced_native",
        ),
        (
            "native-failure-isolation",
            "src/kwb/parse/ndfd_decode.py",
            [("if native_failures is None:", "if True:")],
            "permitted_native_reconstruction",
        ),
        (
            "nyc-row-oracle",
            store,
            [
                (
                    "return [model.model_validate(row) for row in rows]",
                    "return [model.model_validate(row).model_copy("
                    "update={'source_id': 'deliberate mismatch'}) for row in rows]",
                )
            ],
            "every_existing_nyc_row",
        ),
        (
            "nyc-prediction-oracle",
            forecast,
            [("return max(\n        getattr(row,", "return 100 + max(\n        getattr(row,")],
            "both_frozen_nyc_recipes",
        ),
    ]
    summary = []
    for index, (name, filename, replacements, test) in enumerate(mutants):
        path = Path(filename)
        original, stat = path.read_bytes(), path.stat()
        changed = original.decode()
        for before, after in replacements:
            if changed.count(before) != 1:
                raise ValueError(f"{name}: mutation target must be unique: {before}")
            changed = changed.replace(before, after)
        command = [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_phase3_cities_data.py",
            "-q",
            "-k",
            test,
        ]
        try:
            path.write_text(changed)
            # Distinct integral mtimes invalidate existing bytecode without deleting it.
            stamp = time.time() + 10 + index * 4
            os.utime(path, (stamp, stamp))
            broken = subprocess.run(command, capture_output=True, text=True)
            (args.output / (name + "-broken.txt")).write_text(
                f"exit={broken.returncode}\n" + broken.stdout + broken.stderr
            )
        finally:
            path.write_bytes(original)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        if broken.returncode != 1 or "FAILED" not in broken.stdout:
            raise RuntimeError(name + " did not produce the required test failure")
        restored = subprocess.run(command, capture_output=True, text=True)
        (args.output / (name + "-restored.txt")).write_text(
            f"exit={restored.returncode}\n" + restored.stdout + restored.stderr
        )
        if restored.returncode:
            raise RuntimeError(name + " failed after source restoration")
        summary.append(dict(name=name, file=filename, test=test, broken=1, restored=0))
        (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        print(name, "failed 1, restored 0", flush=True)


if __name__ == "__main__":
    main()
