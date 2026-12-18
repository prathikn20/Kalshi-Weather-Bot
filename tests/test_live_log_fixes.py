"""The explicitly requested reliability exceptions preserve immutable forecasts and scores."""

import gzip
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from live_fixes_support import history_batch, simulated_collector

from kwb.collectors import live_inputs
from kwb.eval.live_log import prepare_scores
from kwb.ops.live_log import encoded
from kwb.ops.live_warnings import warning_files
from kwb.schemas import LiveHistoryBatch
from kwb.store import LiveHistoryStore, StoreError


def child(tmp_path, scenario):
    result = subprocess.run(
        [
            sys.executable,
            "scripts/rehearse_live_log_fixes.py",
            "--scenario",
            scenario,
            "--output",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads((tmp_path / "report.json").read_text())


def test_a_january_first_run_with_seven_empty_responses_publishes_january_second_forecasts(
    tmp_path,
):
    report = child(tmp_path / "replay", "year")
    assert report["events"][1]["target"] == "2027-01-02"
    assert len(report["events"][1]["warnings"]) == 7
    assert report["scored_station_days"] == 14


@pytest.mark.parametrize(
    "now,empty_all",
    [
        (datetime(2026, 12, 31, 18, 23, tzinfo=UTC), True),
        (datetime(2027, 1, 6, 18, 23, tzinfo=UTC), False),
        (datetime(2027, 2, 1, 18, 23, tzinfo=UTC), False),
        (datetime(2027, 1, 1, 18, 23, tzinfo=UTC), True),
    ],
)
def test_an_empty_response_outside_the_current_year_on_january_first_through_fifth_raises(
    tmp_path, monkeypatch, now, empty_all
):
    monkeypatch.setattr(
        live_inputs, "ClimateCollector", simulated_collector(now, empty_all=empty_all)
    )
    with pytest.raises(StoreError, match="empty CLI archive"):
        live_inputs.collect_labels(now, tmp_path)


def test_a_hash_mismatch_on_committed_weights_publishes_the_same_forecast_and_a_warning(tmp_path):
    result = child(tmp_path / "replay", "hash")
    assert result["forecast_unchanged"] and result["weight_bytes_unchanged"]
    assert result["warning"]["stored_hash"] != result["warning"]["rebuilt_hash"]


def test_a_hash_mismatch_while_weights_are_created_still_raises(tmp_path):
    assert child(tmp_path / "replay", "creation")["creation_mismatch_raised"]


def test_a_changed_value_under_an_existing_product_id_never_changes_a_stored_label_or_score(
    tmp_path,
):
    from test_live_log import Log, forecast

    batch = history_batch()
    first = next(r for r in batch.climate if r.station == "KNYC" and r.label is not None)
    changed = first.model_copy(update=dict(high_f=first.high_f + 5))
    store = LiveHistoryStore(
        batches=(LiveHistoryBatch(climate=(first,)), LiveHistoryBatch(climate=(changed,)))
    )
    now = datetime(2027, 1, 5, 18, 23, tzinfo=UTC)
    assert store.get_climate_highs("KNYC", now) == [first]
    assert store.get_climate_issuances("KNYC", now) == [first]
    # Disk history also precedes newly supplied batches when both are provided.
    seed = tmp_path / "history/seed.json.gz"
    seed.parent.mkdir()
    seed.write_bytes(gzip.compress(encoded(LiveHistoryBatch(climate=(first,))), mtime=0))
    combined = LiveHistoryStore(tmp_path, batches=(LiveHistoryBatch(climate=(changed,)),))
    assert combined.get_climate_highs("KNYC", now) == [first]
    log = Log(
        [forecast(first.target_date, stations=1)],
        dict(receipts=[dict(day=str(first.target_date), status="replay")]),
    )
    scored = prepare_scores(
        log, LiveHistoryStore(batches=(LiveHistoryBatch(climate=(first,)),)), now
    )
    score = json.loads(scored[f"scores/{first.target_date}-KNYC.json"])
    log.records["scores"] = [score]
    after = prepare_scores(log, store, now)
    assert not any(path.startswith("scores/") for path in after)
    warnings = warning_files(store.warnings)
    record = json.loads(next(iter(warnings.values())))
    assert (
        record["first"]["high_f"] == first.high_f and record["observed"]["high_f"] == changed.high_f
    )


def test_every_warning_is_printed_in_the_workflow_summary_without_failing_the_run(
    tmp_path, monkeypatch
):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    warnings = [
        dict(kind=kind, unique=str(tmp_path))
        for kind in ("no reports yet", "cli_product_changed", "committed_training_hash_changed")
    ]
    files = warning_files(warnings)
    assert len(files) == 3
    text = summary.read_text()
    assert all(w["kind"] in text for w in warnings)


@pytest.mark.parametrize("day", [1, 5])
def test_empty_current_year_archives_are_accepted_through_january_fifth(tmp_path, monkeypatch, day):
    now = datetime(2027, 1, day, 18, 23, tzinfo=UTC)
    monkeypatch.setattr(live_inputs, "ClimateCollector", simulated_collector(now))
    _, evidence = live_inputs.collect_labels(now, tmp_path)
    assert len(evidence["warnings"]) == 7
    assert all(r["kind"] == "no reports yet" and r["year"] == 2027 for r in evidence["warnings"])


def test_the_generic_climate_parser_still_rejects_empty_archives(tmp_path):
    from kwb.parse.climate import parse
    from kwb.store import Store

    path = next(Path("tests/fixtures/live_fixes").glob("2026-*.json.gz"))
    with pytest.raises(StoreError, match="nonempty climate source"):
        parse([path], Store(tmp_path), station="KNYC")


def test_legacy_fit_references_use_the_introducing_tree_instead_of_later_history(tmp_path):
    from live_fixes_support import replay_repo

    from kwb.ops import live_log as live

    batch = history_batch()
    log = replay_repo(tmp_path, batch)
    live.publish(
        log, "forecast-log-rehearsal", {"fits/2026-10-01.json": b"{}"}, "Commit legacy weights"
    )
    live.refresh_checkout(log, "forecast-log-rehearsal")
    first = next(r for r in batch.climate if r.label is not None)
    changed = first.model_copy(update=dict(high_f=first.high_f + 5))
    payload = gzip.compress(encoded(LiveHistoryBatch(climate=(changed,))), mtime=0)
    live.publish(
        log,
        "forecast-log-rehearsal",
        {"history/days/later.json.gz": payload},
        "Append changed source",
    )
    live.refresh_checkout(log, "forecast-log-rehearsal")
    snapshot, old = LiveHistoryStore(log).get_fit_training_reference(date(2026, 10, 1))
    assert snapshot is None
    assert old.get_climate_issuances(first.station, datetime(2027, 1, 1, tzinfo=UTC)) == [
        r for r in batch.climate if r.station == first.station
    ]
    assert not old.warnings
