"""Candle acquisition safety and point-in-time properties."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from kwb.collectors.kalshi_candles import BASE, CandleCollector
from kwb.store import read_envelopes


class Clock:
    def __init__(self):
        self.value = datetime(2026, 12, 16, tzinfo=UTC)

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += timedelta(seconds=seconds)


class Response:
    def __init__(self, status=200, body=b'{"ticker":"X","candlesticks":[]}'):
        self.status, self.body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self):
        return self.body


def test_resuming_candle_collection_repeats_no_completed_requests_even_after_a_ledger_crash(
    tmp_path, monkeypatch
):
    import kwb.collectors.kalshi_candles as module

    clock, calls = Clock(), []
    plan = [
        {"url": BASE + "/historical/markets/X/candlesticks", "params": {"end_ts": i}}
        for i in range(3)
    ]

    def transport(request, **_):
        calls.append(request.full_url)
        return Response()

    collector = CandleCollector(
        tmp_path / "raw", tmp_path / "state", open_url=transport, now=clock.now, sleep=clock.sleep
    )
    real_atomic = module.atomic_json

    def crash(path, value):
        if path.name == "completed.json" and len(value) == 2:
            raise RuntimeError("crash after raw archive before ledger")
        return real_atomic(path, value)

    monkeypatch.setattr(module, "atomic_json", crash)
    with pytest.raises(RuntimeError, match="crash"):
        collector.collect(plan)
    monkeypatch.setattr(module, "atomic_json", real_atomic)
    paths = collector.collect(plan)
    assert len(calls) == len(set(calls)) == len(paths) == 3
    rows, _ = read_envelopes(paths, source="kalshi_candles")
    assert [r.envelope.body for r in rows] == [Response().body.decode()] * 3
    assert len(json.loads((tmp_path / "state/completed.json").read_text())) == 3


def test_candle_requests_are_spaced_at_least_one_second_apart_across_resumes(tmp_path):
    clock, starts = Clock(), []

    def transport(*_, **__):
        starts.append(clock.now())
        return Response()

    for i in range(3):
        collector = CandleCollector(
            tmp_path / "raw",
            tmp_path / str(i),
            open_url=transport,
            now=clock.now,
            sleep=clock.sleep,
        )
        collector.collect([{"url": BASE + "/historical/cutoff", "params": {"i": i}}])
    assert all((b - a).total_seconds() >= 1 for a, b in zip(starts, starts[1:], strict=False))


def test_any_candle_rate_limit_response_is_archived_and_stops_without_a_retry(tmp_path):
    clock, calls = Clock(), []

    def transport(*_, **__):
        calls.append(True)
        return Response(429, b'{"error":"rate limit"}')

    collector = CandleCollector(
        tmp_path / "raw", tmp_path / "state", open_url=transport, now=clock.now, sleep=clock.sleep
    )
    plan = [{"url": BASE + "/historical/cutoff", "params": {}}]
    with pytest.raises(ValueError, match="HTTP 429"):
        collector.collect(plan)
    with pytest.raises(ValueError, match="no retry"):
        collector.collect(plan)
    assert len(calls) == 1
    rows, _ = read_envelopes(
        sorted((tmp_path / "raw").glob("*/*.json.gz")), source="kalshi_candles"
    )
    assert rows[0].envelope.http_status == 429
    assert rows[0].envelope.body == '{"error":"rate limit"}'


def event_inputs():
    from datetime import date
    from types import SimpleNamespace

    from kwb.forecast.baselines import decision_time

    as_of = decision_time(date(2026, 12, 12))
    markets = [
        SimpleNamespace(ticker=str(i), open_time=as_of - timedelta(hours=4)) for i in range(6)
    ]
    candles = [
        SimpleNamespace(
            ticker=str(i),
            end_period_at=as_of - timedelta(minutes=60),
            available_at=as_of - timedelta(minutes=59),
            yes_bid_dollars="0.10",
            yes_ask_dollars="0.12",
        )
        for i in range(6)
    ]
    return as_of, markets, candles


def test_the_event_activity_guard_accepts_exactly_sixty_minutes_and_rejects_one_microsecond_more():
    from kwb.eval.candle_comparison import quotes_for_event

    as_of, markets, candles = event_inputs()
    assert quotes_for_event(markets, candles, as_of)[1] is None
    for c in candles:
        c.end_period_at -= timedelta(microseconds=1)
    assert quotes_for_event(markets, candles, as_of)[1] == "no recent event activity"


def test_an_old_quiet_bracket_is_kept_when_another_bracket_in_the_event_is_active():
    from kwb.eval.candle_comparison import quotes_for_event

    as_of, markets, candles = event_inputs()
    candles[0].end_period_at = as_of - timedelta(hours=3)
    candles[0].available_at = candles[0].end_period_at + timedelta(seconds=60)
    quotes, reason, max_age = quotes_for_event(markets, candles, as_of)
    assert reason is None and len(quotes) == 6
    assert next(q for q in quotes if q.ticker == "0").quote_at == candles[0].end_period_at
    assert max_age == timedelta(hours=4)


def test_missing_brackets_and_late_open_markets_are_ledgered_without_moving_the_decision_time():
    from kwb.eval.candle_comparison import quotes_for_event

    as_of, markets, candles = event_inputs()
    assert quotes_for_event(markets, candles[1:], as_of)[1] == "missing bracket quote"
    markets[0].open_time = as_of + timedelta(microseconds=1)
    assert quotes_for_event(markets, candles, as_of)[1] == "market opened after decision time"


@pytest.mark.parametrize("a,b", [(False, True), (True, False), (False, False)])
def test_either_failed_agreement_gate_blocks_the_scoring_call(a, b):
    from kwb.eval.candle_comparison import score_after_gates
    from kwb.eval.market_comparison import ComparisonStop

    calls = []
    with pytest.raises(ComparisonStop, match="scoring blocked"):
        score_after_gates({"passed": a}, {"passed": b}, lambda: calls.append(True))
    from kwb.eval.candle_comparison import run_history

    class NoReadsBeforeGate:
        def __getattr__(self, name):
            raise AssertionError("Scoring input was read before gates passed: " + name)

    with pytest.raises(ComparisonStop, match="scoring blocked"):
        run_history(
            NoReadsBeforeGate(),
            NoReadsBeforeGate(),
            NoReadsBeforeGate(),
            {"passed": a},
            {"passed": b},
            run_time=None,
            start=None,
            end=None,
        )
    assert calls == []
    assert score_after_gates({"passed": True}, {"passed": True}, lambda: "scored") == "scored"


def test_candle_comparisons_reuse_the_collected_day_validity_scoring_and_verdict_functions(
    monkeypatch,
):
    from datetime import date

    from kwb.eval import market_comparison as common
    from kwb.eval.candle_comparison import compare_candle_day

    as_of, markets, candles = event_inputs()
    calls = []

    def compare(*args, **kwargs):
        calls.append((args, kwargs))
        return None, "spread above 0.10"

    monkeypatch.setattr(common, "compare_day", compare)
    monkeypatch.setattr(common, "bracket_from_market", lambda m: m.ticker)
    assert compare_candle_day(date(2026, 12, 12), object(), markets, candles, "1") == (
        None,
        "spread above 0.10",
    )
    assert len(calls) == 1 and calls[0][1]["as_of"] == as_of
    assert calls[0][1]["max_age"] == timedelta(hours=4)


def test_gate_a_requires_ninety_five_percent_of_all_bracket_days_including_missing_candles():
    from datetime import date
    from types import SimpleNamespace

    from kwb.eval.candle_comparison import agreement_gate_a

    class Candles:
        def get_event_candles(self, *_):
            return [
                SimpleNamespace(ticker=str(i), yes_bid_dollars="0.11", yes_ask_dollars="0.13")
                for i in range(19)
            ]

    rows = [
        {
            "day": str(date(2026, 12, 12)),
            "quotes": [{"ticker": str(i), "bid": "0.10", "ask": "0.12"} for i in range(20)],
        }
    ]
    result = agreement_gate_a(rows, Candles())
    assert result["passed"] and result["matched"] == 19 and result["total"] == 20
    rows[0]["quotes"][0]["bid"] = "0.0999"
    result = agreement_gate_a(rows, Candles())
    assert not result["passed"] and result["matched"] == 18 and len(result["mismatches"]) == 2


def test_gate_b_checks_every_old_snapshot_in_its_age_band_and_requires_five_hundred():
    from datetime import date
    from types import SimpleNamespace

    from kwb.eval.candle_comparison import agreement_gate_b

    as_of, markets, candles = event_inputs()
    day = date(2026, 12, 12)
    c = candles[0]
    c.end_period_at = as_of - timedelta(hours=3)
    c.available_at = c.end_period_at + timedelta(seconds=60)
    snapshots = []

    class Candles:
        def get_event_candle_history(self, *_):
            return [c]

    class Snapshots:
        def get_event_market_history(self, *_):
            return snapshots

    def check():
        return agreement_gate_b(
            [day],
            Snapshots(),
            Candles(),
            {"0": {"target_date": str(day), "open_time": markets[0].open_time.isoformat()}},
        )

    for age in (10, 30, 60, 61):
        snapshots.extend(
            SimpleNamespace(
                ticker="0",
                available_at=c.end_period_at + timedelta(minutes=age),
                yes_bid_dollars="0.10",
                yes_ask_dollars="0.12",
                source_id=f"snapshot-{age}-{i}",
            )
            for i in range(200)
        )
    c.source_id = "candle"
    result = check()
    assert result["passed"] and result["total"] == 600 and result["matched"] == 600
    assert [b["total"] for b in result["age_bands"].values()] == [200, 200, 200]
    snapshots[:] = snapshots[:699]
    assert not check()["passed"] and check()["total"] == 499
    from copy import copy

    snapshots[:] = [copy(snapshots[-1]) for _ in range(600)]
    for q in snapshots[-30:]:
        q.yes_bid_dollars = "0.00"
    assert check()["passed"] and check()["matched"] == 570
    snapshots[-31].yes_bid_dollars = "0.00"
    assert not check()["passed"] and check()["matched"] == 569


def real_candle_inputs():
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures/kalshi_candles"
    return sorted(fixture.glob("*/*.json.gz")), json.loads((fixture / "metadata.json").read_text())


def test_real_historical_and_live_candles_parse_without_changing_quotes_or_receipt_provenance(
    tmp_path,
):
    from kwb.parse.kalshi_candles import parse
    from kwb.store import Store

    paths, metadata = real_candle_inputs()
    store = Store(tmp_path)
    report = parse(paths, store, metadata)
    assert report["responses"] == 2 and report["rows"] == 4 and report["errors"] == []
    before = store.get_market_candles("KXHIGHNY", datetime.max.replace(tzinfo=UTC))
    manifest = (tmp_path / "candle-manifest.json").read_bytes()
    parse(paths, store, metadata)
    assert (tmp_path / "candle-manifest.json").read_bytes() == manifest
    assert before == store.get_market_candles("KXHIGHNY", datetime.max.replace(tzinfo=UTC))
    assert {r.tier for r in before} == {"historical", "live"}
    raw, _ = read_envelopes(paths, source="kalshi_candles")
    for item in raw:
        body = json.loads(item.envelope.body)
        market = metadata[body["ticker"]]
        suffix = "" if market["tier"] == "historical" else "_dollars"
        parsed = {
            r.end_period_at.timestamp(): r
            for r in store.get_event_candle_history(
                "KXHIGHNY",
                datetime.fromisoformat(market["target_date"]).date(),
                datetime.max.replace(tzinfo=UTC),
            )
        }
        for candle in body["candlesticks"]:
            row = parsed[candle["end_period_ts"]]
            assert row.yes_bid_dollars == candle["yes_bid"]["close" + suffix]
            assert row.yes_ask_dollars == candle["yes_ask"]["close" + suffix]
            assert row.received_at == item.envelope.received_at
            assert row.source_sha256 == item.sha256
    assert all(
        r.received_at > r.available_at and r.available_at == r.end_period_at + timedelta(seconds=60)
        for r in before
    )


def test_candles_become_visible_exactly_sixty_seconds_after_period_end(tmp_path):
    from kwb.parse.kalshi_candles import parse
    from kwb.store import Store

    paths, metadata = real_candle_inputs()
    store = Store(tmp_path)
    parse(paths, store, metadata)
    for market in metadata.values():
        day = datetime.fromisoformat(market["target_date"]).date()
        history = store.get_event_candle_history("KXHIGHNY", day, datetime.max.replace(tzinfo=UTC))
        for row in history:
            at = row.available_at
            assert row.availability_basis == "period_end_plus_60s"
            assert row not in store.get_market_candles("KXHIGHNY", at - timedelta(microseconds=1))
            assert row in store.get_market_candles("KXHIGHNY", at)
            assert row in store.get_market_candles("KXHIGHNY", at + timedelta(microseconds=1))
            for cutoff in (at - timedelta(microseconds=1), at, at + timedelta(microseconds=1)):
                plain = [
                    r for r in store.get_market_candles("KXHIGHNY", cutoff) if r.target_date == day
                ]
                assert store.get_event_candles("KXHIGHNY", day, cutoff) == plain


def test_inclusive_chunk_overlaps_preserve_identical_rows_and_conflicting_quotes_raise(tmp_path):
    from kwb.parse.kalshi_candles import parse
    from kwb.store import Store, StoreError

    paths, metadata = real_candle_inputs()
    store = Store(tmp_path)
    parse(paths, store, metadata)
    old = store.get_market_candles("KXHIGHNY", datetime.max.replace(tzinfo=UTC))[0]
    second = old.model_copy(update={"source_id": old.source_id + "-overlap"})
    store.publish_market_candles([second])
    assert (
        len(
            [
                r
                for r in store.get_event_candle_history(
                    "KXHIGHNY", old.target_date, datetime.max.replace(tzinfo=UTC)
                )
                if r.end_period_at == old.end_period_at
            ]
        )
        == 1
    )
    with pytest.raises(StoreError, match="disagree"):
        store.publish_market_candles(
            [
                old.model_copy(
                    update={"source_id": old.source_id + "-bad", "yes_bid_dollars": "0.75"}
                )
            ]
        )


def test_each_bracket_uses_the_latest_visible_candle_since_open_without_a_bracket_age_limit():
    from copy import copy

    from kwb.eval.candle_comparison import quotes_for_event

    as_of, markets, candles = event_inputs()
    newest = copy(candles[0])
    newest.end_period_at = as_of - timedelta(seconds=60)
    newest.available_at = as_of
    newest.yes_bid_dollars = "0.13"
    unavailable = copy(newest)
    unavailable.end_period_at = as_of
    unavailable.available_at = as_of + timedelta(seconds=60)
    unavailable.yes_bid_dollars = "0.99"
    before_open = copy(newest)
    before_open.end_period_at = markets[0].open_time - timedelta(seconds=60)
    before_open.available_at = before_open.end_period_at + timedelta(seconds=60)
    quotes, reason, _ = quotes_for_event(
        markets, [unavailable, newest, *candles, before_open], as_of
    )
    assert reason is None
    selected = next(q for q in quotes if q.ticker == newest.ticker)
    assert selected.bid == "0.13" and selected.quote_at == newest.end_period_at


def test_the_event_snapshot_history_accessor_matches_plain_reads_at_microsecond_boundaries(
    tmp_path,
):
    from pathlib import Path

    from kwb.parse.kalshi import parse
    from kwb.store import Store

    source = Path(__file__).parent / "fixtures/kalshi/2026-11-10T220044.749404Z.json.gz"
    store = Store(tmp_path)
    parse([source], store)
    cutoff = datetime(2026, 11, 10, 22, 0, 44, 749404, tzinfo=UTC)
    start = datetime(2026, 11, 10, tzinfo=UTC)
    for delta in (-1, 0, 1):
        moment = cutoff + timedelta(microseconds=delta)
        plain = store.get_market_history("KXHIGHLAX", start, moment)
        assert bool(plain) == (delta >= 0)
        for day in {r.target_date for r in plain}:
            assert store.get_event_market_history("KXHIGHLAX", day, start, moment) == [
                r for r in plain if r.target_date == day
            ]


def test_candle_history_keeps_the_full_window_and_precollection_result_separate_without_refitting(
    monkeypatch,
):
    from datetime import date
    from types import SimpleNamespace

    from kwb.eval import market_comparison as common
    from kwb.eval.candle_comparison import run_history
    from kwb.forecast.baselines import FittedHigh, decision_time

    shared_calls = []
    original = common.bootstrap_difference

    def shared_verdict(values, **kwargs):
        shared_calls.append(list(values))
        return {**original(values, **kwargs), "shared_verdict_marker": True}

    monkeypatch.setattr(common, "bootstrap_difference", shared_verdict)
    days = [date(2026, 10, 6), date(2026, 10, 7)]
    market_rows = []
    predictions = []
    candles_by_day = {}
    dist = FittedHigh(70, ((70.0, 1),), 3.0, 70.0, 3.0, 30)
    for day in days:
        cutoff = decision_time(day)
        candles_by_day[day] = []
        predictions.append(
            {
                "day": str(day),
                "as_of": cutoff.isoformat(),
                "distribution": dist.to_dict(),
                "config_commit": "synthetic",
            }
        )
        for i, (lo, hi) in enumerate(
            [(None, 65), (66, 67), (68, 69), (70, 71), (72, 73), (74, None)]
        ):
            ticker = f"{day}-{i}"
            market_rows.append(
                SimpleNamespace(
                    ticker=ticker,
                    event_ticker=str(day),
                    target_date=day,
                    open_time=cutoff - timedelta(hours=4),
                    lower_bound_f=lo,
                    upper_bound_f=hi,
                    lower_inclusive=True,
                    upper_inclusive=True,
                    label_status="labeled",
                    label="yes" if i == 3 else "no",
                )
            )
            candles_by_day[day].append(
                SimpleNamespace(
                    ticker=ticker,
                    end_period_at=cutoff - timedelta(minutes=1),
                    available_at=cutoff,
                    yes_bid_dollars="0.10",
                    yes_ask_dollars="0.14",
                )
            )
    report = run_history(
        SimpleNamespace(get_event_candles=lambda s, d, a: candles_by_day[d]),
        SimpleNamespace(
            get_settlements=lambda *a: market_rows, get_observed_target_dates=lambda *a: days
        ),
        SimpleNamespace(get_frozen_predictions=lambda *a: predictions),
        {"passed": True},
        {"passed": True},
        run_time=datetime.now(UTC),
        start=days[0],
        end=days[-1],
    )
    assert (
        report["summary"]["days_scored"] == 2
        and report["before_collected_period"]["days_scored"] == 1
    )
    assert report["ledger"] == [] and {r["day"] for r in report["rows"]} == {str(d) for d in days}
    assert len(shared_calls) == 4
    assert report["summary"]["brier"]["shared_verdict_marker"] is True
    assert report["before_collected_period"]["rps"]["shared_verdict_marker"] is True
    assert report["quarters_descriptive"]["2026-Q4"]["days_scored"] == 2
    assert report["settlement_periods_descriptive"]["TWC from 2026-08-14"]["days_scored"] == 2


@pytest.mark.parametrize("body", [b'{"unparsed":  1.2300}\n', b"\xff\x00exact bytes"])
def test_candle_responses_are_archived_unmodified_before_they_can_be_parsed(tmp_path, body):
    import base64

    clock = Clock()
    collector = CandleCollector(
        tmp_path / "raw",
        tmp_path / "state",
        open_url=lambda *a, **k: Response(body=body),
        now=clock.now,
        sleep=clock.sleep,
    )
    paths = collector.collect([{"url": BASE + "/historical/cutoff", "params": {}}])
    raw, _ = read_envelopes(paths, source="kalshi_candles")
    env = raw[0].envelope
    archived = (
        base64.b64decode(env.body, validate=True)
        if env.body_encoding == "base64"
        else env.body.encode()
    )
    assert archived == body


def test_a_resumed_real_candle_run_has_identical_rows_to_an_uninterrupted_run(
    tmp_path, monkeypatch
):
    import kwb.collectors.kalshi_candles as module
    from kwb.parse.kalshi_candles import parse
    from kwb.store import Store

    paths, metadata = real_candle_inputs()
    raw, _ = read_envelopes(paths, source="kalshi_candles")
    plan = [{"url": r.envelope.request_url, "params": r.envelope.request_params} for r in raw]
    bodies = {r.envelope.request_url: r.envelope.body.encode() for r in raw}

    def collect(root, crash):
        clock = Clock()
        calls = []

        def transport(request, **_):
            url = request.full_url.split("?")[0]
            calls.append(url)
            assert request.get_method() == "GET" and "Authorization" not in request.headers
            return Response(body=bodies[url])

        collector = CandleCollector(
            root / "raw", root / "state", open_url=transport, now=clock.now, sleep=clock.sleep
        )
        original = module.atomic_json
        if crash:

            def fail(path, value):
                if path.name == "completed.json" and len(value) == 1:
                    raise RuntimeError("after archive")
                original(path, value)

            monkeypatch.setattr(module, "atomic_json", fail)
            with pytest.raises(RuntimeError, match="after archive"):
                collector.collect(plan)
            monkeypatch.setattr(module, "atomic_json", original)
        saved = collector.collect(plan)
        assert len(calls) == len(set(calls)) == 2
        store = Store(root / "data")
        parse(saved, store, metadata)
        return [
            row
            for market in metadata.values()
            for row in store.get_event_candle_history(
                "KXHIGHNY",
                datetime.fromisoformat(market["target_date"]).date(),
                datetime.max.replace(tzinfo=UTC),
            )
        ]

    assert collect(tmp_path / "uninterrupted", False) == collect(tmp_path / "resumed", True)


def test_interrupted_raw_publication_leaves_no_partial_response_that_a_resume_can_parse(
    tmp_path, monkeypatch
):
    import kwb.collectors.kalshi_candles as module

    clock = Clock()
    calls = []

    def transport(*args, **kwargs):
        calls.append(True)
        return Response()

    collector = CandleCollector(
        tmp_path / "raw", tmp_path / "state", open_url=transport, now=clock.now, sleep=clock.sleep
    )
    original = module.gzip.compress

    def interrupt(payload):
        raise RuntimeError("interrupted compression")

    monkeypatch.setattr(module.gzip, "compress", interrupt)
    plan = [{"url": BASE + "/historical/cutoff", "params": {}}]
    with pytest.raises(RuntimeError, match="interrupted compression"):
        collector.collect(plan)
    assert list((tmp_path / "raw").glob("*/*.json.gz")) == []
    monkeypatch.setattr(module.gzip, "compress", original)
    saved = collector.collect(plan)
    raw, _ = read_envelopes(saved, source="kalshi_candles")
    assert len(calls) == 2 and len(raw) == 1 and raw[0].envelope.body == Response().body.decode()


def test_real_fractional_market_open_times_accept_the_documented_integer_second_request_boundary(
    tmp_path,
):
    from math import floor
    from pathlib import Path

    from kwb.parse.kalshi_candles import parse
    from kwb.store import Store

    fixture = Path(__file__).parent / "fixtures/kalshi_candle_fractional_open"
    paths = sorted(fixture.glob("*.json.gz"))
    metadata = json.loads((fixture / "metadata.json").read_text())
    store = Store(tmp_path)
    raw, _ = read_envelopes(paths, source="kalshi_candles")
    opened = datetime.fromisoformat(next(iter(metadata.values()))["open_time"])
    assert opened.microsecond == 967579
    assert raw[0].envelope.request_params["start_ts"] == floor(opened.timestamp())
    assert parse(paths, store, metadata)["rows"] == 2
    rows = store.get_market_candles("KXHIGHNY", datetime.max.replace(tzinfo=UTC))
    assert len(rows) == 1 and rows[0].end_period_at >= opened
