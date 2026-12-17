"""Raw-first, unauthenticated candle acquisition with persistent one-second pacing.

Contracts: docs.kalshi.com/api-reference/{historical,market}/get-*-candlesticks.
The caller must complete the pilot and both agreement gates before scoring.
"""

import fcntl
import gzip
import hashlib
import json
import os
import time
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from kwb.collectors.raw import body_fields
from kwb.collectors.settlements import NoRedirect, whole_request_deadline
from kwb.ops.download_budget import TaskDiskBudget
from kwb.schemas import Envelope
from kwb.store import atomic_json, read_envelopes

BASE = "https://external-api.kalshi.com/trade-api/v2"


def request_key(url, params):
    return hashlib.sha256(json.dumps([url, params], sort_keys=True).encode()).hexdigest()


class CandleCollector:
    def __init__(
        self,
        raw_root,
        state_root,
        *,
        open_url=None,
        now=None,
        sleep=time.sleep,
        task_policy=None,
        budget=None,
        progress=None,
    ):
        self.raw_root, self.state_root = Path(raw_root), Path(state_root)
        self.open_url = open_url or build_opener(NoRedirect()).open
        self.now = now or (lambda: datetime.now(UTC))
        self.sleep = sleep
        self.progress = progress
        self.task_policy = task_policy
        self.budget = budget or TaskDiskBudget.from_environment()

    def collect(self, request_plan, *, pilot_requests=None):
        self.raw_root.mkdir(parents=True, exist_ok=True)
        self.state_root.mkdir(parents=True, exist_ok=True)
        # One raw root has one lock and one persistent pacing clock, even if a
        # caller accidentally changes the completion-ledger directory.
        with (self.raw_root / ".collection.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self._collect(request_plan, pilot_requests)

    def _collect(self, request_plan, pilot_requests):
        ledger_path = self.state_root / "completed.json"
        ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
        raw, _ = read_envelopes(sorted(self.raw_root.glob("*/*.json.gz")), source="kalshi_candles")
        recovered = {}
        for item in raw:
            env = item.envelope
            key = request_key(env.request_url, env.request_params)
            if self.task_policy:
                self.task_policy.observe(item.sha256, env.http_status, env.received_at)
                if env.http_status == 429:
                    continue
            if key in recovered:
                raise ValueError("A completed request was repeated")
            recovered[key] = {
                "path": item.locator,
                "sha256": item.sha256,
                "status": env.http_status,
            }
        if any(key not in recovered or recovered[key] != value for key, value in ledger.items()):
            raise ValueError("Completion ledger disagrees with raw archive")
        ledger = recovered
        atomic_json(ledger_path, ledger)
        if any(value["status"] != 200 for value in ledger.values()):
            raise ValueError("An archived failed request requires review; no retry")
        plan = list(request_plan)
        if pilot_requests is not None:
            plan = plan[:pilot_requests]
        if len({request_key(r["url"], r["params"]) for r in plan}) != len(plan):
            raise ValueError("Duplicate request in plan")
        paths = []
        for index, spec in enumerate(plan):
            url, params = spec["url"], spec["params"]
            if not url.startswith(BASE + "/"):
                raise ValueError("Unexpected endpoint origin")
            key = request_key(url, params)
            if key in ledger:
                paths.append(Path(ledger[key]["path"]))
                continue
            clock_path = self.raw_root / ".last_request.json"
            if self.task_policy:
                self.task_policy.before_request()
            elif clock_path.exists():
                last = datetime.fromisoformat(json.loads(clock_path.read_text())["requested_at"])
                delay = 1 - (self.now() - last).total_seconds()
                if delay > 0:
                    self.sleep(delay)
                if (self.now() - last).total_seconds() < 1:
                    raise ValueError("Persistent request pacing clock did not advance")
            requested = self.now()
            atomic_json(clock_path, {"requested_at": requested.isoformat()})
            request = Request(
                url + ("?" + urlencode(params) if params else ""),
                headers={
                    "User-Agent": "Kalshi-Weather-Bot (github.com/prathikn20/Kalshi-Weather-Bot)"
                },
            )
            try:
                with (
                    self.budget.reserve(32_000_000) if self.budget else nullcontext(),
                    whole_request_deadline(60),
                ):
                    try:
                        response = self.open_url(request, timeout=60)
                    except HTTPError as error:
                        response = error
                    with response:
                        body, status = response.read(), response.status
            except (TimeoutError, OSError):
                # No HTTP response means no fabricated raw record or completed key.
                raise
            received = self.now()
            envelope = Envelope.model_validate(
                {
                    "request_url": url,
                    "request_params": params,
                    "http_status": status,
                    "requested_at": requested,
                    "received_at": received,
                    **body_fields(body),
                }
            )
            directory = self.raw_root / received.date().isoformat()
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / (received.strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json.gz")
            payload = envelope.model_dump_json().encode()
            if self.budget:
                self.budget.check(len(payload) * 2)
            temporary = path.with_suffix(path.suffix + ".partial")
            try:
                with temporary.open("xb") as stream:
                    stream.write(gzip.compress(payload))
                    stream.flush()
                    os.fsync(stream.fileno())
                # Publish a complete archive atomically without ever replacing
                # an existing raw identity. Interrupted partials are not inputs.
                os.link(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            if status == 429 and self.task_policy:
                self.task_policy.observe(hashlib.sha256(payload).hexdigest(), status, received)
                plan.insert(index + 1, spec)
                continue
            # Recovery from a crash here discovers the raw response and never
            # issues the same completed HTTP request again.
            ledger[key] = {
                "path": str(path),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "status": status,
            }
            atomic_json(ledger_path, ledger)
            paths.append(path)
            if self.progress:
                self.progress(len(paths), len(plan))
            if status != 200:
                raise ValueError(f"{path}: HTTP {status}; stopping without retry")
        return paths


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--pilot-requests", type=int)
    parser.add_argument("--task-policy-root", type=Path)
    args = parser.parse_args()
    from kwb.collectors.kalshi_task_policy import KalshiTaskPolicy

    policy = KalshiTaskPolicy(args.task_policy_root) if args.task_policy_root else None
    for path in CandleCollector(args.raw_root, args.state_root, task_policy=policy).collect(
        json.loads(args.plan.read_text()), pilot_requests=args.pilot_requests
    ):
        print(path)


if __name__ == "__main__":
    main()
