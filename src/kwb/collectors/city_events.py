"""Public event candle requests, bounded continuations and semantic parity."""

from datetime import datetime
from math import floor

from kwb.collectors.kalshi_candles import BASE
from kwb.schemas import EventCandleResponseInput
from kwb.store import strict_json


def event_request(markets, *, start=None, end=None):
    if len(markets) != 6 or len({m["event_ticker"] for m in markets.values()}) != 1:
        raise ValueError("Event acquisition requires one six-market event")
    if any(m["tier"] != "live" for m in markets.values()):
        raise ValueError("Historical events must use per-market requests")
    first = next(iter(markets.values()))
    opened = min(
        floor(datetime.fromisoformat(m["open_time"]).timestamp()) for m in markets.values()
    )
    finish = int(datetime.fromisoformat(first["decision_at"]).timestamp())
    begin = opened if start is None else start
    stop = finish if end is None else end
    if any(
        m["decision_at"] != first["decision_at"] or m["series_ticker"] != first["series_ticker"]
        for m in markets.values()
    ):
        raise ValueError("Event markets disagree on identity or cutoff")
    if type(begin) is not int or type(stop) is not int or not opened <= begin <= stop <= finish:
        raise ValueError("Invalid event request bounds")
    return dict(
        url=BASE + f"/series/{first['series_ticker']}/events/{first['event_ticker']}/candlesticks",
        params=dict(start_ts=begin, end_ts=min(stop, begin + 799 * 60), period_interval=1),
    )


def validate_event_envelope(raw, metadata):
    env = raw.envelope
    if env.http_status != 200:
        raise ValueError("Cannot parse an unsuccessful event response")
    if (
        set(env.request_params) != {"start_ts", "end_ts", "period_interval"}
        or env.request_params["period_interval"] != 1
    ):
        raise ValueError("Unexpected event candle parameters")
    response = EventCandleResponseInput.model_validate(strict_json(env.body))
    tickers = response.market_tickers
    if len(tickers) != 6 or len(set(tickers)) != 6 or len(response.market_candlesticks) != 6:
        raise ValueError("Event candle market arrays do not describe six distinct markets")
    markets = {ticker: metadata[ticker] for ticker in tickers}
    spec = event_request(
        markets, start=env.request_params["start_ts"], end=env.request_params["end_ts"]
    )
    if spec["url"] != env.request_url or spec["params"] != env.request_params:
        raise ValueError("Event endpoint or time bounds disagree with market metadata")
    start, end = env.request_params["start_ts"], env.request_params["end_ts"]
    adjusted = response.adjusted_end_ts
    if not start <= adjusted <= end or adjusted == start and end > start:
        raise ValueError("Event adjusted_end_ts did not make valid forward progress")
    if sum(map(len, response.market_candlesticks)) > 5000:
        raise ValueError("Event exceeds documented aggregate candle cap")
    for ticker, candles in zip(tickers, response.market_candlesticks, strict=True):
        seen = set()
        opened = floor(datetime.fromisoformat(markets[ticker]["open_time"]).timestamp())
        for candle in candles:
            if (
                candle.end_period_ts in seen
                or not max(start, opened) <= candle.end_period_ts <= adjusted
            ):
                raise ValueError("Duplicate or out-of-bounds event candle")
            seen.add(candle.end_period_ts)
    return response, markets


def next_event_request(markets, previous, adjusted):
    start, end = previous["params"]["start_ts"], previous["params"]["end_ts"]
    if type(adjusted) is not int or not start <= adjusted <= end:
        raise ValueError("Invalid event continuation timestamp")
    if adjusted == end:
        return None
    if adjusted <= start:
        raise ValueError("Event continuation made no forward progress")
    # Inclusive overlap is checked by the shared publication conflict detector.
    return event_request(markets, start=adjusted, end=end)


def semantic_rows(rows):
    fields = (
        "ticker",
        "series_ticker",
        "event_ticker",
        "target_date",
        "end_period_at",
        "period_interval",
        "yes_bid_dollars",
        "yes_ask_dollars",
        "available_at",
        "availability_basis",
    )
    result = {}
    for row in rows:
        values = row.model_dump(mode="json")
        key = row.ticker, values["end_period_at"]
        semantic = {name: values[name] for name in fields}
        if key in result and result[key] != semantic:
            raise ValueError("Conflicting overlapping candle semantics")
        result[key] = semantic
    return [result[key] for key in sorted(result)]


def parity(event_rows, market_rows):
    event, per_market = semantic_rows(event_rows), semantic_rows(market_rows)
    return dict(passed=event == per_market, event_rows=len(event), market_rows=len(per_market))
