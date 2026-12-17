"""Build a stored-settlement plan and acquire raw candles, without parsing scores."""

import argparse
import json
import subprocess
import time
from datetime import UTC, date, datetime
from http.client import IncompleteRead
from math import floor
from pathlib import Path

from kwb.collectors.kalshi_candles import BASE, CandleCollector
from kwb.collectors.kalshi_task_policy import KalshiTaskPolicy, KalshiTaskStopped
from kwb.forecast.baselines import decision_time
from kwb.schemas import utc_timestamp
from kwb.store import Store, atomic_json, read_envelopes, strict_json

CITIES = {
    "KAUS": "KXHIGHAUS",
    "KMDW": "KXHIGHCHI",
    "KDEN": "KXHIGHDEN",
    "KLAX": "KXHIGHLAX",
    "KMIA": "KXHIGHMIA",
    "KPHL": "KXHIGHPHIL",
}


def request_windows(opened, decision):
    begin, finish = floor(opened.timestamp()), int(decision.timestamp())
    if opened > decision:
        return []
    windows = []
    while True:
        end = min(finish, begin + 4999 * 60)
        windows.append({"start_ts": begin, "end_ts": end, "period_interval": 1})
        if end == finish:
            return windows
        begin = end


def build_plan(store, cutoff, now):
    metadata, missing = {}, []
    for station, series in CITIES.items():
        for row in store.get_settlements(series, now):
            if date(2024, 10, 24) <= row.target_date <= date(2026, 12, 14):
                metadata[row.ticker] = {
                    "station": station,
                    "series_ticker": series,
                    "event_ticker": row.event_ticker,
                    "target_date": str(row.target_date),
                    "open_time": row.open_time.isoformat(),
                    "decision_at": decision_time(row.target_date).isoformat(),
                    "settlement_ts": row.settlement_ts.isoformat(),
                    "tier": "historical" if row.settlement_ts < cutoff else "live",
                    "gate_only": False,
                }
        known = {m["target_date"] for m in metadata.values() if m["series_ticker"] == series}
        for day in store.get_observed_target_dates(series, now):
            if str(day) in known:
                continue
            # Metadata access only: no candle parser, model or scoring call.
            rows = store.get_event_market_history(
                series, day, datetime(2024, 10, 1, tzinfo=UTC), now
            )
            latest = {r.ticker: r for r in rows}
            if len(latest) != 6:
                missing.append(
                    {
                        "station": station,
                        "day": str(day),
                        "reason": "gate-only metadata does not contain six markets",
                    }
                )
                continue
            for row in latest.values():
                metadata[row.ticker] = {
                    "station": station,
                    "series_ticker": series,
                    "event_ticker": row.event_ticker,
                    "target_date": str(day),
                    "open_time": row.open_time.isoformat(),
                    "decision_at": decision_time(day).isoformat(),
                    "settlement_ts": None,
                    "tier": "live",
                    "gate_only": True,
                }
    historical, deferred, ledger = [], [], missing
    for ticker, m in sorted(metadata.items(), key=lambda t: (t[1]["target_date"], t[0])):
        windows = request_windows(
            datetime.fromisoformat(m["open_time"]), datetime.fromisoformat(m["decision_at"])
        )
        if not windows:
            ledger.append(
                {
                    "station": m["station"],
                    "day": m["target_date"],
                    "ticker": ticker,
                    "reason": "market opened after decision time",
                }
            )
        for params in windows:
            spec = {
                "url": BASE
                + (
                    f"/historical/markets/{ticker}/candlesticks"
                    if m["tier"] == "historical"
                    else f"/series/{m['series_ticker']}/markets/{ticker}/candlesticks"
                ),
                "params": params,
            }
            (historical if m["tier"] == "historical" else deferred).append(spec)
    return dict(
        metadata=metadata,
        historical=historical,
        deferred=deferred,
        ledger=ledger,
        historical_cutoff=cutoff.isoformat(),
        built_at=now.isoformat(),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--stage", choices=("plan", "collect"), required=True)
    args = parser.parse_args()
    # This entrypoint is always run at a pinned clean commit, never a mutation checkout.
    if subprocess.check_output(["git", "status", "--porcelain"], text=True).strip():
        raise RuntimeError("Candle runner worktree is not clean")
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    state = args.root / "state/phase3-cities"
    state.mkdir(parents=True, exist_ok=True)
    last_log = [0.0]

    def progress(done, total, *, status="running"):
        value = dict(
            done=done,
            total=total,
            status=status,
            commit=commit,
            updated_at=datetime.now(UTC).isoformat(),
        )
        atomic_json(state / "candle-status.json", value)
        if time.monotonic() - last_log[0] >= 3600 or status != "running":
            with (state / "progress.md").open("a") as stream:
                stream.write(
                    f"\n### Raw candle worker {value['updated_at']}\n\n"
                    f"{status}: {done}/{total} historical requests; fixed commit {commit}. "
                    "Raw-only; no candles parsed or scored.\n"
                )
            last_log[0] = time.monotonic()

    policy = KalshiTaskPolicy(state / "shared-requests")
    collector = CandleCollector(
        args.root / "raw/kalshi_candles_cities",
        state / "candle-collector",
        task_policy=policy,
        progress=progress,
    )
    plan_path = state / "candle-request-plan.json"
    if args.stage == "plan":
        if plan_path.exists():
            print("Existing fixed plan retained")
            return
        paths = collector.collect([{"url": BASE + "/historical/cutoff", "params": {}}])
        raw, _ = read_envelopes(paths, source="kalshi_candles")
        cutoff = utc_timestamp(strict_json(raw[0].envelope.body)["market_settled_ts"])
        plan = build_plan(Store(args.root / "data/kalshi"), cutoff, datetime.now(UTC))
        plan["runner_commit"] = commit
        atomic_json(plan_path, plan)
        print(
            json.dumps({k: len(plan[k]) for k in ("metadata", "historical", "deferred", "ledger")})
        )
        return
    plan = json.loads(plan_path.read_text())
    if plan["runner_commit"] != commit:
        raise RuntimeError("Request plan fixed commit differs from runner")
    while True:
        try:
            collector.collect(plan["historical"])
            progress(len(plan["historical"]), len(plan["historical"]), status="complete")
            return
        except KalshiTaskStopped:
            progress(-1, len(plan["historical"]), status="STOP PR 2: second 429")
            raise
        except (TimeoutError, OSError, IncompleteRead) as error:
            progress(
                -1, len(plan["historical"]), status="transport interrupted; resuming " + str(error)
            )
            time.sleep(30)
        except Exception as error:
            progress(-1, len(plan["historical"]), status="stopped: " + str(error))
            raise


if __name__ == "__main__":
    main()
