"""Required forecast invariants on generated records and validation-only real data."""

import json
import math
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from kwb.forecast.baseline2 import CANDIDATES, Baseline2, IntegerNormalHigh, fit_emos, gaussian_crps
from kwb.forecast.baselines import NoPrediction, decision_time
from kwb.store import Store


class GeneratedStore:
    def __init__(self, nbp, nbs, ndfd, labels):
        self.nbp, self.nbs, self.ndfd, self.labels = nbp, nbs, ndfd, labels

    # Deliberately expose future rows too; the model must apply the cutoff itself.
    def get_nbp_forecasts(self, station, as_of):
        return self.nbp

    def get_nbs_forecasts(self, station, as_of):
        return self.nbs

    def get_forecasts(self, station, as_of):
        return self.ndfd

    def get_climate_highs(self, station, as_of):
        return self.labels


def changed(row, **updates):
    if hasattr(row, "model_copy"):
        return row.model_copy(update=updates)
    return SimpleNamespace(**{**vars(row), **updates})


def generated(count=440):
    nbp, nbs, ndfd, labels = [], [], [], []
    for i in range(count):
        day = date(2020, 1, 1) + timedelta(days=i)
        cutoff = decision_time(day)
        center = round(60 + 15 * math.sin(i / 40))
        bpcycle = cutoff.replace(hour=13)
        bscycle = cutoff.replace(hour=17)
        nbp.append(
            SimpleNamespace(
                station="KNYC",
                target_date=day,
                cycle_at=bpcycle,
                available_at=bpcycle + timedelta(minutes=80),
                txnmn=center,
                txnsd=1 + i % 4,
                txnp5=center + 1,
                header_version="4.0",
                header_version_missing=False,
            )
        )
        nbs.append(
            SimpleNamespace(
                station="KNYC",
                target_date=day,
                cycle_at=bscycle,
                available_at=bscycle + timedelta(minutes=45),
                txn=center + 2,
                tmp_06=center - 2,
                tmp_09=center + i % 6,
                tmp_12=center - 1,
                header_version="4.0",
                header_version_missing=False,
            )
        )
        ndfd.append(
            SimpleNamespace(
                station="KNYC",
                target_date=day,
                filename_time=cutoff - timedelta(minutes=40),
                available_at=cutoff - timedelta(minutes=25),
                native_fahrenheit=center + i % 3 - 1,
                key=str(day),
            )
        )
        labels.append(
            SimpleNamespace(
                target_date=day, available_at=cutoff + timedelta(days=3), label=center + i % 7 - 3
            )
        )
    return GeneratedStore(nbp, nbs, ndfd, labels)


def model(store, config):
    return Baseline2(store, store, store, config)


@pytest.mark.parametrize("config", CANDIDATES, ids=lambda c: c.name)
def test_future_rows_cannot_change_baseline_two_predictions_in_generated_stores(config):
    source = generated()
    day = source.nbp[420].target_date
    cutoff = decision_time(day)
    expected = model(source, config).predict("KNYC", day, cutoff).to_dict()
    altered = GeneratedStore(
        [
            changed(r, txnmn=110, txnp5=110, txnsd=15) if r.available_at > cutoff else r
            for r in source.nbp
        ],
        [
            changed(r, txn=110, tmp_06=110, tmp_09=110, tmp_12=110)
            if r.available_at > cutoff
            else r
            for r in source.nbs
        ],
        [changed(r, native_fahrenheit=110) if r.available_at > cutoff else r for r in source.ndfd],
        [changed(r, label=110) if r.available_at > cutoff else r for r in source.labels],
    )
    visible = GeneratedStore(
        *[
            [r for r in rows if r.available_at <= cutoff]
            for rows in (source.nbp, source.nbs, source.ndfd, source.labels)
        ]
    )
    # Inject unavailable revisions of current and old inputs, not only future target dates.
    altered.nbp.append(
        changed(
            source.nbp[420], available_at=cutoff + timedelta(microseconds=1), txnmn=110, txnp5=110
        )
    )
    altered.nbs.append(
        changed(source.nbs[420], available_at=cutoff + timedelta(microseconds=1), txn=110)
    )
    altered.labels.append(
        changed(source.labels[400], available_at=cutoff + timedelta(microseconds=1), label=110)
    )
    for rows in (altered, visible):
        assert model(rows, config).predict("KNYC", day, cutoff).to_dict() == expected


def test_future_rows_cannot_change_baseline_two_predictions_on_real_validation_dates():
    root = Path("/Users/prathik/code/Kalshi-Weather-Bot")
    if not (root / "data/nbm_text/nbm-manifest.json").exists():
        pytest.skip("Local real-store check; generated cases run in CI")
    horizon = decision_time(date(2024, 10, 23))
    nbm = Store(root / "data/nbm_text").nbm_text_reader("KNYC", horizon)
    forecasts = Store(root / "data/nws_forecasts").forecast_reader("KNYC", horizon)
    climate = Store(root / "data/climate").climate_reader("KNYC", horizon)
    source = GeneratedStore(nbm.nbp, nbm.nbs, forecasts._rows, climate._rows)
    for day in (date(2023, 2, 16), date(2024, 10, 10)):
        cutoff = decision_time(day)
        altered = GeneratedStore(
            [
                changed(r, txnmn=110, txnp5=110, txnsd=15) if r.available_at > cutoff else r
                for r in source.nbp
            ],
            [
                changed(r, txn=110, tmp_06=110, tmp_09=110, tmp_12=110)
                if r.available_at > cutoff
                else r
                for r in source.nbs
            ],
            [
                changed(r, native_fahrenheit=110) if r.available_at > cutoff else r
                for r in source.ndfd
            ],
            [changed(r, high_f=110) if r.available_at > cutoff else r for r in source.labels],
        )
        visible = GeneratedStore(
            *[
                [r for r in rows if r.available_at <= cutoff]
                for rows in (source.nbp, source.nbs, source.ndfd, source.labels)
            ]
        )
        for config in CANDIDATES:
            expected = model(source, config).predict("KNYC", day, cutoff).to_dict()
            assert model(altered, config).predict("KNYC", day, cutoff).to_dict() == expected
            assert model(visible, config).predict("KNYC", day, cutoff).to_dict() == expected


def test_historical_training_inputs_use_the_cycle_visible_at_their_own_decision_time():
    source = generated()
    target = source.nbp[420].target_date
    config = CANDIDATES[0]
    before = model(source, config).predict("KNYC", target, decision_time(target)).to_dict()
    old = source.nbp[400]
    source.nbp.append(
        changed(old, available_at=decision_time(old.target_date) + timedelta(minutes=1), txnp5=100)
    )
    assert model(source, config).predict("KNYC", target, decision_time(target)).to_dict() == before


@pytest.mark.parametrize("config", CANDIDATES, ids=lambda c: c.name)
@pytest.mark.parametrize("missing", ["nbp", "nbs", "ndfd"])
def test_missing_required_target_inputs_produce_no_prediction_without_a_fallback(config, missing):
    source = generated()
    day = source.nbp[-1].target_date
    cutoff = decision_time(day)
    expected = model(source, config).predict("KNYC", day, cutoff).to_dict()
    required = {
        "nbp": config.family in {"raw", "emos"} or config.inputs == ("p50",),
        "nbs": bool(set(config.inputs) & {"txn", "overnight_max", "excess"}),
        "ndfd": "ndfd" in config.inputs,
    }
    setattr(source, missing, getattr(source, missing)[:-1])
    if required[missing]:
        reason = "no visible forecast" if missing == "ndfd" else "missing visible"
        with pytest.raises(NoPrediction, match=reason):
            model(source, config).predict("KNYC", day, cutoff)
    else:
        assert model(source, config).predict("KNYC", day, cutoff).to_dict() == expected


def test_a_missing_training_feature_drops_only_the_candidates_that_use_it():
    source = generated()
    day = source.nbp[-1].target_date
    old = source.nbs[-20]
    without = GeneratedStore(
        source.nbp, [r for r in source.nbs if r is not old], source.ndfd, source.labels
    )
    for config in CANDIDATES:
        before = model(source, config).predict("KNYC", day, decision_time(day))
        after_model = model(without, config)
        after = after_model.predict("KNYC", day, decision_time(day))
        needs_nbs = bool(set(config.inputs) & {"txn", "overnight_max", "excess"})
        if needs_nbs:
            assert after.training_count == before.training_count - 1
            assert {
                "day": str(old.target_date),
                "reason": "missing visible NBS input",
            } in after_model.last_training_ledger
        else:
            assert after.to_dict() == before.to_dict()


def test_printed_version_metadata_cannot_change_any_candidate_prediction():
    source = generated()
    day = source.nbp[-1].target_date
    altered = GeneratedStore(
        [changed(r, header_version=None, header_version_missing=True) for r in source.nbp],
        [changed(r, header_version=None, header_version_missing=True) for r in source.nbs],
        source.ndfd,
        source.labels,
    )
    for config in CANDIDATES:
        assert (
            model(altered, config).predict("KNYC", day, decision_time(day)).to_dict()
            == model(source, config).predict("KNYC", day, decision_time(day)).to_dict()
        )


def emos_training(count=30000, zero_excess=False):
    import numpy as np

    rng = np.random.default_rng(20261216)
    x = rng.normal(0, 3, (count, 3))
    x[:, 2] = 0 if zero_excess else rng.exponential(2, count)
    sd = rng.uniform(1, 7, count)
    mu = 1 + 0.3 * x[:, 0] + 0.6 * x[:, 1] + 0.4 * x[:, 2]
    y = mu + np.exp(0.2 + 0.6 * np.log(sd)) * rng.normal(size=count)
    return [
        dict(
            day=str(date(1900, 1, 1) + timedelta(days=i)),
            txnmn=float(x[i, 0]),
            txn=float(x[i, 1]),
            excess=float(x[i, 2]),
            txnsd=float(sd[i]),
            label=float(y[i]),
        )
        for i in range(count)
    ]


def test_gaussian_crps_matches_independent_numerical_integration():
    from scipy.integrate import quad

    for mean, sd, y in [(0, 1, 0), (65, 3, 62), (-5, 2, 4), (10, 0.2, 9)]:

        def cdf(x, mean=mean, sd=sd):
            return math.erfc((mean - x) / (sd * math.sqrt(2))) / 2

        numerical = quad(lambda x: cdf(x) ** 2, min(y, mean - 12 * sd), y, epsabs=1e-9)[0]
        numerical += quad(lambda x: (1 - cdf(x)) ** 2, y, max(y, mean + 12 * sd), epsabs=1e-9)[0]
        assert gaussian_crps(mean, sd, y) == pytest.approx(numerical, abs=1e-8)


def test_emos_fitting_never_worsens_the_least_squares_start():
    from statistics import fmean

    rows = emos_training(1500)
    features = ("txnmn", "txn", "excess")
    fitted = fit_emos(rows, features)
    assert fitted["fitted_objective"] <= fitted["initial_objective"] + 1e-10
    a, b1, b2, b3, c, d = fitted["parameters"]
    independent = fmean(
        gaussian_crps(
            a + b1 * r["txnmn"] + b2 * r["txn"] + b3 * r["excess"],
            math.exp(c + d * math.log(max(r["txnsd"], 1))),
            r["label"],
        )
        for r in rows
    )
    assert fitted["fitted_objective"] == pytest.approx(independent, abs=1e-10)


def test_emos_recovers_known_coefficients_and_spread_on_generated_data():
    result = fit_emos(emos_training(), ("txnmn", "txn", "excess"))
    expected = (1, 0.3, 0.6, 0.4, 0.2, 0.6)
    assert result["parameters"] == pytest.approx(expected, abs=0.10)
    c, d = result["parameters"][-2:]
    for spread in (1, 2, 4, 7):
        assert math.exp(c + d * math.log(spread)) == pytest.approx(
            math.exp(0.2 + 0.6 * math.log(spread)), rel=0.10
        )


def test_all_zero_excess_keeps_its_coefficient_zero_without_an_exclusion():
    result = fit_emos(emos_training(1000, zero_excess=True), ("txnmn", "txn", "excess"))
    assert result["parameters"][3] == 0 and result["all_zero_excess"]
    assert result["training_count"] == 1000


def test_fitting_is_identical_in_any_prediction_order_and_in_separate_processes(tmp_path):
    source = generated()
    days = [source.nbp[i].target_date for i in (410, 420, 430)]
    instance = model(source, CANDIDATES[-1])
    expected = {str(d): instance.predict("KNYC", d, decision_time(d)).to_dict() for d in days}
    assert {
        str(d): instance.predict("KNYC", d, decision_time(d)).to_dict() for d in reversed(days)
    } == expected
    rows = emos_training(400)
    path = tmp_path / "rows.json"
    path.write_text(json.dumps(rows))
    code = (
        "import json,sys;from kwb.forecast.baseline2 import fit_emos;"
        "r=json.load(open(sys.argv[1]));"
        "print(json.dumps(fit_emos(r,('txnmn','txn','excess')),sort_keys=True))"
    )
    env = {
        **os.environ,
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
    }
    outputs = [
        subprocess.run(
            [sys.executable, "-c", code, str(path)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for _ in range(2)
    ]
    assert outputs[0] == outputs[1]
    assert json.loads(outputs[0]) == json.loads(
        json.dumps(fit_emos(list(reversed(rows)), ("txnmn", "txn", "excess")))
    )


def test_baseline_two_cdfs_obey_the_distribution_contract_and_are_constant_between_integers():
    for spread in (0, 0.1, 2, 10):
        dist = IntegerNormalHigh(65.2, spread, 65, 0)
        assert dist.cdf(-math.inf) == 0 and dist.cdf(math.inf) == 1
        values = [dist.cdf(i / 10) for i in range(300, 1000)]
        assert all(0 <= v <= 1 for v in values) and values == sorted(values)
        for k in range(40, 90):
            assert dist.cdf(k) == dist.cdf(k + 0.01) == dist.cdf(k + 0.999999)
            assert dist.cdf(k) - dist.cdf(k - 1) >= 0
        with pytest.raises(ValueError):
            dist.cdf(math.nan)


def test_selection_refuses_every_target_date_after_october_twenty_third_2024():
    from kwb.eval.baseline2 import run_validation

    with pytest.raises(ValueError, match="validation"):
        run_validation(None, None, None, [date(2024, 10, 24)], datetime.now(UTC), None)


def test_optimizer_nonconvergence_is_a_no_prediction_reason_and_never_a_substitute(monkeypatch):
    from scipy import optimize

    monkeypatch.setattr(
        optimize,
        "minimize",
        lambda *a, **k: SimpleNamespace(success=False, message="deliberate failure"),
    )
    with pytest.raises(NoPrediction, match="did not converge"):
        fit_emos(emos_training(200), ("txnmn",))


def test_successful_baseline_two_predictions_are_frozen_without_labels_and_cannot_be_scored_twice(
    tmp_path,
):
    from kwb.eval.baseline1 import run_test

    class Model:
        last_training_ledger = []

        def predict(self, *args):
            return IntegerNormalHigh(65, 2, 65, 0)

    class Climate:
        def get_climate_highs(self, *args):
            return []

    days = [date(2025, 6, 2), date(2025, 6, 3)]
    result = run_test(Model(), Climate(), days, datetime.now(UTC), tmp_path, "generated-commit")
    assert result["frozen_predictions"] == 2 and result["rows"] == []
    frozen = json.loads((tmp_path / "predictions.json").read_bytes())["predictions"]
    assert [r["day"] for r in frozen] == [str(d) for d in days]
    assert all(IntegerNormalHigh.from_dict(r["distribution"]).mean == 65 for r in frozen)
    with pytest.raises(FileExistsError):
        run_test(Model(), Climate(), days, datetime.now(UTC), tmp_path, "generated-commit")


def test_thirteen_candidates_use_the_exact_approved_centers_inputs_and_calendar_windows():
    assert len(CANDIDATES) == 13 and len({c.name for c in CANDIDATES}) == 13
    assert [c.family for c in CANDIDATES].count("error") == 6
    assert [c.family for c in CANDIDATES].count("raw") == 1
    assert [c.family for c in CANDIDATES].count("emos") == 6
    target = date(2024, 3, 1)
    for config in CANDIDATES:
        assert not config.contains(target, target)
        if config.days:
            assert config.contains(target - timedelta(days=config.days), target)
            assert not config.contains(target - timedelta(days=config.days + 1), target)
    for config in CANDIDATES:
        if config.family == "raw":
            continue
        count = 30 if config.family == "error" else 180
        source = generated(count - 1)
        # The target has fewer than the required count even before label visibility.
        day = source.nbp[-1].target_date
        with pytest.raises(NoPrediction, match="fewer than"):
            model(source, config).predict("KNYC", day, decision_time(day))


def test_analytic_crps_gradients_match_independent_central_differences(monkeypatch):
    import numpy as np
    from scipy import optimize

    original = optimize.minimize

    def checked(fun, start, **options):
        point = start + np.linspace(-0.03, 0.03, len(start))
        _, gradient = fun(point)
        numerical = []
        for index in range(len(point)):
            step = np.zeros_like(point)
            step[index] = 1e-6
            numerical.append((fun(point + step)[0] - fun(point - step)[0]) / 2e-6)
        assert np.allclose(gradient, numerical, rtol=1e-5, atol=1e-6)
        return original(fun, start, **options)

    monkeypatch.setattr(optimize, "minimize", checked)
    fit_emos(emos_training(500), ("txnmn", "txn", "excess"))


def test_raw_nbp_uses_the_served_mean_and_a_one_degree_spread_floor_without_fitting():
    source = generated()
    source.nbp[-1] = changed(source.nbp[-1], txnsd=0)
    day = source.nbp[-1].target_date
    raw_config = next(c for c in CANDIDATES if c.family == "raw")
    result = model(source, raw_config).predict("KNYC", day, decision_time(day))
    assert result.mean == source.nbp[-1].txnmn
    assert result.standard_deviation == 1 and result.training_count == 0
    source.labels = []
    assert (
        model(source, raw_config).predict("KNYC", day, decision_time(day)).to_dict()
        == result.to_dict()
    )


def test_error_candidates_fit_the_sample_mean_and_sample_spread_of_visible_calendar_day_errors():
    from statistics import fmean, stdev

    source = generated()
    day = source.nbp[-1].target_date
    cutoff = decision_time(day)
    lookup = {r.target_date: r for r in source.nbp}
    errors = [
        r.label - lookup[r.target_date].txnp5
        for r in source.labels
        if day - timedelta(days=90) <= r.target_date < day and r.available_at <= cutoff
    ]
    result = model(source, CANDIDATES[0]).predict("KNYC", day, cutoff)
    assert result.training_count == len(errors)
    assert result.mean == source.nbp[-1].txnp5 + fmean(errors)
    assert result.standard_deviation == stdev(errors)


def test_an_optimizer_result_worse_than_its_start_is_rejected_even_if_it_claims_success(
    monkeypatch,
):
    import numpy as np
    from scipy import optimize

    def worsened(fun, start, **options):
        offset = np.zeros_like(start)
        offset[0] = 100
        return SimpleNamespace(success=True, x=start + offset, message="deliberately worse")

    monkeypatch.setattr(optimize, "minimize", worsened)
    with pytest.raises(NoPrediction, match="worsened"):
        fit_emos(emos_training(200), ("txnmn",))


def test_candidate_configs_reject_unknown_fields_and_noninteger_calendar_windows():
    from kwb.forecast.baseline2 import Baseline2Config

    for value in (365.0, True, "365"):
        with pytest.raises(ValueError):
            Baseline2Config("error", ("p50",), value)
    with pytest.raises(ValueError):
        Baseline2Config.from_dict({"family": "error", "inputs": ["p50"], "days": 90, "extra": True})


def test_test_scoring_requires_the_exact_committed_baseline_two_config(tmp_path, monkeypatch):
    from kwb.eval import baseline2 as evaluation

    path = tmp_path / "config.json"
    path.write_bytes(b"committed")

    def git(command, **kwargs):
        if command[1] == "show":
            return SimpleNamespace(stdout=b"committed")
        return SimpleNamespace(stdout="a" * 40 + "\n")

    monkeypatch.setattr(evaluation.subprocess, "run", git)
    assert evaluation.verify_config_commit(path, "chosen") == "a" * 40
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="committed"):
        evaluation.verify_config_commit(path, "chosen")


def test_partial_test_intervals_are_rejected_before_scoring_or_creating_a_marker(tmp_path):
    from kwb.eval.baseline2 import score_test

    with pytest.raises(ValueError, match="entire fixed test interval"):
        score_test(None, None, [date(2025, 1, 1)], datetime.now(UTC), tmp_path, "chosen")
    assert not (tmp_path / "score-started.json").exists()


def test_partial_validation_intervals_cannot_be_used_to_select_a_committed_model(
    tmp_path, monkeypatch
):
    from kwb.eval import baseline2 as evaluation

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "baseline2",
            "select",
            "--nbm-store",
            "unused",
            "--forecast-store",
            "unused",
            "--climate-store",
            "unused",
            "--output",
            str(tmp_path),
            "--start",
            "2021-05-01",
            "--end",
            "2021-05-02",
        ],
    )
    monkeypatch.setattr(
        evaluation,
        "Store",
        lambda *args: pytest.fail("Selection read data before checking its full interval"),
    )
    with pytest.raises(ValueError, match="entire fixed validation interval"):
        evaluation.main()


@pytest.mark.parametrize("command", ["pilot", "select"])
def test_only_full_validation_selection_stops_when_baseline_one_beats_all_candidates(
    command, tmp_path, monkeypatch
):
    from kwb.eval import baseline2 as evaluation

    class PinnedStore:
        def nbm_text_reader(self, *args):
            return None

        def forecast_reader(self, *args):
            return None

        def climate_reader(self, *args):
            return None

    monkeypatch.setattr(evaluation, "Store", lambda *args: PinnedStore())
    monkeypatch.setattr(
        evaluation,
        "run_validation",
        lambda *args: {"selected": CANDIDATES[0].to_dict(), "baseline1_beats_all_candidates": True},
    )
    config = tmp_path / "config.json"
    args = [
        "baseline2",
        command,
        "--nbm-store",
        "unused",
        "--forecast-store",
        "unused",
        "--climate-store",
        "unused",
        "--output",
        str(tmp_path),
        "--config",
        str(config),
    ]
    if command == "pilot":
        args += ["--start", "2021-05-01", "--end", "2021-05-02"]
    monkeypatch.setattr(sys, "argv", args)
    if command == "select":
        with pytest.raises(RuntimeError, match="Baseline 1 has lower validation CRPS"):
            evaluation.main()
    else:
        evaluation.main()
    assert not config.exists()
    assert (tmp_path / "validation.json").exists()
