"""The live forecast test is running, so its recipes and job must not change.

Hashes are the files at ca42ef8. Remove this file once the live comparison is scored.
"""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).parents[1]
EXPECTED = json.loads((Path(__file__).parent / "fixtures/live_frozen_sha256.json").read_text())


def test_every_file_behind_the_running_live_forecast_test_is_byte_identical_to_its_start():
    actual = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in EXPECTED}
    assert actual == EXPECTED
    assert {str(p.relative_to(ROOT)) for p in (ROOT / "src/kwb/ops").glob("live_*.py")} <= set(
        EXPECTED
    )
