"""Strict candle parser; raw reads and every stored-data read stay in store.py."""

import argparse
from datetime import UTC, datetime, timedelta
from math import floor
from pathlib import Path

from kwb.collectors.kalshi_candles import BASE
from kwb.schemas import HistoricalCandleResponseInput, LiveCandleResponseInput, MarketCandle
from kwb.store import Store, atomic_json, read_envelopes, strict_json


def candle_row(c, market, raw, *, tier):
    env = raw.envelope
    ticker = market["ticker"]
    period = datetime.fromtimestamp(c.end_period_ts, UTC)
    suffix = "" if tier == "historical" else "_dollars"
    return MarketCandle(
        ticker=ticker,
        series_ticker=market["series_ticker"],
        event_ticker=market["event_ticker"],
        target_date=datetime.fromisoformat(market["target_date"]).date(),
        end_period_at=period,
        period_interval=1,
        yes_bid_dollars=getattr(c.yes_bid, "close" + suffix),
        yes_ask_dollars=getattr(c.yes_ask, "close" + suffix),
        available_at=period + timedelta(seconds=60),
        availability_basis="period_end_plus_60s",
        requested_at=env.requested_at,
        received_at=env.received_at,
        source_id=raw.source_id,
        source_sha256=raw.sha256,
        tier=tier,
    )


def parse(paths, store, metadata, *, report=None):
    report = report if report is not None else {"responses": 0, "rows": 0, "errors": []}
    try:
        raw, _ = read_envelopes(paths, source="kalshi_candles")
        for item in raw:
            env = item.envelope
            if env.request_url == BASE + "/historical/cutoff":
                continue
            if env.http_status != 200:
                raise ValueError(f"{item.locator}: HTTP {env.http_status}")
            if "/events/" in env.request_url:
                from kwb.collectors.city_events import validate_event_envelope

                response, markets = validate_event_envelope(item, metadata)
                for ticker, candles in zip(
                    response.market_tickers, response.market_candlesticks, strict=True
                ):
                    rows = [
                        candle_row(c, dict(markets[ticker], ticker=ticker), item, tier="live")
                        for c in candles
                    ]
                    if rows:
                        store.publish_market_candles(rows, source_partition=ticker)
                    report["rows"] += len(rows)
                report["responses"] += 1
                report.setdefault("event_coverage", []).append(
                    dict(
                        url=env.request_url,
                        **env.request_params,
                        adjusted_end_ts=response.adjusted_end_ts,
                    )
                )
                continue
            ticker = env.request_url.split("/")[-2]
            market = metadata[ticker]
            tier = market["tier"]
            expected_url = BASE + (
                f"/historical/markets/{ticker}/candlesticks"
                if tier == "historical"
                else f"/series/{market['series_ticker']}/markets/{ticker}/candlesticks"
            )
            if (
                env.request_url != expected_url
                or set(env.request_params) != {"start_ts", "end_ts", "period_interval"}
                or env.request_params["period_interval"] != 1
            ):
                raise ValueError("Unexpected candle endpoint or parameters")
            start, end = env.request_params["start_ts"], env.request_params["end_ts"]
            opened = datetime.fromisoformat(market["open_time"])
            decision = datetime.fromisoformat(market["decision_at"])
            if (
                type(start) is not int
                or type(end) is not int
                or start < floor(opened.timestamp())
                or end > decision.timestamp()
                or not 0 <= end - start <= 4999 * 60
            ):
                raise ValueError("Unexpected request time bounds")
            schema = (
                HistoricalCandleResponseInput if tier == "historical" else LiveCandleResponseInput
            )
            response = schema.model_validate(strict_json(env.body))
            if response.ticker != ticker:
                raise ValueError("Candle ticker mismatch")
            rows = []
            for c in response.candlesticks:
                if not start <= c.end_period_ts <= end:
                    raise ValueError("Candle outside request bounds")
                rows.append(candle_row(c, dict(market, ticker=ticker), item, tier=tier))
            if rows:
                store.publish_market_candles(rows)
            report["responses"] += 1
            report["rows"] += len(rows)
    except (ValueError, OSError, KeyError, TypeError) as error:
        report["errors"].append(str(error))
        raise
    return report


def main():
    import json

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("inputs", nargs="+", type=Path)
    p.add_argument("--store", required=True, type=Path)
    p.add_argument("--metadata", required=True, type=Path)
    p.add_argument("--report", required=True, type=Path)
    a = p.parse_args()
    report = {"responses": 0, "rows": 0, "errors": []}
    try:
        paths = [
            f
            for path in a.inputs
            for f in (sorted(path.glob("*/*.json.gz")) if path.is_dir() else [path])
        ]
        parse(paths, Store(a.store), json.loads(a.metadata.read_text()), report=report)
    finally:
        atomic_json(a.report, report)


if __name__ == "__main__":
    main()
