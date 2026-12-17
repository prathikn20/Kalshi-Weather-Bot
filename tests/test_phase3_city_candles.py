"""Event identity, aggregate limits, continuation and original provenance."""

import copy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from kwb.collectors.city_events import (
    event_request,
    next_event_request,
    parity,
    validate_event_envelope,
)
from kwb.parse.kalshi_candles import candle_row
from kwb.store import Store


def event_fixture():
    decision = datetime(2026, 12, 11, 18, tzinfo=UTC)
    markets = {
        f"KXHIGHAUS-26DEC12-B{i}": dict(
            station="KAUS",
            series_ticker="KXHIGHAUS",
            event_ticker="KXHIGHAUS-26DEC12",
            target_date="2026-12-12",
            open_time=(decision - timedelta(hours=48)).isoformat(),
            decision_at=decision.isoformat(),
            tier="live",
            gate_only=False,
        )
        for i in range(6)
    }
    spec = event_request(markets)
    candle = dict(
        end_period_ts=spec["params"]["start_ts"] + 60,
        yes_bid={
            k: "0.10" for k in ("open_dollars", "high_dollars", "low_dollars", "close_dollars")
        },
        yes_ask={
            k: "0.14" for k in ("open_dollars", "high_dollars", "low_dollars", "close_dollars")
        },
        price={},
        volume_fp="0.00",
        open_interest_fp="0.00",
    )
    body = dict(
        market_tickers=list(markets),
        market_candlesticks=[[copy.deepcopy(candle)] for _ in markets],
        adjusted_end_ts=spec["params"]["end_ts"],
    )
    env = SimpleNamespace(
        request_url=spec["url"],
        request_params=spec["params"],
        http_status=200,
        body=json.dumps(body),
        requested_at=decision + timedelta(days=5),
        received_at=decision + timedelta(days=5, seconds=1),
    )
    return (
        markets,
        spec,
        body,
        SimpleNamespace(envelope=env, source_id="original-event-source", sha256="a" * 64),
    )


def test_event_windows_respect_the_aggregate_cap_and_follow_adjusted_end_timestamps():
    markets, spec, _body, _raw = event_fixture()
    assert 6 * ((spec["params"]["end_ts"] - spec["params"]["start_ts"]) // 60 + 1) <= 5000
    adjusted = spec["params"]["start_ts"] + 600
    following = next_event_request(markets, spec, adjusted)
    assert following["params"]["start_ts"] == adjusted
    assert following["params"]["end_ts"] == spec["params"]["end_ts"]
    assert next_event_request(markets, spec, spec["params"]["end_ts"]) is None
    with pytest.raises(ValueError, match="no forward progress"):
        next_event_request(markets, spec, spec["params"]["start_ts"])
    for m in markets.values():
        m["tier"] = "historical"
    with pytest.raises(ValueError, match="Historical"):
        event_request(markets)


@pytest.mark.parametrize("fault", ["array", "ticker", "period", "adjusted", "milliseconds"])
def test_event_response_identity_arrays_and_complete_time_coverage_are_strictly_validated(fault):
    markets, _spec, body, raw = event_fixture()
    assert validate_event_envelope(raw, markets)[1] == markets
    if fault == "array":
        body["market_candlesticks"].pop()
    elif fault == "ticker":
        body["market_tickers"][0] = body["market_tickers"][1]
    elif fault == "period":
        body["market_candlesticks"][0][0]["end_period_ts"] = body["adjusted_end_ts"] + 60
    elif fault == "adjusted":
        body["adjusted_end_ts"] = raw.envelope.request_params["start_ts"]
    else:
        raw.envelope.request_params["start_ts"] *= 1000
    raw.envelope.body = json.dumps(body)
    with pytest.raises((ValueError, KeyError)):
        validate_event_envelope(raw, markets)


def test_event_source_partitions_preserve_original_raw_provenance_for_all_six_markets(tmp_path):
    markets, _spec, _body, raw = event_fixture()
    response, _ = validate_event_envelope(raw, markets)
    store, rows = Store(tmp_path), []
    for ticker, candles in zip(response.market_tickers, response.market_candlesticks, strict=True):
        row = candle_row(candles[0], dict(markets[ticker], ticker=ticker), raw, tier="live")
        assert row.source_id == raw.source_id and row.source_sha256 == raw.sha256
        assert store.publish_market_candles([row], source_partition=ticker)
        assert not store.publish_market_candles([row], source_partition=ticker)
        rows.append(row)
    visible = store.get_event_candles("KXHIGHAUS", rows[0].target_date, rows[0].available_at)
    assert len(visible) == 6
    assert (
        store.get_event_candles(
            "KXHIGHAUS", rows[0].target_date, rows[0].available_at - timedelta(microseconds=1)
        )
        == []
    )
    with pytest.raises(ValueError, match="partition"):
        store.publish_market_candles([rows[0]], source_partition="wrong-ticker")
    manifest = json.loads((tmp_path / "candle-manifest.json").read_bytes())
    assert len(manifest["sources"]) == 6


def test_event_parity_checks_quote_semantics_and_coverage_while_preserving_receipts():
    markets, _spec, _body, raw = event_fixture()
    response, _ = validate_event_envelope(raw, markets)
    rows = [
        candle_row(candles[0], dict(markets[t], ticker=t), raw, tier="live")
        for t, candles in zip(response.market_tickers, response.market_candlesticks, strict=True)
    ]
    market_rows = [
        r.model_copy(
            update=dict(
                source_id="per-market-source", received_at=r.received_at + timedelta(seconds=1)
            )
        )
        for r in rows
    ]
    assert parity(rows, market_rows)["passed"]
    assert not parity(rows, market_rows[:-1])["passed"]
    altered = [r.model_copy(update=dict(yes_bid_dollars="0.11")) for r in market_rows]
    assert not parity(rows, altered)["passed"]


def test_event_acquisition_fills_truncated_ranges_without_repeating_completed_requests(
    tmp_path, monkeypatch
):
    from kwb.collectors.kalshi_candles import request_key
    from kwb.ops import cities_candles as module

    markets, spec, original_body, original_raw = event_fixture()
    raw, requests, known = [], [], set()

    class Collector:
        state_root = tmp_path

        def collect(self, specs):
            for request in specs:
                key = request_key(request["url"], request["params"])
                if key in known:
                    continue
                known.add(key)
                requests.append(copy.deepcopy(request))
                start, end = request["params"]["start_ts"], request["params"]["end_ts"]
                body = copy.deepcopy(original_body)
                body["adjusted_end_ts"] = start + 600 if len(requests) == 1 else end
                for candles in body["market_candlesticks"]:
                    candles[0]["end_period_ts"] = start + 60
                env = SimpleNamespace(
                    **{
                        **original_raw.envelope.__dict__,
                        "request_url": request["url"],
                        "request_params": request["params"],
                        "body": json.dumps(body),
                    }
                )
                raw.append(SimpleNamespace(envelope=env, locator=str(tmp_path / str(len(raw)))))

    monkeypatch.setattr(module, "completed_paths", lambda state: [r.locator for r in raw])
    monkeypatch.setattr(module, "read_envelopes", lambda *args, **kwargs: (raw, []))
    collector = Collector()
    assert len(module.complete_event_ranges(collector, [spec], markets)) == 2
    assert len(requests) == 2
    assert requests[1]["params"]["start_ts"] == requests[0]["params"]["start_ts"] + 600
    assert requests[1]["params"]["end_ts"] == requests[0]["params"]["end_ts"]
    module.complete_event_ranges(collector, [spec], markets)
    assert len(requests) == 2


def test_real_event_pilot_responses_and_per_market_responses_have_identical_normalized_rows(
    tmp_path,
):
    from pathlib import Path

    from kwb.ops.cities_candles import CapturedRows
    from kwb.parse.kalshi_candles import parse

    root = Path("tests/fixtures/city_events")
    if not root.exists():
        pytest.skip("Real fixture is captured only after the PR 2 committed-config pilot")
    metadata = json.loads((root / "metadata.json").read_bytes())
    event, markets = CapturedRows(), CapturedRows()
    parse(sorted((root / "event").glob("*.json.gz")), event, metadata)
    parse(sorted((root / "markets").glob("*.json.gz")), markets, metadata)
    result = parity(event.rows, markets.rows)
    assert result["passed"] and result["event_rows"] > 0
