"""Write the day-D candle request plans, one per city, from archived settled markets.

One request covers a market from its opening to the last decision of its climate day,
so no price after 15:00 local standard time is ever requested. The requests themselves
are made by `kwb.collectors.kalshi_candles`.
"""

import argparse
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from kwb.collectors.kalshi_candles import BASE
from kwb.ops.cities_candle_raw import request_windows
from kwb.schemas import utc_timestamp
from kwb.stations import climate_bounds, configured
from kwb.store import Store, atomic_json, read_envelopes, strict_json

# The first two months are only for rehearsing the report. They precede the test.
FIRST_DAY = date(2024, 8, 24)
LAST_DAY = date(2026, 12, 24)
LAST_DECISION = timedelta(hours=15)


def archived_cutoff(raw_root: Path) -> datetime:
    """Kalshi's own boundary between its live and historical endpoints."""
    envelopes, _ = read_envelopes(
        sorted(Path(raw_root).glob("*/*.json.gz")), source="kalshi_settlements"
    )
    cutoffs = {
        strict_json(r.envelope.body)["market_settled_ts"]
        for r in envelopes
        if r.envelope.http_status == 200 and r.envelope.request_url.endswith("/historical/cutoff")
    }
    if len(cutoffs) != 1:
        raise ValueError(f"Expected one historical cutoff in the archive, found {sorted(cutoffs)}")
    return utc_timestamp(cutoffs.pop())


def build_plan(store, cutoff: datetime, now: datetime) -> dict:
    """Return market metadata, requests per station, and every day without a request."""
    metadata, requests, ledger = {}, {}, []
    days = [FIRST_DAY + timedelta(days=i) for i in range((LAST_DAY - FIRST_DAY).days + 1)]
    for station, row in sorted(configured().items()):
        requests[station], seen = [], set()
        markets = store.get_settlements(row["series"], now)
        for market in sorted(markets, key=lambda m: (m.target_date, m.ticker)):
            if not FIRST_DAY <= market.target_date <= LAST_DAY:
                continue
            seen.add(market.target_date)
            decision = climate_bounds(station, market.target_date)[0] + LAST_DECISION
            tier = "historical" if market.settlement_ts < cutoff else "live"
            metadata[market.ticker] = dict(
                station=station,
                series_ticker=row["series"],
                event_ticker=market.event_ticker,
                target_date=str(market.target_date),
                open_time=market.open_time.isoformat(),
                decision_at=decision.isoformat(),
                settlement_ts=market.settlement_ts.isoformat(),
                tier=tier,
            )
            windows = request_windows(market.open_time, decision)
            if not windows:
                ledger.append(
                    dict(
                        station=station,
                        day=str(market.target_date),
                        ticker=market.ticker,
                        reason="market opened after the last decision",
                    )
                )
            path = (
                f"/historical/markets/{market.ticker}/candlesticks"
                if tier == "historical"
                else f"/series/{row['series']}/markets/{market.ticker}/candlesticks"
            )
            requests[station] += [dict(url=BASE + path, params=w) for w in windows]
        ledger += [
            dict(station=station, day=str(day), reason="no settled markets")
            for day in days
            if day not in seen
        ]
    return dict(
        metadata=metadata, requests=requests, ledger=ledger, historical_cutoff=cutoff.isoformat()
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settlements-raw", type=Path, required=True)
    parser.add_argument("--settlements-store", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    plan = build_plan(
        Store(args.settlements_store), archived_cutoff(args.settlements_raw), datetime.now(UTC)
    )
    args.output.mkdir(parents=True, exist_ok=True)
    for station, requests in plan["requests"].items():
        atomic_json(args.output / f"requests-{station}.json", requests)
    atomic_json(args.output / "metadata.json", plan["metadata"])
    atomic_json(
        args.output / "ledger.json",
        dict(rows=plan["ledger"], historical_cutoff=plan["historical_cutoff"]),
    )
    print(json.dumps({s: len(r) for s, r in plan["requests"].items()}))


if __name__ == "__main__":
    main()
