"""Candle adapter and pre-scoring gates; all scoring is shared with PR3."""

from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from kwb.eval import market_comparison as common
from kwb.forecast.baselines import FittedHigh, decision_time


def quotes_for_event(markets, candles, as_of):
    if any(m.open_time > as_of for m in markets):
        return None, "market opened after decision time", None
    by_ticker = {}
    opens = {m.ticker: m.open_time for m in markets}
    for c in candles:
        if c.ticker not in opens or c.end_period_at < opens[c.ticker]:
            continue
        if c.available_at > as_of:
            continue
        if c.ticker not in by_ticker or c.end_period_at > by_ticker[c.ticker].end_period_at:
            by_ticker[c.ticker] = c
    if set(by_ticker) != set(opens):
        return None, "missing bracket quote", None
    if as_of - max(c.end_period_at for c in by_ticker.values()) > timedelta(minutes=60):
        return None, "no recent event activity", None
    quotes = [
        common.Quote(
            c.ticker, c.yes_bid_dollars, c.yes_ask_dollars, c.end_period_at, c.available_at
        )
        for c in by_ticker.values()
    ]
    return quotes, None, as_of - min(opens.values())


def matches(candle, bid, ask):
    return candle is not None and all(
        abs(Decimal(a) - Decimal(b)) <= Decimal("0.01")
        for a, b in ((candle.yes_bid_dollars, bid), (candle.yes_ask_dollars, ask))
    )


def agreement_gate_a(collected_rows, candle_store, *, series="KXHIGHNY"):
    mismatches = []
    total = matched = 0
    for row in collected_rows:
        day = date.fromisoformat(row["day"])
        as_of = decision_time(day)
        latest = {c.ticker: c for c in candle_store.get_event_candles(series, day, as_of)}
        for q in row["quotes"]:
            c = latest.get(q["ticker"])
            ok = matches(c, q["bid"], q["ask"])
            total += 1
            matched += ok
            if not ok:
                mismatches.append(
                    {
                        "day": str(day),
                        "ticker": q["ticker"],
                        "snapshot_bid": q["bid"],
                        "snapshot_ask": q["ask"],
                        "candle_bid": c.yes_bid_dollars if c else None,
                        "candle_ask": c.yes_ask_dollars if c else None,
                    }
                )
    return {
        "gate": "A",
        "total": total,
        "matched": matched,
        "share": matched / total if total else None,
        "passed": total > 0 and matched * 100 >= 95 * total,
        "mismatches": mismatches,
    }


def agreement_gate_b(days, snapshot_store, candle_store, market_metadata, *, series="KXHIGHNY"):
    bands = {
        b: {"total": 0, "matched": 0}
        for b in ("10 to 30 minutes", "30 to 60 minutes", "over 60 minutes")
    }
    mismatches = []
    coverage = []
    missing = 0
    for day in sorted(days):
        as_of = decision_time(day)
        markets = {t: m for t, m in market_metadata.items() if m["target_date"] == str(day)}
        if not markets:
            raise common.ComparisonStop(f"Gate B has no market metadata for {day}")

        opens = {t: datetime.fromisoformat(m["open_time"]) for t, m in markets.items()}
        start = min(opens.values())
        if start > as_of:
            coverage.append(
                {"day": str(day), "snapshots": 0, "reason": "market opened after decision time"}
            )
            continue
        candles = defaultdict(list)
        for c in candle_store.get_event_candle_history(series, day, as_of):
            if c.ticker in opens and c.end_period_at >= opens[c.ticker]:
                candles[c.ticker].append(c)
        times = {t: [c.available_at for c in cs] for t, cs in candles.items()}
        snapshots = snapshot_store.get_event_market_history(series, day, start, as_of)
        eligible = 0
        daymissing = 0
        for q in snapshots:
            if q.ticker not in opens or q.available_at < opens[q.ticker]:
                continue
            index = bisect_right(times.get(q.ticker, []), q.available_at) - 1
            if index < 0:
                missing += 1
                daymissing += 1
                continue
            c = candles[q.ticker][index]
            age = (q.available_at - c.end_period_at).total_seconds() / 60
            if age <= 10:
                continue
            band = (
                "10 to 30 minutes"
                if age <= 30
                else "30 to 60 minutes"
                if age <= 60
                else "over 60 minutes"
            )
            ok = matches(c, q.yes_bid_dollars, q.yes_ask_dollars)
            bands[band]["total"] += 1
            bands[band]["matched"] += ok
            eligible += 1
            if not ok:
                mismatches.append(
                    {
                        "day": str(day),
                        "ticker": q.ticker,
                        "snapshot_at": q.available_at.isoformat(),
                        "snapshot_source_id": q.source_id,
                        "candle_end_at": c.end_period_at.isoformat(),
                        "candle_source_id": c.source_id,
                        "age_minutes": age,
                        "age_band": band,
                        "snapshot_bid": q.yes_bid_dollars,
                        "snapshot_ask": q.yes_ask_dollars,
                        "candle_bid": c.yes_bid_dollars,
                        "candle_ask": c.yes_ask_dollars,
                    }
                )
        coverage.append(
            {
                "day": str(day),
                "snapshots": len(snapshots),
                "eligible_old_candle_snapshots": eligible,
                "snapshots_before_any_visible_candle": daymissing,
            }
        )
    total = sum(b["total"] for b in bands.values())
    matched = sum(b["matched"] for b in bands.values())
    return {
        "gate": "B",
        "total": total,
        "matched": matched,
        "share": matched / total if total else None,
        "passed": total >= 500 and matched * 100 >= 95 * total,
        "age_bands": bands,
        "mismatches": mismatches,
        "coverage": coverage,
        "snapshots_before_any_visible_candle": missing,
    }


def score_after_gates(gate_a, gate_b, score_call):
    if not gate_a["passed"] or not gate_b["passed"]:
        raise common.ComparisonStop("Candle agreement gate failed; scoring blocked")
    return score_call()


def compare_candle_day(day, dist, markets, candles, settled_key):
    as_of = decision_time(day)
    quotes, reason, max_age = quotes_for_event(markets, candles, as_of)
    if reason:
        return None, reason
    return common.compare_day(
        day,
        dist,
        [common.bracket_from_market(m) for m in markets],
        quotes,
        settled_key,
        as_of=as_of,
        max_age=max_age,
    )


def descriptive(rows):
    from statistics import fmean

    return {
        "days_scored": len(rows),
        **{
            f"{name}_{score}": fmean(r[f"{name}_{score}"] for r in rows) if rows else None
            for name in ("model", "market")
            for score in ("brier", "rps")
        },
    }


def run_history(
    candle_store,
    snapshot_store,
    frozen_store,
    gate_a,
    gate_b,
    *,
    run_time,
    start,
    end,
    exceptions=frozenset(),
    distribution_loader=FittedHigh.from_dict,
    station="KNYC",
    series="KXHIGHNY",
):
    """Only this guarded callback can start candle scoring or bootstrap summaries."""

    def score():
        from kwb.eval.baseline1 import dates

        frozen = {r["day"]: r for r in frozen_store.get_frozen_predictions(station, run_time)}
        config_commits = {r["config_commit"] for r in frozen.values()}
        if len(config_commits) > 1:
            raise common.ComparisonStop("Frozen predictions have mixed configurations")
        settlements = defaultdict(list)
        for m in snapshot_store.get_settlements(series, run_time):
            settlements[m.target_date].append(m)
        common.preflight_settlements(
            list(dates(start, end)),
            set(snapshot_store.get_observed_target_dates(series, run_time)),
            settlements,
            exceptions,
            series=series,
        )
        rows = []
        ledger = []
        for day in dates(start, end):
            markets = settlements.get(day, [])
            reason = None
            if not markets:
                reason = "not settled at run time"
            elif any(
                m.label_status == "exception" or m.event_ticker in exceptions for m in markets
            ):
                reason = "excepted settlement"
            elif str(day) not in frozen:
                reason = "no frozen prediction"
            else:
                if datetime.fromisoformat(frozen[str(day)]["as_of"]) != decision_time(day):
                    raise common.ComparisonStop("Frozen prediction cutoff mismatch")
                yes = [m.ticker for m in markets if m.label == "yes"]
                if len(markets) != 6 or len(yes) != 1:
                    raise common.ComparisonStop("Incomplete settlement event")
                result, reason = compare_candle_day(
                    day,
                    distribution_loader(frozen[str(day)]["distribution"]),
                    markets,
                    candle_store.get_event_candles(series, day, decision_time(day)),
                    yes[0],
                )
                if result:
                    rows.append(result)
            if reason:
                ledger.append({"day": str(day), "reason": reason})
        assert len(rows) + len(ledger) == (end - start).days + 1
        groups = defaultdict(list)
        for row in rows:
            d = date.fromisoformat(row["day"])
            groups[f"{d.year}-Q{(d.month - 1) // 3 + 1}"].append(row)
        regimes = {
            "NWS CLI through 2026-08-13": [r for r in rows if r["day"] <= "2026-08-13"],
            "TWC from 2026-08-14": [r for r in rows if r["day"] >= "2026-08-14"],
        }
        return {
            "config_commit": next(iter(config_commits), None),
            "run_time": run_time.isoformat(),
            "first_target": str(start),
            "last_target": str(end),
            "rows": rows,
            "ledger": ledger,
            "summary": common.summarize_comparison(rows, ledger),
            "before_collected_period": common.summarize_comparison(
                [r for r in rows if r["day"] < "2026-10-07"],
                [r for r in ledger if r["day"] < "2026-10-07"],
            ),
            "quarters_descriptive": {k: descriptive(v) for k, v in groups.items()},
            "settlement_periods_descriptive": {k: descriptive(v) for k, v in regimes.items()},
        }

    return score_after_gates(gate_a, gate_b, score)


def main():
    import argparse
    import json
    from datetime import UTC
    from pathlib import Path

    from kwb.eval.baseline1 import TEST_END, TEST_START
    from kwb.store import Store, atomic_json

    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "candles",
        "snapshots",
        "predictions",
        "collected-report",
        "metadata",
        "gate-output",
        "report",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--exceptions", type=Path, default=Path("config/settlement_exceptions.csv"))
    args = parser.parse_args()
    now = datetime.now(UTC)
    candle_store, snapshot_store = Store(args.candles), Store(args.snapshots)
    args.gate_output.mkdir(parents=True, exist_ok=True)
    a = agreement_gate_a(json.loads(args.collected_report.read_text())["rows"], candle_store)
    atomic_json(args.gate_output / "gate-a.json", a)
    b = agreement_gate_b(
        snapshot_store.get_observed_target_dates("KXHIGHNY", now),
        snapshot_store,
        candle_store,
        json.loads(args.metadata.read_text()),
    )
    atomic_json(args.gate_output / "gate-b.json", b)
    try:
        report = run_history(
            candle_store,
            snapshot_store,
            Store(args.predictions),
            a,
            b,
            run_time=now,
            start=TEST_START,
            end=TEST_END,
            exceptions=common.exception_events(args.exceptions),
        )
    except common.ComparisonStop as error:
        atomic_json(
            args.report,
            {
                "status": "stopped",
                "reason": str(error),
                "gate_a_passed": a["passed"],
                "gate_b_passed": b["passed"],
            },
        )
        raise SystemExit(1) from error
    atomic_json(args.report, report)


if __name__ == "__main__":
    main()
