"""Task-owned disk reservations shared by independent download processes."""

import fcntl
import json
import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path


class TaskDiskBudget:
    def __init__(self, root, *, free_bytes=None, cap=8_000_000_000, floor=12_000_000_000):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.free_bytes = free_bytes or (lambda: shutil.disk_usage(self.root).free)
        self.cap, self.floor = cap, floor

    @classmethod
    def from_environment(cls):
        root = os.environ.get("KWB_TASK_BUDGET")
        return cls(root) if root else None

    @contextmanager
    def _state(self):
        with (self.root / "disk.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.root / "disk.json"
            state = (
                json.loads(path.read_text())
                if path.exists()
                else {"initial_free": self.free_bytes(), "high_water": 0, "reservations": {}}
            )
            yield state
            temp = self.root / (uuid.uuid4().hex + ".tmp")
            temp.write_text(json.dumps(state, sort_keys=True))
            os.replace(temp, path)

    def _check(self, state, extra):
        free = self.free_bytes()
        state["high_water"] = max(state["high_water"], state["initial_free"] - free)
        reserved = sum(state["reservations"].values())
        if state["high_water"] + reserved + extra > self.cap:
            raise RuntimeError("STOP: eight GB task disk cap exceeded")
        if free - reserved - extra < self.floor:
            raise RuntimeError("STOP: less than twelve GB free after reservations")
        state["last_free"] = free

    def check(self, extra=0):
        with self._state() as state:
            self._check(state, extra)

    @contextmanager
    def reserve(self, size):
        if size < 0:
            raise ValueError("Negative disk reservation")
        identity = uuid.uuid4().hex
        with self._state() as state:
            self._check(state, size)
            state["reservations"][identity] = size
        try:
            yield
        finally:
            with self._state() as state:
                state["reservations"].pop(identity)
                state["high_water"] = max(
                    state["high_water"], state["initial_free"] - self.free_bytes()
                )
