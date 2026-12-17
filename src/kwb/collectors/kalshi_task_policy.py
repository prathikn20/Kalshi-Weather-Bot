"""Explicit opt-in task policy; legacy collectors retain their strict 429 stop."""

import fcntl
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path


class KalshiTaskStopped(RuntimeError):
    pass


class KalshiTaskPolicy:
    def __init__(self, root, *, now=None, sleep=time.sleep):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.now = now or (lambda: datetime.now(UTC))
        self.sleep = sleep

    def load(self):
        path = self.root / "kalshi-policy.json"
        return (
            json.loads(path.read_text())
            if path.exists()
            else {
                "rate_seconds": 1,
                "responses_429": {},
                "pause_until": None,
                "last_request": None,
                "stopped": False,
            }
        )

    def save(self, state):
        temp = self.root / "kalshi-policy.tmp"
        temp.write_text(json.dumps(state, sort_keys=True))
        os.replace(temp, self.root / "kalshi-policy.json")

    def observe(self, identity, status, received):
        if status != 429:
            return
        with (self.root / "kalshi-policy.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.load()
            if identity not in state["responses_429"]:
                state["responses_429"][identity] = received.isoformat()
                state["rate_seconds"] = 2
                state["pause_until"] = (received + timedelta(minutes=30)).isoformat()
                state["stopped"] = len(state["responses_429"]) >= 2
                self.save(state)

    def before_request(self):
        # Holding the clock lock through waits serializes every task Kalshi client.
        with (self.root / "kalshi-policy.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.load()
            if state["stopped"]:
                raise KalshiTaskStopped("STOP PR 2: second Kalshi 429; PR 1 may continue")
            deadlines = [self.now()]
            if state["pause_until"]:
                deadlines.append(datetime.fromisoformat(state["pause_until"]))
            if state["last_request"]:
                deadlines.append(
                    datetime.fromisoformat(state["last_request"])
                    + timedelta(seconds=state["rate_seconds"])
                )
            until = max(deadlines)
            while self.now() < until:
                self.sleep(min(60, (until - self.now()).total_seconds()))
            state["last_request"] = self.now().isoformat()
            self.save(state)
