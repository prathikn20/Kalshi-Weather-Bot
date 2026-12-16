"""Planning-owned exceptions cannot hide new failures or silently become stale."""

import copy
import csv
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from kwb.ops import ndfd_backfill

KEY = "wmo/maxt/2024/04/30/YGUZ98_KWBN_202404301720"
DAY = "2024-05-01"


def write_list(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["climate_date", "key", "reason", "evidence"])
        writer.writeheader()
        writer.writerows(rows)


def entry(day=DAY, key=KEY):
    return {
        "climate_date": day,
        "key": key,
        "reason": "known boundary failure",
        "evidence": "retained diagnostic",
    }


def report(*, selected=False, key=KEY):
    return {
        "days": [
            {
                "day": DAY,
                "attempted": [key] if key else [],
                "key": key if selected else None,
                "status": "selected" if selected else "uncovered",
                "reason": None if selected else "recorded failure",
            }
        ],
        "object_failures": []
        if selected or not key
        else [{"key": key, "reason": "recorded failure", "evidence": "retained"}],
        "failed_objects": int(not selected and bool(key)),
        "uncovered_days": int(not selected),
    }


@pytest.mark.parametrize("case,expected", [("unlisted", 1), ("listed", 0), ("stale", 1)])
def test_an_unlisted_backfill_failure_fails_a_listed_one_does_not_and_a_stale_exception_is_reported(
    tmp_path, monkeypatch, case, expected
):
    inventory = tmp_path / "inventory.json"
    inventory.write_text(json.dumps({"complete": True, "start": DAY, "end": DAY, "objects": []}))
    lag = tmp_path / "lag.json"
    lag.write_text(json.dumps({"gate_passed": True, "lag_seconds": 900}))
    exceptions = tmp_path / "exceptions.csv"
    write_list(exceptions, [] if case == "unlisted" else [entry()])
    original = report(selected=case == "stale")
    monkeypatch.setattr(ndfd_backfill, "run_backfill", lambda *a, **k: copy.deepcopy(original))
    cache = Mock()
    monkeypatch.setattr(ndfd_backfill, "NDFDCache", lambda *a: cache)
    output = tmp_path / "output"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "backfill",
            "--inventory",
            str(inventory),
            "--lag-report",
            str(lag),
            "--cache",
            str(tmp_path / "cache"),
            "--store",
            str(tmp_path / "store"),
            "--output",
            str(output),
            "--start",
            DAY,
            "--end",
            DAY,
            "--exceptions",
            str(exceptions),
        ],
    )
    assert ndfd_backfill.main() == expected
    summary = json.loads((output / "coverage.json").read_text())
    assert summary["object_failures"] == original["object_failures"]
    assert summary["days"] == original["days"]
    assert bool(summary["stale_exceptions"]) == (case == "stale")
    assert bool(summary["matched_exceptions"]) == (case == "listed")
    assert bool(summary["unlisted_failures"]) == (case == "unlisted")
    cache.close.assert_called_once()


def test_a_date_only_exception_matches_only_when_no_object_exists():
    missing = report(key=None)
    status = ndfd_backfill.exception_status(missing, [entry(key="")])
    assert status["exit_code"] == 0
    assert len(status["matched_exceptions"]) == 1
    wrong_key = ndfd_backfill.exception_status(report(), [entry(key="")])
    assert wrong_key["exit_code"] == 1
    assert wrong_key["unlisted_failures"]
    assert wrong_key["stale_exceptions"]


def test_an_exception_for_a_different_object_does_not_hide_a_new_failure():
    other = KEY.replace("1720", "1650")
    status = ndfd_backfill.exception_status(report(), [entry(key=other)])
    assert status["exit_code"] == 1
    assert status["unlisted_object_failures"][0]["key"] == KEY
    assert status["stale_exceptions"][0]["key"] == other


def test_exceptions_outside_the_evaluated_dates_are_reported_without_being_called_stale():
    status = ndfd_backfill.exception_status(
        report(selected=True), [entry(day="2020-04-16", key="")]
    )
    assert status["exit_code"] == 0
    assert status["stale_exceptions"] == []
    assert len(status["exceptions_outside_run"]) == 1


@pytest.mark.parametrize(
    "field,value",
    [("reason", ""), ("evidence", " "), ("climate_date", "not-a-date"), ("key", "unknown")],
)
def test_invalid_exception_fields_raise_instead_of_defaulting(tmp_path, field, value):
    path = tmp_path / "exceptions.csv"
    write_list(path, [{**entry(), field: value}])
    with pytest.raises(ValueError):
        ndfd_backfill.load_exceptions(path)


def test_duplicate_exception_dates_raise_instead_of_hiding_ambiguous_matches(tmp_path):
    path = tmp_path / "exceptions.csv"
    write_list(path, [entry(), entry()])
    with pytest.raises(ValueError, match="duplicate"):
        ndfd_backfill.load_exceptions(path)


def test_the_planning_owned_list_records_both_approved_exceptions_with_evidence():
    rows = ndfd_backfill.load_exceptions(Path("config/ndfd_backfill_exceptions.csv"))
    assert [(r["climate_date"], r["key"]) for r in rows] == [("2020-04-16", ""), (DAY, KEY)]
    assert all(r["reason"] and r["evidence"] for r in rows)
