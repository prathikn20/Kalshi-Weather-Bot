"""PR 2 public event pilot, deferred acquisition and complete raw candle replay."""

import argparse
import json
import subprocess
from collections import defaultdict
from datetime import datetime
from math import floor
from pathlib import Path

from kwb.collectors.city_events import (
    event_request,
    next_event_request,
    parity,
    validate_event_envelope,
)
from kwb.collectors.kalshi_candles import BASE, CandleCollector, request_key
from kwb.collectors.kalshi_task_policy import KalshiTaskPolicy
from kwb.ops.cities_candle_raw import CITIES
from kwb.parse.kalshi_candles import parse
from kwb.store import Store, atomic_json, read_envelopes


def completed_paths(root):
    ledger = root / "completed.json"
    values = json.loads(ledger.read_bytes()).values() if ledger.exists() else []
    return [Path(r["path"]) for r in values if r["status"] == 200]


def event_markets(metadata):
    events = defaultdict(dict)
    for ticker, market in metadata.items():
        if market["tier"] == "live":
            events[market["event_ticker"]][ticker] = market
    return dict(events)


def nominal_event_requests(events):
    requests = []
    for _event, markets in sorted(events.items()):
        first = next(iter(markets.values()))
        finish = int(datetime.fromisoformat(first["decision_at"]).timestamp())
        begin = min(
            floor(datetime.fromisoformat(m["open_time"]).timestamp()) for m in markets.values()
        )
        if begin > finish:
            continue
        while True:
            spec = event_request(markets, start=begin)
            requests.append(spec)
            if spec["params"]["end_ts"] == finish:
                break
            begin = spec["params"]["end_ts"]
    return requests


def complete_event_ranges(collector, requests, metadata):
    collector.collect(requests)
    while True:
        paths = completed_paths(collector.state_root)
        raw, _ = read_envelopes(paths, source="kalshi_candles")
        known = {request_key(r.envelope.request_url, r.envelope.request_params) for r in raw}
        repairs = {}
        for item in raw:
            if "/events/" not in item.envelope.request_url:
                continue
            response, markets = validate_event_envelope(item, metadata)
            env = item.envelope
            spec = next_event_request(
                markets,
                dict(url=env.request_url, params=env.request_params),
                response.adjusted_end_ts,
            )
            if spec is not None:
                identity = request_key(spec["url"], spec["params"])
                if identity not in known:
                    repairs[identity] = spec
        if not repairs:
            return paths
        collector.collect(list(repairs.values()))


class CapturedRows:
    def __init__(self):
        self.rows = []

    def publish_market_candles(self, rows, **kwargs):
        self.rows.extend(rows)


def pilot(root, plan, collector):
    state = root / "state/phase3-cities"
    report_path = state / "event-pilot.json"
    if report_path.exists():
        return json.loads(report_path.read_bytes())
    metadata = plan["metadata"]
    groups = event_markets(metadata)
    chosen = {}
    for station in CITIES:
        eligible = [
            (event, markets)
            for event, markets in groups.items()
            if all(m["station"] == station and not m["gate_only"] for m in markets.values())
            and len(markets) == 6
            and all(
                datetime.fromisoformat(m["open_time"]) <= datetime.fromisoformat(m["decision_at"])
                for m in markets.values()
            )
        ]
        if not eligible:
            raise ValueError("STOP: no eligible documented event pilot for " + station)
        event, markets = max(eligible, key=lambda pair: next(iter(pair[1].values()))["target_date"])
        chosen[station] = event, markets
    event_specs, market_specs = [], []
    for _station, (_event, markets) in chosen.items():
        first = next(iter(markets.values()))
        finish = int(datetime.fromisoformat(first["decision_at"]).timestamp())
        begin = max(
            min(
                floor(datetime.fromisoformat(m["open_time"]).timestamp()) for m in markets.values()
            ),
            finish - 720 * 60,
        )
        event_specs.append(event_request(markets, start=begin, end=finish))
        for ticker, market in markets.items():
            market_specs.append(
                dict(
                    url=BASE + f"/series/{market['series_ticker']}/markets/{ticker}/candlesticks",
                    params=dict(
                        start_ts=max(
                            begin, floor(datetime.fromisoformat(market["open_time"]).timestamp())
                        ),
                        end_ts=finish,
                        period_interval=1,
                    ),
                )
            )
    try:
        complete_event_ranges(collector, event_specs, metadata)
    except ValueError:
        raw, _ = read_envelopes(
            sorted(collector.raw_root.glob("*/*.json.gz")), source="kalshi_candles"
        )
        failed = [r for r in raw if r.envelope.http_status != 200 and r.envelope.http_status != 429]
        if not failed:
            raise
        report = dict(
            passed=False,
            reason="optional event endpoint returned a non-200 response",
            responses=[dict(path=r.locator, status=r.envelope.http_status) for r in failed],
        )
        atomic_json(report_path, report)
        return report
    collector.collect(market_specs)
    raw, _ = read_envelopes(completed_paths(collector.state_root), source="kalshi_candles")
    event_rows, market_rows = CapturedRows(), CapturedRows()
    parse(
        [Path(r.locator) for r in raw if "/events/" in r.envelope.request_url], event_rows, metadata
    )
    parse(
        [Path(r.locator) for r in raw if "/events/" not in r.envelope.request_url],
        market_rows,
        metadata,
    )
    cities = {}
    for station, (event, markets) in chosen.items():
        tickers = set(markets)
        comparison = parity(
            [r for r in event_rows.rows if r.ticker in tickers],
            [r for r in market_rows.rows if r.ticker in tickers],
        )
        if not comparison["event_rows"]:
            comparison.update(passed=False, reason="empty pilot cannot establish parity")
        cities[station] = dict(event=event, **comparison)
    report = dict(
        passed=all(r["passed"] for r in cities.values()),
        cities=cities,
        provenance="original request/receipt/source identities retained separately",
        documented_cap="5000 periods in aggregate across event markets",
    )
    atomic_json(report_path, report)
    return report


def collect_deferred(root, plan, use_events, collector):
    if use_events:
        complete_event_ranges(
            collector, nominal_event_requests(event_markets(plan["metadata"])), plan["metadata"]
        )
    else:
        collector.collect(plan["deferred"])


def publish(root, plan, use_events, *, reuse_pilot=True):
    state = root / "state/phase3-cities"
    historical = json.loads((state / "candle-status.json").read_bytes())
    if historical["status"] != "complete":
        raise ValueError("Historical raw acquisition must finish before final parsing and gates")
    paths = completed_paths(state / "candle-collector")
    deferred = completed_paths(
        state / ("event-pilot-collector" if reuse_pilot else "deferred-market-collector")
    )
    for index in range(0, len(deferred), 100):
        raw, _ = read_envelopes(deferred[index : index + 100], source="kalshi_candles")
        paths += [
            Path(r.locator) for r in raw if ("/events/" in r.envelope.request_url) == use_events
        ]
    report = dict(responses=0, rows=0, errors=[])
    store = Store(root / "data/kalshi_candles_cities")
    # Bounded batches keep raw response bodies out of a task-wide in-memory list.
    for index in range(0, len(paths), 100):
        parse(paths[index : index + 100], store, plan["metadata"], report=report)
        atomic_json(state / "candle-publication.json", report)
        print(index + min(100, len(paths) - index), len(paths), "raw responses parsed", flush=True)
    atomic_json(state / "candle-publication-complete.json", report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("pilot", "collect", "publish"))
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    state = args.root / "state/phase3-cities"
    marker = state / "config-commit.json"
    if not marker.exists() or not (state / "validation-sanity.json").exists():
        raise ValueError("Validation and committed city rules must precede PR 2 candles")
    if subprocess.check_output(["git", "status", "--porcelain"], text=True).strip():
        raise ValueError("Candle operations require their own clean fixed worktree")
    committed = subprocess.check_output(
        ["git", "show", json.loads(marker.read_bytes())["commit"] + ":config/cities.json"]
    )
    if committed != Path("config/cities.json").read_bytes():
        raise ValueError("City rules differ from the recorded committed configuration")
    plan = json.loads((state / "candle-request-plan.json").read_bytes())
    policy = KalshiTaskPolicy(state / "shared-requests")
    if args.stage == "pilot":
        collector = CandleCollector(
            args.root / "raw/kalshi_candles_cities_event_pilot",
            state / "event-pilot-collector",
            task_policy=policy,
        )
        pilot(args.root, plan, collector)
        return
    pilot_report = json.loads((state / "event-pilot.json").read_bytes())
    use_events = pilot_report["passed"]
    # A successful HTTP pilot remains the raw completion archive for bulk work,
    # including a parity miss. An unavailable optional endpoint has no successful
    # per-market pilot requests, so its failed archive can remain separate.
    reuse_pilot = "responses" not in pilot_report
    if args.stage == "collect":
        name = "event-pilot" if reuse_pilot else "deferred-market"
        raw_name = (
            "kalshi_candles_cities_event_pilot"
            if reuse_pilot
            else "kalshi_candles_cities_deferred_market"
        )
        collector = CandleCollector(
            args.root / "raw" / raw_name, state / (name + "-collector"), task_policy=policy
        )
        collect_deferred(args.root, plan, use_events, collector)
    else:
        publish(args.root, plan, use_events, reuse_pilot=reuse_pilot)


if __name__ == "__main__":
    main()
