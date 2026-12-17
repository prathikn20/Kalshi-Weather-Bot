"""Predeclared date-weighted blend experiment; no fitting of weather models."""

from collections import defaultdict
from datetime import date, timedelta
from math import isfinite
from statistics import fmean

from kwb.eval import market_comparison as common
from kwb.eval.scoring import brier_score

TUNE_START = date(2024, 10, 24)
TUNE_END = date(2025, 12, 31)
EVAL_START = date(2026, 1, 1)
EVAL_END = date(2026, 12, 14)
SEED = 20261216


def holm_adjust(values):
    if any(not isfinite(p) or not 0 <= p <= 1 for p in values):
        raise ValueError("Invalid p-value")
    result = [0.0] * len(values)
    previous = 0.0
    for rank, index in enumerate(sorted(range(len(values)), key=lambda i: values[i])):
        previous = max(previous, min(1.0, (len(values) - rank) * values[index]))
        result[index] = previous
    return result


def inference(values, *, seed=SEED, resamples=10000):
    if not values:
        return dict(mean_difference=None, interval_95=None, p_two_sided=None, p_negative=None)
    means = common.circular_block_means(values, resamples=resamples, seed=seed, block_length=7)
    mu = fmean(values)
    return dict(
        mean_difference=mu,
        interval_95=[common.percentile(means, 0.025), common.percentile(means, 0.975)],
        p_two_sided=(1 + sum(abs(m - mu) >= abs(mu) for m in means)) / (resamples + 1),
        p_negative=(1 + sum(m - mu <= mu for m in means)) / (resamples + 1),
        seed=seed,
        resamples=resamples,
        block_length=7,
    )


def aligned_panel(reports, stations):
    if "KNYC" in stations:
        raise ValueError("KNYC cannot enter the new-city experiment")
    if len(set(stations)) != len(stations) or set(reports) != set(stations):
        raise ValueError("Reports must cover exactly the surviving new cities")
    result, identities = [], set()
    for station in sorted(stations):
        for row in reports[station]["rows"]:
            day = date.fromisoformat(row["day"])
            if not TUNE_START <= day <= EVAL_END:
                raise ValueError("Gate-only or other out-of-test date entered the panel")
            identity = row["day"], station
            if identity in identities:
                raise ValueError("Duplicate station/date in the aligned panel")
            identities.add(identity)
            tickers = [b["ticker"] for b in row["brackets"]]
            model, market = row["model_probabilities"], row["market_probabilities"]
            if (
                len(tickers) != 6
                or len(set(tickers)) != 6
                or set(model) != set(tickers)
                or set(market) != set(tickers)
            ):
                raise ValueError("Model and market must share the same six brackets")
            # Shared scoring performs the exact finite/range/sum checks.
            for probabilities in (model, market):
                brier_score(probabilities, row["settled_key"])
            result.append(
                dict(
                    day=row["day"],
                    station=station,
                    settled_key=row["settled_key"],
                    model=dict(model),
                    market=dict(market),
                )
            )
    return sorted(result, key=lambda r: (r["day"], r["station"]))


def blend_probabilities(model, market, weight):
    if set(model) != set(market) or len(model) != 6 or not 0 <= weight <= 1:
        raise ValueError("Invalid aligned blend inputs")
    probabilities = (
        dict(market)
        if model == market
        else {t: weight * model[t] + (1 - weight) * market[t] for t in market}
    )
    # Validate inputs too; a zero weight cannot conceal an invalid model vector.
    arbitrary_label = next(iter(market))
    for values in (model, market, probabilities):
        brier_score(values, arbitrary_label)
    return probabilities


def row_scores(row, model_weight, uniform_weight):
    model, market = row["model"], row["market"]
    uniform = {t: 1 / 6 for t in market}
    probabilities = dict(
        model=model,
        market=market,
        uniform=uniform,
        blend=blend_probabilities(model, market, model_weight),
        control=blend_probabilities(uniform, market, uniform_weight),
    )
    if any(set(p) != set(market) for p in probabilities.values()):
        raise ValueError("A method changed the aligned brackets")
    return {name: brier_score(p, row["settled_key"]) for name, p in probabilities.items()}


def choose_weight(panel, *, uniform=False):
    training = [r for r in panel if TUNE_START <= date.fromisoformat(r["day"]) <= TUNE_END]
    if not training:
        raise ValueError("No aligned weight-fitting dates")
    losses = []
    for k in range(101):
        by_date = defaultdict(list)
        weight = k / 100
        for row in training:
            model = {t: 1 / 6 for t in row["market"]} if uniform else row["model"]
            probabilities = blend_probabilities(model, row["market"], weight)
            by_date[row["day"]].append(brier_score(probabilities, row["settled_key"]))
        losses.append(fmean(fmean(values) for _, values in sorted(by_date.items())))
    index = min(range(101), key=lambda k: (losses[k], k))
    return dict(
        weight=index / 100,
        mean_brier=losses[index],
        grid_losses=losses,
        first_date=min(r["day"] for r in training),
        last_date=max(r["day"] for r in training),
        dates=len({r["day"] for r in training}),
        city_days=len(training),
    )


def evaluate_blend(
    panel,
    model_weight,
    uniform_weight,
    *,
    min_cities=3,
    seed=SEED,
    resamples=10000,
    descriptive=False,
):
    if not descriptive and any(r["station"] == "KNYC" for r in panel):
        raise ValueError("KNYC is excluded from new-city blend inference")
    grouped = defaultdict(list)
    for row in panel:
        if EVAL_START <= date.fromisoformat(row["day"]) <= EVAL_END:
            grouped[row["day"]].append(row)
    daily, ledger = [], []
    for offset in range((EVAL_END - EVAL_START).days + 1):
        day = str(EVAL_START + timedelta(days=offset))
        rows = grouped.get(day, [])
        stations = [r["station"] for r in rows]
        if len(set(stations)) != len(stations):
            raise ValueError("Duplicate station/date in evaluation")
        if len(rows) < min_cities:
            ledger.append(
                dict(day=day, reason="fewer than required scored cities", cities=stations)
            )
            continue
        scores = [row_scores(r, model_weight, uniform_weight) for r in rows]
        means = {name: fmean(s[name] for s in scores) for name in scores[0]}
        daily.append(
            dict(
                day=day,
                cities=stations,
                **means,
                blend_minus_market=fmean(s["blend"] - s["market"] for s in scores),
                blend_minus_control=fmean(s["blend"] - s["control"] for s in scores),
                control_minus_market=fmean(s["control"] - s["market"] for s in scores),
            )
        )
    if not daily:
        raise ValueError("STOP: no evaluation dates satisfy the fixed city-count rule")
    contrasts = {
        name: inference([r[name] for r in daily], seed=seed, resamples=resamples)
        for name in ("blend_minus_market", "blend_minus_control", "control_minus_market")
    }
    market_mean = fmean(r["market"] for r in daily)
    for contrast in contrasts.values():
        contrast["interval_as_percent_market_mean_brier"] = (
            [100 * v / market_mean for v in contrast["interval_95"]] if market_mean else None
        )
    low, high = contrasts["blend_minus_market"]["interval_95"]
    market_verdict = (
        "no added information"
        if model_weight == 0
        else "the model adds information"
        if high < 0
        else "blending hurts"
        if low > 0
        else "no added information shown"
    )
    weather_information = (
        model_weight > 0 and high < 0 and contrasts["blend_minus_control"]["interval_95"][1] < 0
    )
    return dict(
        model_weight=model_weight,
        uniform_weight=uniform_weight,
        market_mean_brier=market_mean,
        daily=daily,
        ledger=ledger,
        contrasts=contrasts,
        market_verdict=market_verdict,
        weather_information=weather_information,
        interpretation=(
            "weather information shown"
            if weather_information
            else "recalibration only; weather information not shown"
            if model_weight > 0 and high < 0
            else market_verdict
        ),
    )


def experiment(panel, *, min_cities=3, resamples=10000, descriptive=False):
    selected, control = choose_weight(panel), choose_weight(panel, uniform=True)
    return dict(
        selection=selected,
        control_selection=control,
        evaluation=evaluate_blend(
            panel,
            selected["weight"],
            control["weight"],
            min_cities=min_cities,
            resamples=resamples,
            descriptive=descriptive,
        ),
    )


def secondary(panel, stations, *, resamples=10000):
    if "KNYC" in stations or len(set(stations)) != len(stations):
        raise ValueError("Secondary correction families contain distinct new cities only")
    results = {
        station: experiment(
            [r for r in panel if r["station"] == station], min_cities=1, resamples=resamples
        )
        for station in stations
    }
    raw = [
        max(
            results[s]["evaluation"]["contrasts"][c]["p_negative"]
            for c in ("blend_minus_market", "blend_minus_control")
        )
        for s in stations
    ]
    adjusted = holm_adjust(raw)
    for station, p, corrected in zip(stations, raw, adjusted, strict=True):
        evaluation = results[station]["evaluation"]
        results[station].update(
            secondary=True,
            conjunction_p=p,
            holm_p=corrected,
            adjusted_weather_information=evaluation["weather_information"] and corrected <= 0.05,
        )
    return results


def adjust_model_market(reports, stations):
    if "KNYC" in stations or len(set(stations)) != len(stations) or set(reports) != set(stations):
        raise ValueError("Model/market correction families contain surviving new cities only")
    result = {}
    for metric in ("brier", "rps"):
        tests = [
            inference(
                [r["model_" + metric] - r["market_" + metric] for r in reports[s]["rows"]],
                seed=20261215,
            )
            for s in stations
        ]
        if any(t["p_two_sided"] is None for t in tests):
            raise ValueError("STOP: a surviving city has no model/market score")
        adjusted = holm_adjust([t["p_two_sided"] for t in tests])
        result[metric] = {}
        for station, test, corrected in zip(stations, tests, adjusted, strict=True):
            low, high = test["interval_95"]
            result[metric][station] = dict(
                **test,
                holm_p=corrected,
                adjusted_verdict=(
                    "the model beats the market"
                    if high < 0 and corrected <= 0.05
                    else "the market beats the model"
                    if low > 0 and corrected <= 0.05
                    else "not distinguishable"
                ),
            )
    return result
