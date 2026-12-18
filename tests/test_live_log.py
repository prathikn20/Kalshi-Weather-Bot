"""Publication, deadline and fixed-cohort boundaries, without loading torch here."""

import gzip
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from kwb.eval import live_log as scoring
from kwb.forecast.baseline2 import IntegerNormalHigh
from kwb.forecast.baselines import NoPrediction, decision_time
from kwb.ops import live_log as live
from kwb.schemas import LiveForecast, LiveHistoryBatch, LiveStationForecast
from kwb.store import LiveHistoryStore

DAY = date(2026, 12, 18)
NOW = datetime(2026, 12, 18, 1, tzinfo=UTC)


def forecast(day=DAY, mode="candidate", stations=4):
    return LiveForecast(
        day=day,
        as_of=decision_time(day),
        run_at=NOW,
        mode=mode,
        code_commit="abc",
        recipe_hashes={},
        stations=tuple(
            LiveStationForecast(
                station=s,
                baseline2=IntegerNormalHigh(60, 2, 60, 200).to_dict(),
                neural=dict(
                    weights=[1.0], means=[60.0], scales=[2.0], raw_forecast=60.0, training_count=200
                ),
                features=(60.0,),
                eligible=(True,),
                reasons=(),
                inputs={},
            )
            for s in live.STATIONS[:stations]
        ),
    )


class Log:
    def __init__(self, forecasts, records=None):
        self.forecasts = forecasts
        self.records = records or {}

    def get_live_forecasts(self):
        return self.forecasts

    def get_log_records(self, name):
        return self.records.get(name, [])


def bare(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    root = tmp_path / "first"
    subprocess.run(["git", "clone", str(remote), str(root)], check=True, capture_output=True)
    (root / "seed").write_text("immutable seed")
    live.git(root, "add", "seed")
    live.git(root, "commit", "-m", "Seed")
    live.git(root, "push", "origin", "HEAD:refs/heads/forecast-log-rehearsal")
    return remote, root


def test_a_late_run_uses_only_inputs_available_at_the_fixed_cutoff():
    from kwb.store import ForecastReader, NBMTextReader

    cutoff = decision_time(DAY)
    early = SimpleNamespace(station="KNYC", available_at=cutoff, txnmn=50)
    late = SimpleNamespace(station="KNYC", available_at=cutoff + timedelta(seconds=1), txnmn=99)
    store = LiveHistoryStore(batches=())
    store.forecasts = ForecastReader((early, late), NOW)
    store.nbm = NBMTextReader((early, late), (early, late), NOW)
    for accessor in (store.get_forecasts, store.get_nbp_forecasts, store.get_nbs_forecasts):
        assert accessor("KNYC", cutoff) == [early]


@pytest.mark.parametrize("hour,minute", [(4, 30), (5, 0), (12, 0), (17, 59)])
def test_the_live_command_writes_nothing_when_no_target_date_is_eligible(
    tmp_path, capsys, hour, minute
):
    live.run(
        tmp_path / "absent",
        "forecast-log",
        "repo",
        "live",
        now=datetime(2026, 12, 18, hour, minute, tzinfo=UTC),
    )
    assert capsys.readouterr().out == "no eligible target date\n"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "stamp,status",
    [
        ("2026-12-18T04:29:59Z", "live"),
        ("2026-12-18T04:30:00Z", "missed"),
        ("2026-12-18T06:00:00Z", "missed"),
    ],
)
def test_only_forecasts_published_before_the_deadline_count_as_live(stamp, status):
    event = dict(
        ref="refs/heads/forecast-log", after="abc", activity_type="push", timestamp=stamp, id=12
    )
    assert live.publication(DAY, "abc", "forecast-log", [event]).status == status


def test_a_later_run_confirms_the_original_push_time_without_using_the_commit_time():
    event = dict(
        ref="refs/heads/forecast-log",
        after="abc",
        activity_type="push",
        timestamp="2026-12-18T04:29:59Z",
        id=12,
    )
    with pytest.raises(RuntimeError, match="pending"):
        live.publication(DAY, "abc", "forecast-log", [])
    assert live.publication(DAY, "abc", "forecast-log", [event]).status == "live"
    event["after"] = "another-commit"
    with pytest.raises(RuntimeError):
        live.publication(DAY, "abc", "forecast-log", [event])


def test_publishing_and_scoring_never_change_or_delete_an_existing_forecast(tmp_path):
    _, root = bare(tmp_path)
    additions = {"forecasts/date.json": b"original", "scores/date.json": b"score"}
    live.publish(root, "forecast-log-rehearsal", additions, "Publish")
    with pytest.raises(ValueError, match="Immutable"):
        live.publish(root, "forecast-log-rehearsal", {"forecasts/date.json": b"changed"}, "Change")
    tip = live.publish(root, "forecast-log-rehearsal", {"scores/new.json": b"new"}, "Score")
    assert live.git(root, "show", f"{tip}:forecasts/date.json").stdout == "original"
    assert live.git(root, "show", f"{tip}:seed").stdout == "immutable seed"


def test_concurrent_publishers_preserve_one_forecast_and_every_successful_commit(tmp_path):
    remote, a = bare(tmp_path)
    b = tmp_path / "second"
    subprocess.run(
        ["git", "clone", "--branch", "forecast-log-rehearsal", str(remote), str(b)],
        check=True,
        capture_output=True,
    )

    def write(root, text):
        return live.publish(
            root,
            "forecast-log-rehearsal",
            {"forecasts/day.json": text},
            "Forecast",
            transaction="forecasts/day.json",
        )

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda args: write(*args), [(a, b"a"), (b, b"b")]))
    with ThreadPoolExecutor(2) as pool:
        tips = list(
            pool.map(
                lambda args: live.publish(
                    args[0], "forecast-log-rehearsal", {args[1]: b"score"}, "Score"
                ),
                [(a, "scores/a"), (b, "scores/b")],
            )
        )
    live.git(a, "fetch", "origin", "forecast-log-rehearsal")
    files = live.git(a, "ls-tree", "-r", "--name-only", "FETCH_HEAD").stdout.splitlines()
    assert files == ["forecasts/day.json", "scores/a", "scores/b", "seed"]
    for tip in tips:
        assert (
            live.git(a, "merge-base", "--is-ancestor", tip, "FETCH_HEAD", check=False).returncode
            == 0
        )


def test_one_stations_missing_input_leaves_other_stations_forecastable_without_filling_it(
    monkeypatch, tmp_path
):
    class Model:
        def predict(self, station, *args):
            if station == "KNYC":
                raise NoPrediction("missing input")
            return IntegerNormalHigh(60, 2, 60, 200)

    class Features:
        def row(self, station, *args, **kwargs):
            if station == "KNYC":
                raise NoPrediction("missing input")
            return SimpleNamespace(values=(60.0,), eligible=(True,))

    store = SimpleNamespace(
        **dict.fromkeys(["get_forecasts", "get_nbp_forecasts", "get_nbs_forecasts"], lambda *a: [])
    )
    monkeypatch.setattr(live, "models", lambda *args: (Model(), Model(), Features()))
    result = live.prepare_forecast(store, tmp_path, DAY, NOW, "abc")
    parsed = LiveForecast.model_validate_json(result[f"forecasts/{DAY}.json"])
    assert parsed.stations[0].baseline2 is None and parsed.stations[0].neural is None
    assert parsed.stations[0].reasons
    assert all(s.baseline2 is not None and s.neural is not None for s in parsed.stations[1:])


def label(day, available, final=True, product="first", value=61):
    return SimpleNamespace(
        station="KNYC",
        target_date=day,
        available_at=available,
        issued_at=available - timedelta(days=1),
        product_id=product,
        label=value if final else None,
        model_dump=lambda **kwargs: dict(
            product=product, high=value, available_at=available.isoformat()
        ),
    )


def test_labels_enter_training_and_scoring_only_when_final_and_visible():
    f = forecast(stations=1)
    log = Log([f], dict(receipts=[dict(day=str(DAY), status="live")]))
    first = label(DAY, NOW + timedelta(days=3))
    prelim = label(DAY, NOW, False)
    rows = [prelim, first]

    class Labels:
        def get_climate_issuances(self, station, as_of):
            return [r for r in rows if r.available_at <= as_of]

    assert not any(p.startswith("scores/") for p in scoring.prepare_scores(log, Labels(), NOW))
    out = scoring.prepare_scores(log, Labels(), NOW + timedelta(days=4))
    captured = json.loads(out[f"scores/{DAY}-KNYC.json"])
    assert captured["label"]["product"] == "first"
    log.records["scores"] = [captured]
    rows.append(label(DAY, NOW + timedelta(days=5), product="revision", value=90))
    revised = scoring.prepare_scores(log, Labels(), NOW + timedelta(days=6))
    assert not any(p.startswith("scores/") for p in revised)
    assert any(json.loads(v).get("row", {}).get("product") == "revision" for v in revised.values())


def test_a_label_missing_at_ten_days_is_permanently_missing():
    f = forecast(stations=1)
    log = Log([f], dict(receipts=[dict(day=str(DAY), status="live")]))
    labels = SimpleNamespace(get_climate_issuances=lambda *args: [])
    out = scoring.prepare_scores(log, labels, NOW + timedelta(days=11))
    record = json.loads(out[f"missing/{DAY}-KNYC.json"])
    log.records["missing"] = [record]
    labels.get_climate_issuances = lambda *args: [label(DAY, NOW + timedelta(days=12))]
    assert not any(
        p.startswith("scores/")
        for p in scoring.prepare_scores(log, labels, NOW + timedelta(days=13))
    )


def test_a_failure_before_publication_leaves_the_remote_branch_unchanged_and_exits_unsuccessfully(
    tmp_path,
):
    remote, root = bare(tmp_path)
    old = live.git(remote, "rev-parse", "refs/heads/forecast-log-rehearsal").stdout

    def fail():
        raise RuntimeError("simulated failure")

    with pytest.raises(RuntimeError, match="simulated failure"):
        live.publish(
            root,
            "forecast-log-rehearsal",
            {"forecasts/date.json": b"new"},
            "Publish",
            before_push=fail,
        )
    assert live.git(remote, "rev-parse", "refs/heads/forecast-log-rehearsal").stdout == old


@pytest.mark.parametrize(
    "mode,branch",
    [("live", "forecast-log-rehearsal"), ("dry-run", "forecast-log"), ("replay", "forecast-log")],
)
def test_live_and_dry_run_commands_refuse_each_others_branches(mode, branch):
    with pytest.raises(ValueError, match="refuses"):
        live.check_branch(mode, branch)


def test_branch_pushes_can_only_select_dry_run_even_when_live_is_requested():
    assert live.workflow_mode("push", "refs/heads/phase3-live-log", False) == "dry-run"
    with pytest.raises(ValueError):
        live.workflow_mode("workflow_dispatch", "refs/heads/phase3-live-log", False)


def cohort_log(count=91, mode="live"):
    forecasts = [forecast(DAY + timedelta(days=i)) for i in range(count)]
    receipts = [dict(day=str(f.day), status=mode) for f in forecasts]
    scores = [
        dict(day=str(f.day), station=s.station, difference=-0.1, mode=mode)
        for f in forecasts
        for s in f.stations
    ]
    return Log(forecasts, dict(receipts=receipts, scores=scores))


def test_replay_and_dry_run_outputs_can_never_enter_the_live_cohort():
    with pytest.raises(ValueError, match="90 qualifying"):
        scoring.cohort(cohort_log(mode="replay"))


def test_the_first_ninety_qualifying_dates_wait_for_every_earlier_live_date_to_settle():
    log = cohort_log()
    assert [r["day"] for r in scoring.cohort(log)] == [
        str(DAY + timedelta(days=i)) for i in range(90)
    ]
    log.records["scores"] = log.records["scores"][4:]
    with pytest.raises(ValueError, match="90 qualifying"):
        scoring.cohort(log)
    log.records["missing"] = [
        dict(day=str(DAY), station=s.station, mode="live") for s in log.forecasts[0].stations
    ]
    assert scoring.cohort(log)[0]["day"] == str(DAY + timedelta(days=1))


def test_the_verdict_refuses_early_workflow_and_second_looks(tmp_path, monkeypatch):
    log = cohort_log(89)
    log.root = tmp_path
    with pytest.raises(ValueError):
        scoring.verdict(log, tmp_path / "early")
    assert not list(tmp_path.iterdir())
    log = cohort_log()
    log.root = tmp_path
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(ValueError, match="local"):
        scoring.verdict(log, tmp_path / "runner")
    monkeypatch.delenv("GITHUB_ACTIONS")
    scoring.verdict(log, tmp_path / "result")
    out = json.loads((tmp_path / "result").read_bytes())
    assert out["seed"] == 20261218 and out["resamples"] == 10000 and out["block_length"] == 7
    with pytest.raises(FileExistsError):
        scoring.verdict(log, tmp_path / "another")


def test_the_seed_is_never_rewritten_when_new_daily_rows_are_added(tmp_path):
    payload = gzip.compress(live.encoded(LiveHistoryBatch()), mtime=0)
    live.write_new(tmp_path, {"history/seed.json.gz": payload})
    live.write_new(tmp_path, {"history/days/date.json.gz": payload})
    assert (tmp_path / "history/seed.json.gz").read_bytes() == payload
    assert len(LiveHistoryStore(tmp_path).batches) == 2
    with pytest.raises(FileExistsError):
        live.write_new(tmp_path, {"history/seed.json.gz": b"changed"})


def test_missed_dates_begin_only_after_the_first_confirmed_live_target():
    empty = Log([], {})
    assert live.prepare_missed(empty, DAY) == {}
    begun = Log([], {"start": [{"day": str(DAY)}]})
    out = live.prepare_missed(begun, DAY + timedelta(days=3))
    assert sorted(out) == [f"missed/{DAY + timedelta(days=i)}.json" for i in (1, 2)]


def test_the_workflow_pins_actions_and_grants_only_contents_write():
    import re

    source = Path(".github/workflows/live-log.yml").read_text()
    pins = re.findall(r"uses: .*@([^\s]+)", source)
    assert pins and all(re.fullmatch("[0-9a-f]{40}", pin) for pin in pins)
    assert "permissions: {}" in source and "      contents: write" in source
    assert "cron: '23 18,20,23 * * *'" in source
    assert "dry = event == 'push' or" in source
    assert "workflow_mode(" in source
    assert "verdict(" not in source


def real_check(tmp_path, command):
    import os
    import sys

    root = Path(
        os.environ.get(
            "KWB_LIVE_LOG_ROOT", "/Users/prathik/code/Kalshi-Weather-Bot/state/phase3-live/seed"
        )
    )
    if not (root / "history/seed.json.gz").exists():
        pytest.skip("Real seed oracle also runs on the Linux rehearsal branch")
    result = subprocess.run(
        [
            sys.executable,
            "scripts/live_log_checks.py",
            command,
            "--log",
            str(root),
            "--output",
            str(tmp_path / "check.json"),
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_live_features_equal_historical_features_for_ten_dates_at_every_station(tmp_path):
    real_check(tmp_path, "features")


def test_the_live_path_reproduces_both_frozen_models_for_ten_q4_dates(tmp_path):
    real_check(tmp_path, "predictions")
