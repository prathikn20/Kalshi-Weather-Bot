"""Immutable warning records and workflow summaries, without additional permissions."""

import hashlib
import json
import os
from pathlib import Path

_SHOWN = set()


def warning_files(warnings, root=None):
    additions = {}
    for warning in warnings:
        payload = (
            json.dumps(warning, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode()
        name = "warnings/" + hashlib.sha256(payload).hexdigest() + ".json"
        if name not in _SHOWN:
            _SHOWN.add(name)
            text = json.dumps(warning, sort_keys=True, indent=2, allow_nan=False)
            print("Live-log warning: " + text, flush=True)
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with Path(summary).open("a") as stream:
                    stream.write("\n## Live forecast warning\n\n```json\n" + text + "\n```\n")
        if root is None or not (Path(root) / name).exists():
            additions[name] = payload
    return additions
