"""Exploratory seven-city analysis, leaving the prior six-city experiment intact."""

from collections import defaultdict
from datetime import date
from statistics import fmean

from kwb.eval import blend
from kwb.eval.baseline1 import summarize
from kwb.eval.scoring import brier_score


def seven_city_panel(reports, stations):
    if len(set(stations)) != 7 or set(reports) != set(stations):
        raise ValueError("Neural exploratory panel requires exactly seven cities")
    rows = []
    identities = set()
    for station in stations:
        for r in reports[station]["rows"]:
            identity = r["day"], station
            if identity in identities:
                raise ValueError("Duplicate exploratory station day")
            identities.add(identity)
            model, market = r["model_probabilities"], r["market_probabilities"]
            if len(model) != 6 or set(model) != set(market):
                raise ValueError("Exploratory methods must share six brackets")
            brier_score(model, r["settled_key"])
            brier_score(market, r["settled_key"])
            rows.append(
                dict(
                    day=r["day"],
                    station=station,
                    model=model,
                    market=market,
                    settled_key=r["settled_key"],
                )
            )
    return sorted(rows, key=lambda r: (r["day"], r["station"]))


def paired_crps(neural, baseline):
    old = {(r["day"], r["station"]): r for r in baseline}
    paired = []
    ledger = []
    for r in neural:
        key = r["day"], r["station"]
        b = old.get(key)
        if b is None:
            ledger.append(
                dict(day=r["day"], station=r["station"], reason="no frozen baseline CLI score")
            )
        elif r["observation"] != b["observation"]:
            ledger.append(
                dict(day=r["day"], station=r["station"], reason="captured CLI observations differ")
            )
        else:
            paired.append(
                dict(
                    day=r["day"],
                    station=r["station"],
                    difference=r["crps"] - b["crps"],
                    neural_crps=r["crps"],
                    baseline2_crps=b["crps"],
                )
            )
    grouped = defaultdict(list)
    for r in paired:
        grouped[r["day"]].append(r)
    daily = [
        dict(
            day=d,
            stations=[r["station"] for r in rs],
            difference=fmean(r["difference"] for r in rs),
            neural_crps=fmean(r["neural_crps"] for r in rs),
            baseline2_crps=fmean(r["baseline2_crps"] for r in rs),
        )
        for d, rs in sorted(grouped.items())
        if len(rs) >= 4
    ]
    result = blend.inference([r["difference"] for r in daily], seed=20261217)
    low, high = result["interval_95"]
    result.update(
        verdict="the neural model beats Baseline 2"
        if high < 0
        else "Baseline 2 wins"
        if low > 0
        else "not distinguishable",
        daily=daily,
        neural_crps=fmean(r["neural_crps"] for r in daily),
        baseline2_crps=fmean(r["baseline2_crps"] for r in daily),
    )
    return dict(primary=result, paired=paired, ledger=ledger)


def station_crps(paired, stations):
    results = {
        s: blend.inference([r["difference"] for r in paired if r["station"] == s], seed=20261217)
        for s in stations
    }
    adjusted = blend.holm_adjust([results[s]["p_two_sided"] for s in stations])
    for s, p in zip(stations, adjusted, strict=True):
        results[s].update(exploratory=True, holm_p=p)
    return results


def describe(rows):
    groups = defaultdict(list)
    for r in rows:
        d = date.fromisoformat(r["day"])
        groups[f"{r['station']}/{d.year}-Q{(d.month - 1) // 3 + 1}"].append(r["corrected_error"])
    return dict(
        summary=summarize(rows, []),
        station_quarter_mean_error={k: fmean(v) for k, v in groups.items()},
        nbm5_descriptive={
            name: summarize([r for r in rows if (r["day"] < "2026-05-05") == before], [])
            for name, before in [("before", True), ("from", False)]
        },
    )
