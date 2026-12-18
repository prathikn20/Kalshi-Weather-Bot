"""Reporting and recovery boundaries use only generated frozen experiments."""

import json
import subprocess
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from kwb.eval import neural_test as module
from kwb.eval.baseline1 import score_prediction
from kwb.forecast.baseline2 import IntegerNormalHigh
from kwb.forecast.baselines import decision_time
from kwb.forecast.neural.config import STATIONS
from kwb.forecast.neural.distributions import IntegerNormalMixture
from kwb.stations import configured
from kwb.store import Store as RealStore
from kwb.store import atomic_json


@pytest.fixture
def experiment(tmp_path, monkeypatch):
    from test_market_comparison import stores

    repo = tmp_path / "repo"
    repo.mkdir()
    protected = ("src/kwb/forecast/frozen.py", "config/neural1.json", "pyproject.toml", "uv.lock")
    for name in protected:
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("original\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "add", *protected], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "Frozen baseline",
        ],
        cwd=repo,
        check=True,
    )
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    monkeypatch.setattr(module, "BASE_COMMIT", commit)
    root = tmp_path / "root"
    output = root / "experiment"
    output.mkdir(parents=True)
    days = (date(2025, 12, 31), date(2026, 1, 1))
    monkeypatch.setattr(module, "TEST_START", days[0])
    monkeypatch.setattr(module, "TEST_END", days[-1])
    as_of = datetime(2026, 12, 17, 22, tzinfo=UTC)
    predictions = []
    sources = {}
    reads = []
    for station in STATIONS:
        source, _, _ = stores(days)
        series = configured()[station]["series"]
        for r in source.get_settlements(series, as_of):
            r.event_ticker = "synthetic"
            r.open_time = decision_time(r.target_date) - timedelta(days=1)
        sources[series] = source
        original = []
        for day in days:
            d = IntegerNormalMixture((1.0,), (70.0,), (3.0,), 70.0, 180)
            predictions.append(
                dict(
                    station=station,
                    day=str(day),
                    as_of=decision_time(day).isoformat(),
                    config_commit=commit,
                    distribution=d.to_dict(),
                )
            )
            if not (station == "KAUS" and day == days[0]):
                original.append(
                    dict(
                        observation=71,
                        **score_prediction(IntegerNormalHigh(70.0, 3.0, 70.0, 180), 71, day),
                    )
                )
        directory = root / (
            "state/phase3-baseline2/pr2-test"
            if station == "KNYC"
            else f"state/phase3-cities/test/{station}"
        )
        atomic_json(directory / "report.json", dict(rows=original))
        atomic_json(
            directory / "frozen-manifest.json",
            dict(files={"report.json": module.sha(directory / "report.json")}),
        )
        if station == "KNYC":
            for key in ("a", "b"):
                atomic_json(
                    root / f"state/phase3-baseline2/pr2-comparisons/gate-{key}.json",
                    dict(passed=True),
                )
        else:
            atomic_json(
                root / f"state/phase3-cities/gates/{station}.json",
                dict(a=dict(passed=True), b=dict(passed=True)),
            )
    for station in STATIONS:
        cohort = dict(rows=[dict(day=str(d)) for d in days], ledger=[], run_time=as_of.isoformat())
        if station == "KNYC":
            atomic_json(
                root / "state/phase3-baseline2/pr2-comparisons/comparisons.json",
                dict(b_collected=cohort, c_candles=cohort),
            )
        else:
            atomic_json(
                root / f"state/phase3-cities/comparisons/{station}.json",
                dict(collected=cohort, candles=cohort),
            )
    atomic_json(output / "predictions.json", dict(config_commit=commit, predictions=predictions))
    digest = module.sha(output / "predictions.json")
    monkeypatch.setattr(module, "FROZEN_SHA", digest)
    atomic_json(
        output / "frozen-manifest.json",
        dict(config_commit=commit, files={"predictions.json": digest}),
    )
    atomic_json(output / "prediction-ledger.json", dict(rows=[]))
    atomic_json(output / "epochs.json", {})
    claim = root / "state/phase3-neural/registry/test-started.json"
    atomic_json(claim, dict(config_commit=commit, output=str(output), started_at=as_of.isoformat()))
    (output / "predictions.json").chmod(0o444)

    class Data:
        def __init__(self, path):
            self.path = path

        def get_frozen_predictions(self, station, cutoff):
            return RealStore(self.path).get_frozen_predictions(station, cutoff)

        def get_climate_highs(self, station, cutoff):
            reads.append(("labels", cutoff))
            assert cutoff == as_of
            return [
                SimpleNamespace(
                    target_date=d, label=None if station == "KNYC" and d == days[-1] else 71
                )
                for d in days
            ]

        def get_settlements(self, series, cutoff):
            reads.append(("settlements", cutoff))
            assert cutoff == as_of
            return sources[series].get_settlements(series, cutoff)

        def get_observed_target_dates(self, series, cutoff):
            assert cutoff == as_of
            return list(days)

        def get_market_snapshots(self, series, cutoff):
            return sources[series].get_market_snapshots(series, cutoff)

        def get_event_candles(self, series, day, cutoff):
            return [
                SimpleNamespace(
                    ticker=r.ticker,
                    yes_bid_dollars="0.10",
                    yes_ask_dollars="0.14",
                    end_period_at=cutoff - timedelta(minutes=1),
                    available_at=cutoff,
                )
                for r in sources[series].get_settlements(series, as_of)
                if r.target_date == day
            ]

    monkeypatch.setattr(module, "Store", Data)

    class Guard:
        def __init__(self, *args):
            pass

        def check(self, *args):
            pass

    monkeypatch.setattr(module, "Resources", Guard)
    return SimpleNamespace(
        root=root,
        output=output,
        repo=repo,
        commit=commit,
        as_of=as_of,
        claim=claim,
        digest=digest,
        reads=reads,
    )


def test_cli_label_and_paired_comparison_exclusions_are_retained_under_distinct_names(experiment):
    e = experiment
    result = module.finalize(e.root, e.output, e.commit, e.as_of)
    assert result["cli_label_ledger"] == [
        dict(station="KNYC", day="2026-01-01", reason="final CLI label unavailable")
    ]
    assert result["ledger"] == [
        dict(station="KAUS", day="2025-12-31", reason="no frozen baseline CLI score")
    ]


def test_the_entire_finalize_step_writes_valid_checksummed_reports_on_generated_predictions(
    experiment,
):
    e = experiment
    result = module.finalize(e.root, e.output, e.commit, e.as_of)
    assert len(result["primary"]["daily"]) == 2
    assert all(abs(r["difference"]) < 1e-12 for r in result["paired"])
    comparisons = json.loads((e.output / "exploratory.json").read_bytes())
    assert set(comparisons["reports"]) == {"collected", "candles"}
    for station in STATIONS:
        for cohort in ("collected", "candles"):
            assert comparisons["reports"][cohort][station]["summary"]["days_scored"] == 2
    assert comparisons["blend"]["selection"]["dates"] == 1
    assert len(comparisons["blend"]["evaluation"]["daily"]) == 1
    manifest = json.loads((e.output / "final-manifest.json").read_bytes())
    for name, digest in manifest["files"].items():
        assert module.sha(e.output / name) == digest
        json.loads((e.output / name).read_bytes())


@pytest.mark.parametrize(
    "changed",
    (
        "prediction",
        "forecast",
        "report",
        "exploratory",
        "final-manifest",
        "claim",
        "claim_commit",
        "manifest",
    ),
)
def test_recovery_refuses_changed_predictions_changed_forecast_existing_results_and_missing_claims(
    experiment, changed
):
    e = experiment
    if changed == "prediction":
        (e.output / "predictions.json").chmod(0o644)
        with (e.output / "predictions.json").open("a") as f:
            f.write(" ")
    elif changed == "forecast":
        (e.repo / "src/kwb/forecast/frozen.py").write_text("changed\n")
    elif changed in ("report", "exploratory", "final-manifest"):
        atomic_json(e.output / (changed + ".json"), {})
    elif changed == "claim_commit":
        doc = json.loads(e.claim.read_bytes())
        doc["config_commit"] = "wrong"
        atomic_json(e.claim, doc)
    elif changed == "manifest":
        doc = json.loads((e.output / "frozen-manifest.json").read_bytes())
        doc["files"]["predictions.json"] = "wrong"
        atomic_json(e.output / "frozen-manifest.json", doc)
    else:
        e.claim.rename(e.claim.with_suffix(".preserved"))
    with pytest.raises(ValueError):
        module.recover(e.root, e.output, repo=e.repo)
    assert not (e.output / "recovery-started.json").exists()


def test_a_second_recovery_is_refused_even_when_the_first_attempt_did_not_publish_a_report(
    experiment, monkeypatch
):
    e = experiment

    def failed(*args, **kwargs):
        raise RuntimeError("deliberate finalization interruption")

    monkeypatch.setattr(module, "finalize", failed)
    with pytest.raises(RuntimeError, match="interruption"):
        module.recover(e.root, e.output, repo=e.repo)
    with pytest.raises(ValueError, match="already started"):
        module.recover(e.root, e.output, repo=e.repo)
    assert e.claim.exists()


def test_recovery_never_loads_models_fits_predicts_or_writes_frozen_predictions(
    experiment, monkeypatch
):
    from kwb.forecast.neural import training

    e = experiment

    def forbidden(*args, **kwargs):
        raise AssertionError("Recovery touched model or prediction code")

    for name in ("NeuralForecaster", "setup", "freeze_predictions"):
        monkeypatch.setattr(module, name, forbidden)
    monkeypatch.setattr(training, "fit_ensemble", forbidden)
    monkeypatch.setattr(training, "load_network", forbidden)
    real_write = module.atomic_json

    def checked(path, value):
        assert path != e.output / "predictions.json"
        return real_write(path, value)

    monkeypatch.setattr(module, "atomic_json", checked)
    before = (e.output / "predictions.json").stat()
    module.recover(e.root, e.output, repo=e.repo)
    after = (e.output / "predictions.json").stat()
    assert before.st_mtime_ns == after.st_mtime_ns
    assert module.sha(e.output / "predictions.json") == e.digest
    assert e.claim.exists() and (e.output / "recovery-started.json").exists()
    assert e.reads and all(t == e.as_of for _, t in e.reads)


@pytest.mark.parametrize("observation", (65, 69, 71, 78))
def test_one_component_rehearsal_scores_match_the_frozen_baseline_integration_bounds(observation):
    old = IntegerNormalHigh(70.0, 3.0, 70.0, 180)
    values = IntegerNormalMixture((1.0,), (70.0,), (3.0,), 70.0, 180).to_dict()
    new = module.scoring_distribution(values)
    day = date(2026, 1, 1)
    assert (
        abs(
            score_prediction(new, observation, day)["crps"]
            - score_prediction(old, observation, day)["crps"]
        )
        < 1e-12
    )


def test_finalization_keeps_the_published_collected_cohort_without_adding_dates(
    experiment, monkeypatch
):
    e = experiment
    monkeypatch.setattr(module, "TEST_END", date(2026, 1, 2))
    module.finalize(e.root, e.output, e.commit, e.as_of)
    reports = json.loads((e.output / "exploratory.json").read_bytes())["reports"]["collected"]
    assert all(r["ledger"] == [] and r["summary"]["days_scored"] == 2 for r in reports.values())
