"""Task-only disk and rate policies preserve the legacy collector contract."""

import json
import sys
from datetime import UTC, datetime, timedelta
from http.client import IncompleteRead

import pytest

from kwb.collectors.kalshi_candles import BASE, CandleCollector
from kwb.collectors.kalshi_task_policy import KalshiTaskPolicy, KalshiTaskStopped
from kwb.ops.download_budget import TaskDiskBudget
from kwb.store import read_envelopes


def test_an_incomplete_http_body_resumes_the_fixed_raw_plan_without_marking_it_complete(
    tmp_path, monkeypatch
):
    import kwb.ops.cities_candle_raw as module

    state = tmp_path / "state/phase3-cities"
    state.mkdir(parents=True)
    (state / "candle-request-plan.json").write_text(
        json.dumps(dict(runner_commit="fixed", historical=[dict(url="fixture", params={})]))
    )
    monkeypatch.setattr(
        sys, "argv", ["cities_candle_raw", "--root", str(tmp_path), "--stage", "collect"]
    )
    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda args, **kwargs: "" if "status" in args else "fixed\n",
    )
    calls, sleeps = [], []

    class Collector:
        def __init__(self, *args, **kwargs):
            pass

        def collect(self, plan):
            calls.append(plan)
            if len(calls) == 1:
                raise IncompleteRead(b"")
            return []

    monkeypatch.setattr(module, "CandleCollector", Collector)
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    module.main()
    assert len(calls) == 2 and calls[0] == calls[1]
    assert sleeps == [30]
    assert json.loads((state / "candle-status.json").read_bytes())["status"] == "complete"


class Clock:
    def __init__(self):
        self.value = datetime(2026, 12, 17, tzinfo=UTC)
        self.sleeps = []

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += timedelta(seconds=seconds)


class Response:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self):
        return json.dumps({"status": self.status}).encode()


def test_separate_task_raw_roots_share_one_request_per_second_before_any_rate_limit(tmp_path):
    clock, starts = Clock(), []
    policy = KalshiTaskPolicy(tmp_path / "policy", now=clock.now, sleep=clock.sleep)
    for index in range(3):
        collector = CandleCollector(
            tmp_path / str(index) / "raw",
            tmp_path / str(index) / "state",
            now=clock.now,
            sleep=clock.sleep,
            task_policy=policy,
            open_url=lambda *a, **k: starts.append(clock.now()) or Response(200),
        )
        collector.collect([dict(url=BASE + "/historical/cutoff", params=dict(i=index))])
    assert all((b - a).total_seconds() >= 1 for a, b in zip(starts, starts[1:], strict=False))


def test_the_first_task_429_is_archived_before_a_thirty_minute_pause_and_permanent_slower_pacing(
    tmp_path,
):
    clock, starts = Clock(), []
    statuses = iter([429, 200, 200])
    raw = tmp_path / "raw"
    policy = KalshiTaskPolicy(tmp_path / "policy", now=clock.now, sleep=clock.sleep)

    def transport(*_, **__):
        starts.append(clock.now())
        if len(starts) == 2:
            rows, _ = read_envelopes(sorted(raw.glob("*/*.json.gz")), source="kalshi_candles")
            assert [r.envelope.http_status for r in rows] == [429]
            assert (starts[1] - starts[0]).total_seconds() >= 1800
        return Response(next(statuses))

    c = CandleCollector(
        raw,
        tmp_path / "state",
        open_url=transport,
        now=clock.now,
        sleep=clock.sleep,
        task_policy=policy,
    )
    plan = [{"url": BASE + "/historical/cutoff", "params": {"i": i}} for i in range(2)]
    assert len(c.collect(plan)) == 2
    assert (starts[2] - starts[1]).total_seconds() >= 2
    assert policy.load()["rate_seconds"] == 2
    assert max(clock.sleeps) <= 60
    assert len(c.collect(plan)) == 2 and len(starts) == 3
    # Another client and raw root share the same permanent clock.
    d = CandleCollector(
        tmp_path / "other-raw",
        tmp_path / "other-state",
        open_url=lambda *a, **k: starts.append(clock.now()) or Response(200),
        now=clock.now,
        sleep=clock.sleep,
        task_policy=policy,
    )
    d.collect([{"url": BASE + "/historical/cutoff", "params": {"i": 3}}])
    assert (starts[3] - starts[2]).total_seconds() >= 2


def test_the_second_task_429_stops_all_task_kalshi_clients_after_archiving_it(tmp_path):
    clock, calls = Clock(), []
    policy = KalshiTaskPolicy(tmp_path / "policy", now=clock.now, sleep=clock.sleep)

    def transport(*_, **__):
        calls.append(True)
        return Response(429)

    c = CandleCollector(
        tmp_path / "raw",
        tmp_path / "state",
        open_url=transport,
        now=clock.now,
        sleep=clock.sleep,
        task_policy=policy,
    )
    plan = [{"url": BASE + "/historical/cutoff", "params": {}}]
    with pytest.raises(KalshiTaskStopped, match="second Kalshi 429"):
        c.collect(plan)
    rows, _ = read_envelopes(
        sorted((tmp_path / "raw").glob("*/*.json.gz")), source="kalshi_candles"
    )
    assert len(rows) == len(calls) == 2
    with pytest.raises(KalshiTaskStopped):
        c.collect(plan)
    other = KalshiTaskPolicy(tmp_path / "policy", now=clock.now, sleep=clock.sleep)
    with pytest.raises(KalshiTaskStopped):
        other.before_request()
    assert len(calls) == 2


def test_shared_disk_reservations_refuse_eight_gb_growth_and_twelve_gb_free_boundaries(tmp_path):
    free = [25_000_000_000]
    budget = TaskDiskBudget(tmp_path, free_bytes=lambda: free[0])
    budget.check()
    free[0] = 17_000_000_000
    budget.check()
    with pytest.raises(RuntimeError, match="eight GB"):
        budget.check(1)
    with pytest.raises(RuntimeError, match="eight GB"), budget.reserve(1):
        pass
    other = TaskDiskBudget(tmp_path / "other", free_bytes=lambda: free[0], cap=99_000_000_000)
    other.check()
    free[0] = 12_000_000_000
    other.check()
    with pytest.raises(RuntimeError, match="twelve GB"):
        other.check(1)
    free[0] = 20_000_000_000
    with other.reserve(7_000_000_000):
        shared = TaskDiskBudget(tmp_path / "other", free_bytes=lambda: free[0], cap=99_000_000_000)
        with pytest.raises(RuntimeError, match="twelve GB"):
            shared.check(1_000_000_001)


def test_a_disk_stop_happens_before_any_candle_network_request(tmp_path):
    budget = TaskDiskBudget(tmp_path / "budget", free_bytes=lambda: 11_000_000_000)
    calls = []
    collector = CandleCollector(
        tmp_path / "raw",
        tmp_path / "state",
        budget=budget,
        open_url=lambda *a, **k: calls.append(True),
    )
    with pytest.raises(RuntimeError, match="twelve GB"):
        collector.collect([{"url": BASE + "/historical/cutoff", "params": {}}])
    assert calls == []


def test_raw_candle_request_planning_routes_only_pre_cutoff_events_to_background_acquisition():
    from types import SimpleNamespace

    from kwb.ops.cities_candle_raw import CITIES, build_plan

    cutoff = datetime(2026, 10, 16, tzinfo=UTC)
    now = datetime(2026, 12, 17, tzinfo=UTC)

    class Source:
        def get_settlements(self, series, as_of):
            assert as_of == now
            return [
                SimpleNamespace(
                    ticker=f"{series}-{y}-B1",
                    series_ticker=series,
                    event_ticker=f"{series}-{y}",
                    target_date=datetime(y, 11, 2, tzinfo=UTC).date(),
                    open_time=datetime(y, 11, 1, 12, tzinfo=UTC),
                    settlement_ts=datetime(y, 11, 3, tzinfo=UTC),
                )
                for y in (2024, 2026)
            ]

        def get_observed_target_dates(self, series, as_of):
            return [datetime(2026, 12, 15, tzinfo=UTC).date()]

        def get_event_market_history(self, series, day, start, end):
            return [
                SimpleNamespace(
                    ticker=f"{series}-gate-{i}",
                    event_ticker=f"{series}-gate",
                    open_time=datetime(2026, 12, 14, 12, tzinfo=UTC),
                )
                for i in range(6)
            ]

    plan = build_plan(Source(), cutoff, now)
    assert len(plan["historical"]) == len(CITIES) == 6
    assert len(plan["deferred"]) == 42
    assert sum(m["gate_only"] for m in plan["metadata"].values()) == 36
    assert all(
        "/historical/markets/" in r["url"] and "-2024-" in r["url"] for r in plan["historical"]
    )
    assert all("/series/" in r["url"] for r in plan["deferred"])
    assert plan["ledger"] == []


def test_raw_candle_request_windows_cover_fractional_opening_and_split_without_missing_periods():
    from kwb.ops.cities_candle_raw import request_windows

    opened = datetime(2026, 1, 1, 0, 0, 0, 123456, tzinfo=UTC)
    decision = opened + timedelta(days=8)
    windows = request_windows(opened, decision)
    assert windows[0]["start_ts"] == int(opened.timestamp())
    assert windows[-1]["end_ts"] == int(decision.timestamp())
    assert all(r["end_ts"] - r["start_ts"] <= 4999 * 60 for r in windows)
    assert all(a["end_ts"] == b["start_ts"] for a, b in zip(windows, windows[1:], strict=False))
    assert request_windows(decision, opened) == []
