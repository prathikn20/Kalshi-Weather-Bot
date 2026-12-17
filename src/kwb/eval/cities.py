"""Fixed city recipes, quote-only gates and task-wide one-shot test accounting."""

import argparse
import hashlib
import json
import os
import subprocess
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from statistics import fmean

from kwb.eval import blend, candle_comparison, market_comparison
from kwb.eval.baseline1 import (
    TEST_END,
    TEST_START,
    VALIDATION_END,
    VALIDATION_START,
    dates,
    score_prediction,
    summarize,
)
from kwb.eval.baseline2 import score_test
from kwb.forecast.baseline2 import Baseline2, Baseline2Config, IntegerNormalHigh
from kwb.forecast.baselines import Baseline1, Baseline1Config, NoPrediction, decision_time
from kwb.ops.cities_data import CITIES
from kwb.parse.settlements import exception_events
from kwb.stations import configured
from kwb.store import Store, atomic_json

RECIPE_SHA256 = "d660373bd6459d2b4e8057728c2b602f7ffb88d09c6ebbd9586780d16c8681c4"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def analysis_source_digest():
    root = Path("src/kwb")
    content = {str(p.relative_to(root)): sha(p) for p in sorted(root.rglob("*.py"))}
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def fixed_models(root, station, horizon, now):
    if sha(Path("config/baseline2.json")) != RECIPE_SHA256:
        raise ValueError("The approved frozen Baseline 2 recipe changed")
    forecasts = Store(root / "data/nws_forecasts").forecast_reader(station, horizon)
    climate = Store(root / "data/climate").climate_reader(station, now)
    nbm = Store(root / "data/nbm_text").nbm_text_reader(station, horizon)
    one = Baseline1Config(**json.loads(Path("config/baseline1.json").read_bytes())["selected"])
    two = Baseline2Config.from_dict(
        json.loads(Path("config/baseline2.json").read_bytes())["selected"]
    )
    return dict(
        baseline1=Baseline1(forecasts, climate, one),
        baseline2=Baseline2(nbm, forecasts, climate, two),
    ), climate


def surviving_inputs(root):
    summary = json.loads((root / "state/phase3-cities/input-coverage.json").read_bytes())["summary"]
    survivors = [s for s in CITIES if not summary[s]["unusable"]]
    if len(CITIES) - len(survivors) > 2:
        raise ValueError("STOP: more than two input-unusable cities")
    return survivors


def validation_sanity(root):
    state = root / "state/phase3-cities"
    now = datetime.now(UTC)
    result = {}
    for station in surviving_inputs(root):
        path = state / "validation" / (station + ".json")
        if path.exists():
            prior = json.loads(path.read_bytes())
            if prior["recipe_sha256"] != RECIPE_SHA256 or prior["baseline1_sha256"] != sha(
                Path("config/baseline1.json")
            ):
                raise ValueError("Validation recipe changed")
            result[station] = prior["summary"]
            continue
        models, climate = fixed_models(root, station, decision_time(VALIDATION_END), now)
        labels = {r.target_date: r for r in climate.get_climate_highs(station, now)}
        rows = {name: [] for name in models}
        ledger, prediction_ledgers = [], {name: [] for name in models}
        training_ledgers, zero_excess_fits = {}, 0
        for day in dates(VALIDATION_START, VALIDATION_END):
            predictions = {}
            for name, model in models.items():
                try:
                    predictions[name] = model.predict(station, day, decision_time(day))
                    zero_excess_fits += int(getattr(predictions[name], "all_zero_excess", False))
                except NoPrediction as error:
                    prediction_ledgers[name].append(dict(day=str(day), reason=str(error)))
                training_ledgers.setdefault(str(day), {})[name] = list(model.last_training_ledger)
            label = labels.get(day)
            if label is None or label.label is None:
                ledger.append(dict(day=str(day), reason="final CLI label unavailable"))
            elif len(predictions) != len(models):
                ledger.append(dict(day=str(day), reason="both fixed recipes do not predict"))
            else:
                for name, dist in predictions.items():
                    rows[name].append(score_prediction(dist, label.label, day))
        summary = {name: summarize(values, ledger) for name, values in rows.items()}
        if any(not values for values in rows.values()):
            raise ValueError("STOP: no common validation sanity dates")
        atomic_json(
            path,
            dict(
                station=station,
                recipe_sha256=sha(Path("config/baseline2.json")),
                baseline1_sha256=sha(Path("config/baseline1.json")),
                rows=rows,
                summary=summary,
                ledger=ledger,
                prediction_ledgers=prediction_ledgers,
                training_ledgers=training_ledgers,
                all_zero_excess_fits=zero_excess_fits,
                label_as_of=now.isoformat(),
                selection_performed=False,
            ),
        )
        result[station] = summary
        print(
            station, json.dumps({name: r["mean_crps"] for name, r in summary.items()}), flush=True
        )
    atomic_json(state / "validation-sanity.json", dict(cities=result, selection_performed=False))


def write_config(root):
    state = root / "state/phase3-cities"
    validation = state / "validation-sanity.json"
    sanity = json.loads(validation.read_bytes())
    stations = surviving_inputs(root)
    if set(sanity["cities"]) != set(stations) or sanity["selection_performed"]:
        raise ValueError("Complete fixed-recipe validation sanity must precede configuration")
    if sha(Path("config/baseline2.json")) != RECIPE_SHA256:
        raise ValueError("The approved recipe changed before configuration")
    config = dict(
        configured_cities={s: configured()[s]["series"] for s in CITIES},
        stations=stations,
        input_exclusions={
            s: "union of missing required inputs reaches 103 of 2054 dates"
            for s in CITIES
            if s not in stations
        },
        recipe="config/baseline2.json",
        recipe_sha256=RECIPE_SHA256,
        recipe_selection=json.loads(Path("config/baseline2.json").read_bytes())["selected"],
        validation_sanity_sha256=sha(validation),
        validation=[str(VALIDATION_START), str(VALIDATION_END)],
        test=[str(TEST_START), str(TEST_END)],
        weight_fitting=[str(blend.TUNE_START), str(blend.TUNE_END)],
        evaluation=[str(blend.EVAL_START), str(blend.EVAL_END)],
        weight_grid=[k / 100 for k in range(101)],
        ties="smaller weight",
        station_training=(
            "separate own-station history, all earlier visible days, no selection or pooling"
        ),
        decision="18:00 UTC on target day minus one",
        climate_day="local standard midnight to midnight all year",
        overnight="max three-hourly NBS TMP with climate-day start <= valid time <= D12Z",
        ndfd_availability="filename time plus measured 900 seconds",
        nbm_availability="S3 LastModified plus five minutes",
        cli_availability="product issue plus 24 hours; final only after own climate-day end",
        equal_date_weight=True,
        within_date="mean of available aligned surviving cities",
        fitting_minimum_cities=1,
        evaluation_minimum_cities=3,
        shared_panel=(
            "same date/city/brackets/settlement for model, market, blend, uniform and control"
        ),
        probability_tolerance=1e-9,
        uniform=(
            "exactly 1/6 in each of six brackets; separately chosen weight by the same procedure"
        ),
        primary=(
            "blend minus market Brier on evaluation dates; weather "
            "information also needs blend minus control CI < 0"
        ),
        zero_model_weight="no added information",
        primary_verdict=(
            "upper < 0 adds information; lower > 0 blending hurts; "
            "otherwise no added information shown"
        ),
        primary_interval_percentage=(
            "original bounds divided by date-weighted mean market Brier times 100; not a ratio CI"
        ),
        bootstrap=dict(
            method="circular blocks of scored dates",
            block_length=7,
            resamples=10000,
            seed=20261216,
            model_market_seed=20261215,
            interval="2.5 and 97.5 percentiles, shared interpolation",
        ),
        p_values=dict(
            two_sided="(1+count(abs(m_b-mu)>=abs(mu)))/10001",
            negative_one_sided="(1+count(m_b-mu<=mu))/10001",
            all_zero=1,
        ),
        holm=dict(
            method="sorted stepdown Bonferroni, cumulative maximum capped at one",
            families=[
                "candle Brier",
                "collected Brier",
                "candle RPS secondary",
                "collected RPS secondary",
                "per-city blend conjunction secondary",
            ],
            members="surviving new cities only",
            alpha=0.05,
            directional_claim="adjusted p <= .05 AND appropriate unadjusted 95 percent CI sign",
            secondary_conjunction=(
                "maximum of negative-direction p-values against market and uniform control"
            ),
        ),
        nyc=(
            "exact legacy replay and description only; excluded from "
            "every new-city family and primary test"
        ),
        gates=dict(
            a=(
                "quote-only shared collected eligibility, all market-valid "
                "collected dates independent of model predictions"
            ),
            a_reference="six brackets on each eligible date",
            b_minimum=500,
            minimum_match=0.95,
            timing="both gates pass before any city candle scoring",
            support="all observed dates, including gate-only dates",
        ),
        exclusions=dict(
            input_union_threshold=103,
            input_dates=2054,
            max_distinct_dropped_cities=2,
            disk_cap_bytes=8_000_000_000,
            minimum_free_bytes=12_000_000_000,
            native_fahrenheit_per_station=10,
        ),
        kalshi_429=(
            "first archive and shared 30-minute pause, then two-second "
            "spacing; second stops Kalshi and PR2"
        ),
        one_shot="persistent task-wide exclusive station registry independent of output directory",
        freezing=(
            "all successful city predictions persisted before any "
            "scoring-label lookup; checksum and read-only files"
        ),
        descriptions=[
            "market Brier by city and quarter",
            "observation minus model center by city and quarter",
            "observation minus model center before/from 2026-05-05",
            "exclusions by city and reason",
        ],
    )
    path = Path("config/cities.json")
    if path.exists():
        raise FileExistsError("Never rewrite the frozen city rules")
    atomic_json(path, config)


def claim_city(registry, station, output, commit):
    if station not in CITIES:
        raise ValueError("Only new configured cities may receive a test look")
    registry.mkdir(parents=True, exist_ok=True)
    analysis = registry / "analysis.json"
    try:
        with analysis.open("x") as stream:
            json.dump(dict(analysis_commit=commit), stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if json.loads(analysis.read_bytes())["analysis_commit"] != commit:
            raise ValueError(
                "Analysis source cannot change after the first city test look"
            ) from None
    # Registry location is task-wide, independent of each caller's output path.
    path = registry / (station + ".json")
    with path.open("x") as stream:
        json.dump(
            dict(
                station=station,
                output=str(output.resolve()),
                analysis_commit=commit,
                started_at=datetime.now(UTC).isoformat(),
            ),
            stream,
        )
        stream.flush()
        os.fsync(stream.fileno())


def verify_config(commit):
    path = Path("config/cities.json")
    expected = subprocess.check_output(["git", "show", commit + ":config/cities.json"])
    if expected != path.read_bytes():
        raise ValueError("Cities rules differ from the committed configuration")
    config = json.loads(expected)
    if (
        config["recipe_sha256"] != RECIPE_SHA256
        or sha(Path("config/baseline2.json")) != RECIPE_SHA256
    ):
        raise ValueError("Frozen Baseline 2 recipe differs from the city configuration")
    subprocess.run(
        ["git", "diff", "--exit-code", commit, "--", "src/kwb", "config"],
        check=True,
        capture_output=True,
    )
    if subprocess.check_output(
        ["git", "status", "--porcelain", "--", "src/kwb", "config"], text=True
    ).strip():
        raise ValueError("Source and configuration must be fully committed before test scoring")
    return config


def run_gates(root):
    state = root / "state/phase3-cities"
    marker = json.loads((state / "config-commit.json").read_bytes())
    committed = subprocess.check_output(["git", "show", marker["commit"] + ":config/cities.json"])
    if committed != Path("config/cities.json").read_bytes():
        raise ValueError("Committed city rules must precede gates")
    if (
        not (state / "validation-sanity.json").exists()
        or not (state / "candle-publication-complete.json").exists()
    ):
        raise ValueError("Validation and complete candle publication must precede gates")
    now = datetime.now(UTC)
    metadata = json.loads((state / "candle-request-plan.json").read_bytes())["metadata"]
    snapshots = Store(root / "data/kalshi")
    candles = Store(root / "data/kalshi_candles_cities")
    exceptions = exception_events(Path("config/settlement_exceptions.csv"))
    dropped = {s: "input-unusable" for s in CITIES if s not in surviving_inputs(root)}
    eligibility = {}
    for station in surviving_inputs(root):
        series = configured()[station]["series"]
        observed = snapshots.get_observed_target_dates(series, now)
        reference = market_comparison.collected_reference_quotes(
            snapshots, observed, now, exceptions, series=series
        )
        a = candle_comparison.agreement_gate_a(reference["rows"], candles, series=series)
        b = candle_comparison.agreement_gate_b(
            observed,
            snapshots,
            candles,
            {t: m for t, m in metadata.items() if m["station"] == station},
            series=series,
        )
        atomic_json(state / "gates" / (station + ".json"), dict(reference=reference, a=a, b=b))
        eligibility[station] = dict(
            a=a["passed"], b=b["passed"], passed=a["passed"] and b["passed"]
        )
        if not eligibility[station]["passed"]:
            dropped[station] = "candle agreement gate failed"
        print(
            station,
            "A",
            a["matched"],
            a["total"],
            "B",
            b["matched"],
            b["total"],
            eligibility[station]["passed"],
            flush=True,
        )
    report = dict(cities=eligibility, dropped=dropped, audit_cutoff=now.isoformat())
    atomic_json(state / "city-eligibility.json", report)
    if len(dropped) > 2:
        raise ValueError("STOP: more than two distinct cities are input-unusable or gate-failed")
    return report


def gated_city_call(a, b, callback):
    return candle_comparison.score_after_gates(a, b, callback)


def score_city(root, station, output, commit):
    """The task-wide claim precedes model construction and every scoring call."""
    claim_city(root / "state/phase3-cities/scoring-registry", station, output, commit)
    now = datetime.now(UTC)
    models, climate = fixed_models(root, station, decision_time(TEST_END), now)
    return score_test(
        models["baseline2"],
        climate,
        dates(TEST_START, TEST_END),
        now,
        output,
        commit,
        station=station,
    )


def score_cities(root, commit):
    config = verify_config(commit)
    state = root / "state/phase3-cities"
    eligibility = json.loads((state / "city-eligibility.json").read_bytes())
    if len(eligibility["dropped"]) > 2:
        raise ValueError("STOP: cumulative city drop allowance exceeded")
    proof = json.loads((state / "nyc-comparison-replay/proof.json").read_bytes())
    if not proof["passed"] or proof["source_digest"] != analysis_source_digest():
        raise ValueError(
            "NYC exact comparison replay must pass on the final source before test scoring"
        )
    if sha(state / "validation-sanity.json") != config["validation_sanity_sha256"]:
        raise ValueError("Validation sanity changed after the city rules were committed")
    for station in config["stations"]:
        if station in eligibility["dropped"]:
            continue
        gates = json.loads((state / "gates" / (station + ".json")).read_bytes())
        output = state / "test" / station
        manifest_path = output / "frozen-manifest.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_bytes())
            if manifest["config_commit"] != commit or any(
                sha(output / name) != digest for name, digest in manifest["files"].items()
            ):
                raise ValueError("Completed city prediction integrity changed")
            print(station, "completed frozen run retained without scoring", flush=True)
            continue

        def score(station=station, output=output):
            return score_city(root, station, output, commit)

        report = gated_city_call(gates["a"], gates["b"], score)
        print(station, report["frozen_predictions"], "frozen predictions", flush=True)


def descriptive_errors(report):
    groups = defaultdict(list)
    for row in report["rows"]:
        day = date.fromisoformat(row["day"])
        groups[f"{day.year}-Q{(day.month - 1) // 3 + 1}"].append(row["corrected_error"])
        groups["before 2026-05-05" if day < date(2026, 5, 5) else "from 2026-05-05"].append(
            row["corrected_error"]
        )
    return {
        name: dict(days=len(values), mean_observation_minus_center=fmean(values))
        for name, values in groups.items()
    }


def nyc_description(root):
    legacy = json.loads(
        (root / "state/phase3-baseline2/pr2-comparisons/comparisons.json").read_bytes()
    )
    history = legacy["c_candles"]
    panel = [
        dict(
            day=r["day"],
            station="KNYC",
            settled_key=r["settled_key"],
            model=r["model_probabilities"],
            market=r["market_probabilities"],
        )
        for r in history["rows"]
    ]
    fitted = blend.experiment(panel, min_cities=1, descriptive=True)
    evaluated = fitted["evaluation"]
    return dict(
        already_seen=True,
        excluded_from_primary=True,
        excluded_from_holm=True,
        inferential_claim=False,
        model_weight=fitted["selection"]["weight"],
        uniform_weight=fitted["control_selection"]["weight"],
        evaluation_dates=len(evaluated["daily"]),
        evaluation_mean_brier={
            name: fmean(r[name] for r in evaluated["daily"])
            for name in ("model", "market", "blend", "control")
        },
        original_model_market=history["summary"],
        quarters_descriptive=history["quarters_descriptive"],
    )


def analyze(root, commit):
    config = verify_config(commit)
    state = root / "state/phase3-cities"
    eligibility = json.loads((state / "city-eligibility.json").read_bytes())
    stations = [s for s in config["stations"] if s not in eligibility["dropped"]]
    reports = {cohort: {} for cohort in ("collected", "candles")}
    errors, quarter_markets, fit_diagnostics = {}, {}, {}
    snapshots, candles = Store(root / "data/kalshi"), Store(root / "data/kalshi_candles_cities")
    exceptions = exception_events(Path("config/settlement_exceptions.csv"))
    now = datetime.now(UTC)
    for station in stations:
        output = state / "test" / station
        manifest = json.loads((output / "frozen-manifest.json").read_bytes())
        if manifest["config_commit"] != commit or any(
            sha(output / name) != digest for name, digest in manifest["files"].items()
        ):
            raise ValueError("Frozen prediction integrity or analysis commit mismatch")
        series = configured()[station]["series"]
        gates = json.loads((state / "gates" / (station + ".json")).read_bytes())
        observed = snapshots.get_observed_target_dates(series, now)
        start = max(TEST_START, min(observed)) if observed else TEST_END
        collected = market_comparison.collected_comparison(
            snapshots,
            Store(output),
            dates(start, TEST_END),
            now,
            exceptions,
            station=station,
            series=series,
            distribution_loader=IntegerNormalHigh.from_dict,
        )
        history = candle_comparison.run_history(
            candles,
            snapshots,
            Store(output),
            gates["a"],
            gates["b"],
            run_time=now,
            start=TEST_START,
            end=TEST_END,
            exceptions=exceptions,
            station=station,
            series=series,
            distribution_loader=IntegerNormalHigh.from_dict,
        )
        reports["collected"][station], reports["candles"][station] = collected, history
        errors[station] = descriptive_errors(json.loads((output / "report.json").read_bytes()))
        frozen = Store(output).get_frozen_predictions(station, now)
        fit_diagnostics[station] = dict(
            successful_predictions=len(frozen),
            all_zero_excess_fits=sum(r["distribution"]["all_zero_excess"] for r in frozen),
        )
        quarter_markets[station] = {}
        for cohort, current in (("collected", collected), ("candles", history)):
            groups = defaultdict(list)
            for row in current["rows"]:
                day = date.fromisoformat(row["day"])
                groups[f"{day.year}-Q{(day.month - 1) // 3 + 1}"].append(row["market_brier"])
            quarter_markets[station][cohort] = {
                q: dict(days=len(values), market_brier=fmean(values))
                for q, values in groups.items()
            }
        atomic_json(
            state / "comparisons" / (station + ".json"), dict(collected=collected, candles=history)
        )
    panel = blend.aligned_panel(reports["candles"], stations)
    result = dict(
        analysis_commit=commit,
        stations=stations,
        exclusions=eligibility["dropped"],
        a={cohort: blend.adjust_model_market(rs, stations) for cohort, rs in reports.items()},
        primary=blend.experiment(panel),
        secondary=blend.secondary(panel, stations),
        errors_descriptive=errors,
        fit_diagnostics=fit_diagnostics,
        nyc_descriptive=nyc_description(root),
        market_brier_by_quarter_descriptive=quarter_markets,
        panel=panel,
    )
    atomic_json(state / "multi-city-results.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("validation", "write-config", "gates", "score", "analyze")
    )
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--commit")
    args = parser.parse_args()
    if args.command in {"score", "analyze"} and not args.commit:
        parser.error("Scoring and analysis require --commit")
    if args.command == "validation":
        validation_sanity(args.root)
    elif args.command == "write-config":
        write_config(args.root)
    elif args.command == "gates":
        run_gates(args.root)
    elif args.command == "score":
        score_cities(args.root, args.commit)
    else:
        analyze(args.root, args.commit)


if __name__ == "__main__":
    main()
