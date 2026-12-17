"""Paired model/market scores on one fixed set of days, quotes and brackets."""

import argparse
import json
import random
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from math import ceil, floor
from pathlib import Path
from statistics import fmean

from kwb.eval.baseline1 import TEST_END, TEST_START, dates
from kwb.eval.scoring import brier_score, ranked_probability_score, reliability
from kwb.forecast.baselines import FittedHigh, decision_time
from kwb.parse.settlements import exception_events
from kwb.pricing import bracket_from_market, fair_values, ordered_brackets
from kwb.store import Store, atomic_json

EDGES = (0, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1)


class ComparisonStop(ValueError):
    """A required pre-scoring acquisition invariant failed."""


@dataclass(frozen=True)
class Quote:
    ticker: str
    bid: str
    ask: str
    quote_at: datetime
    available_at: datetime


def quote_probabilities(brackets, quotes, *, as_of, max_age):
    ordered = ordered_brackets(brackets)
    if len(ordered) != 6:
        raise ValueError("Comparison requires six brackets")
    by_ticker = {q.ticker: q for q in quotes}
    if len(by_ticker) != len(quotes):
        raise ValueError("Duplicate bracket quotes")
    if set(by_ticker) - {b.ticker for b in ordered}:
        raise ValueError("Unexpected bracket quote")
    midpoints = {}
    for bracket in ordered:
        quote = by_ticker.get(bracket.ticker)
        if quote is None:
            return None, "missing bracket quote"
        if quote.available_at > as_of or quote.quote_at > as_of:
            return None, "quote after decision time"
        if as_of - quote.quote_at > max_age:
            return None, "stale bracket quote"
        bid, ask = Decimal(quote.bid), Decimal(quote.ask)
        if not bid.is_finite() or not ask.is_finite() or not 0 <= bid <= 1 or not 0 <= ask <= 1:
            raise ValueError("Quote price outside binary probability range")
        if ask <= 0:
            return None, "zero ask"
        if ask - bid < 0:
            return None, "crossed quote"
        if ask - bid > Decimal("0.10"):
            return None, "spread above 0.10"
        midpoints[bracket.ticker] = (bid + ask) / 2
    total = sum(midpoints.values(), Decimal(0))
    market = {t: float(p / total) for t, p in midpoints.items()}
    return (ordered, market, total), None


def compare_day(day, dist, brackets, quotes, settled_key, *, as_of, max_age):
    if as_of != decision_time(day):
        raise ValueError("Comparison must use D-1 18:00 UTC")
    inputs, reason = quote_probabilities(brackets, quotes, as_of=as_of, max_age=max_age)
    if reason:
        return None, reason
    ordered, market, total = inputs
    model = fair_values(dist, ordered)
    order = [b.ticker for b in ordered]
    result = {
        "day": str(day),
        "as_of": as_of.isoformat(),
        "settled_key": settled_key,
        "brackets": [b.model_dump() for b in ordered],
        "quotes": [
            {
                "ticker": q.ticker,
                "bid": q.bid,
                "ask": q.ask,
                "quote_at": q.quote_at.isoformat(),
                "available_at": q.available_at.isoformat(),
            }
            for q in quotes
        ],
        "model_probabilities": model,
        "market_probabilities": market,
        "raw_midpoint_sum": float(total),
        "raw_midpoint_sum_exact": str(total),
    }
    for name, probabilities in (("model", model), ("market", market)):
        result[name + "_brier"] = brier_score(probabilities, settled_key)
        result[name + "_rps"] = ranked_probability_score(
            probabilities, settled_key, ordered_tickers=order
        )
    return result, None


def percentile(values, p):
    if not values or not 0 <= p <= 1:
        raise ValueError("Invalid percentile")
    ordered = sorted(values)
    x = (len(ordered) - 1) * p
    a = floor(x)
    b = ceil(x)
    return ordered[a] + (x - a) * (ordered[b] - ordered[a])


def circular_block_means(values, *, resamples=10000, seed=20261215, block_length=7):
    if not values or resamples < 1 or block_length < 1:
        raise ValueError("Invalid circular block bootstrap inputs")
    rng = random.Random(seed)
    n = len(values)
    means = []
    blocks = ceil(n / block_length)
    for _ in range(resamples):
        sample = []
        for _ in range(blocks):
            start = rng.randrange(n)
            sample.extend(values[(start + j) % n] for j in range(block_length))
        means.append(fmean(sample[:n]))
    return means


def bootstrap_difference(values, *, resamples=10000, seed=20261215, block_length=7):
    if not values:
        return {
            "mean_difference": None,
            "interval_95": None,
            "verdict": "unestimable: no scored days",
        }
    means = circular_block_means(values, resamples=resamples, seed=seed, block_length=block_length)
    low, high = percentile(means, 0.025), percentile(means, 0.975)
    verdict = (
        "the model beats the market"
        if high < 0
        else ("the market beats the model" if low > 0 else "not distinguishable")
    )
    return {
        "mean_difference": fmean(values),
        "interval_95": [low, high],
        "verdict": verdict,
        "block_length": block_length,
        "resamples": resamples,
        "seed": seed,
    }


def summarize_comparison(rows, ledger):
    rows = sorted(rows, key=lambda r: r["day"])
    summary = {
        "days_scored": len(rows),
        "excluded_by_reason": dict(Counter(r["reason"] for r in ledger)),
    }
    for score in ("brier", "rps"):
        summary[score] = {
            **bootstrap_difference([r["model_" + score] - r["market_" + score] for r in rows]),
            "model_mean": fmean(r["model_" + score] for r in rows) if rows else None,
            "market_mean": fmean(r["market_" + score] for r in rows) if rows else None,
        }
    summary["reliability"] = {
        name: [
            asdict(b)
            for b in reliability(
                [
                    (p, int(t == r["settled_key"]))
                    for r in rows
                    for t, p in r[name + "_probabilities"].items()
                ],
                bin_edges=EDGES,
            )
        ]
        for name in ("model", "market")
    }
    sums = [r["raw_midpoint_sum"] for r in rows]
    summary["raw_midpoint_sums"] = {
        "values": sums,
        "mean": fmean(sums) if sums else None,
        "quantiles": {
            str(p): percentile(sums, p) if sums else None
            for p in (0, 0.05, 0.25, 0.5, 0.75, 0.95, 1)
        },
    }
    return summary


def preflight_settlements(days, observed, settled, exceptions, *, series="KXHIGHNY"):
    missing = []
    for day in days:
        event = series + "-" + day.strftime("%y%b%d").upper()
        if (
            day < date(2026, 12, 13)
            and day in observed
            and day not in settled
            and event not in exceptions
        ):
            missing.append(str(day))
    if missing:
        raise ComparisonStop(
            "Earlier quoted dates lack unexcepted settlements: " + ",".join(missing)
        )


def collected_cohort(store, days, now, exceptions, *, series="KXHIGHNY"):
    settlement_rows = store.get_settlements(series, now)
    by_day = defaultdict(list)
    for row in settlement_rows:
        by_day[row.target_date].append(row)
    observed = set(store.get_observed_target_dates(series, now))
    preflight_settlements(days, observed, by_day, exceptions, series=series)
    return by_day, observed


def collected_inputs(
    store, days, now, exceptions, frozen=None, *, series="KXHIGHNY", prepared=None
):
    by_day, observed = (
        collected_cohort(store, days, now, exceptions, series=series)
        if prepared is None
        else prepared
    )
    for day in days:
        reason = None
        outcomes = by_day.get(day, [])
        event = series + "-" + day.strftime("%y%b%d").upper()
        if event in exceptions or any(r.label_status == "exception" for r in outcomes):
            reason = "excepted event"
        elif not outcomes:
            reason = (
                "not settled at run time" if day >= date(2026, 12, 13) else "no collected quotes"
            )
        elif day not in observed:
            reason = "no collected quotes"
        elif frozen is not None and day not in frozen:
            reason = "no frozen prediction"
        if reason:
            yield day, None, None, None, None, reason
            continue
        if len(outcomes) != 6 or sum(r.label == "yes" for r in outcomes) != 1:
            raise ComparisonStop("Invalid runtime settlement event: " + event)
        cutoff = decision_time(day)
        prediction = frozen[day] if frozen is not None else None
        if prediction is not None and datetime.fromisoformat(prediction["as_of"]) != cutoff:
            raise ComparisonStop("Frozen prediction cutoff mismatch: " + str(day))
        snapshots = [r for r in store.get_market_snapshots(series, cutoff) if r.target_date == day]
        settlement_brackets = tuple(ordered_brackets([bracket_from_market(r) for r in outcomes]))
        if snapshots and any(bracket_from_market(r) not in settlement_brackets for r in snapshots):
            raise ComparisonStop("Snapshot/settlement bracket mismatch: " + event)
        quotes = [
            Quote(r.ticker, r.yes_bid_dollars, r.yes_ask_dollars, r.available_at, r.available_at)
            for r in snapshots
        ]
        settled = next(r.ticker for r in outcomes if r.label == "yes")
        yield day, prediction, settlement_brackets, quotes, settled, None


def collected_comparison(
    store,
    predictions,
    days,
    now,
    exceptions,
    *,
    distribution_loader=FittedHigh.from_dict,
    station="KNYC",
    series="KXHIGHNY",
):
    prepared = collected_cohort(store, days, now, exceptions, series=series)
    frozen = {
        date.fromisoformat(r["day"]): r for r in predictions.get_frozen_predictions(station, now)
    }
    scored, ledger = [], []
    for day, prediction, settlement_brackets, quotes, settled, reason in collected_inputs(
        store, days, now, exceptions, frozen, series=series, prepared=prepared
    ):
        if reason:
            ledger.append({"day": str(day), "reason": reason})
            continue
        cutoff = decision_time(day)
        row, reason = compare_day(
            day,
            distribution_loader(prediction["distribution"]),
            settlement_brackets,
            quotes,
            settled,
            as_of=cutoff,
            max_age=timedelta(minutes=5),
        )
        if reason:
            ledger.append({"day": str(day), "reason": reason})
        else:
            scored.append(row)
    if len(scored) + len(ledger) != len(days) or len({r["day"] for r in scored + ledger}) != len(
        days
    ):
        raise ValueError("Incomplete or duplicated comparison coverage")
    return {
        "rows": scored,
        "ledger": ledger,
        "summary": summarize_comparison(scored, ledger),
        "known_collection_gap": {
            "start": "2026-10-11T15:06:50+00:00",
            "end": "2026-10-28T16:19:06+00:00",
            "basis": "recorded collection outage; never forward-filled",
        },
        "run_time": now.isoformat(),
        "first_target": str(days[0]),
        "last_target": str(days[-1]),
        "config_commit": next(iter(frozen.values()))["config_commit"] if frozen else None,
    }


def collected_reference_quotes(store, days, now, exceptions, *, series="KXHIGHNY"):
    rows, ledger = [], []
    for day, _prediction, brackets, quotes, _settled, reason in collected_inputs(
        store, days, now, exceptions, series=series
    ):
        if not reason:
            _inputs, reason = quote_probabilities(
                brackets, quotes, as_of=decision_time(day), max_age=timedelta(minutes=5)
            )
        if reason:
            ledger.append(dict(day=str(day), reason=reason))
        else:
            rows.append(
                dict(
                    day=str(day),
                    quotes=[
                        dict(
                            ticker=q.ticker,
                            bid=q.bid,
                            ask=q.ask,
                            quote_at=q.quote_at.isoformat(),
                            available_at=q.available_at.isoformat(),
                        )
                        for q in quotes
                    ],
                )
            )
    return dict(rows=rows, ledger=ledger)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--exceptions", type=Path, default=Path("config/settlement_exceptions.csv"))
    args = parser.parse_args()
    now = datetime.now(UTC)
    store = Store(args.store)
    observed = store.get_observed_target_dates("KXHIGHNY", now)
    start = max(TEST_START, min(observed)) if observed else TEST_END
    try:
        report = collected_comparison(
            store,
            Store(args.predictions),
            dates(start, TEST_END),
            now,
            exception_events(args.exceptions),
        )
    except ComparisonStop as error:
        atomic_json(
            args.report, {"stopped": True, "reason": str(error), "run_time": now.isoformat()}
        )
        raise
    atomic_json(args.report, report)
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
