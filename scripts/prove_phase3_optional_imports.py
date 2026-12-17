"""Prove all kwb imports work with NumPy/SciPy absent from a plain synced env."""

import argparse
import subprocess
from pathlib import Path

PROBE = """
import importlib,importlib.util,json,pkgutil,sys
assert importlib.util.find_spec("numpy") is None
assert importlib.util.find_spec("scipy") is None
import kwb
names=sorted(item.name for item in pkgutil.walk_packages(kwb.__path__,"kwb."))
for name in names:
    importlib.import_module(name)
assert "numpy" not in sys.modules and "scipy" not in sys.modules
assert importlib.util.find_spec("numpy") is None
assert importlib.util.find_spec("scipy") is None
assert {"kwb.ops.heartbeat","kwb.ops.compact","kwb.ops.sync","kwb.forecast.baseline2"} <= set(names)
print(json.dumps({"modules":names,"numpy_present":False,"scipy_present":False},indent=2))
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    source = Path("src/kwb/forecast/baseline2.py")
    original = source.read_text()

    def clear():
        for cache in Path("src/kwb").rglob("*.pyc"):
            cache.unlink()

    try:
        source.write_text(original + "\nimport numpy\n")
        clear()
        broken = subprocess.run([str(args.python), "-c", PROBE], capture_output=True, text=True)
        (args.output / "optional-imports-broken.txt").write_text(
            f"exit={broken.returncode}\n" + broken.stdout + broken.stderr
        )
        if broken.returncode == 0 or "ModuleNotFoundError" not in broken.stderr:
            raise RuntimeError("The eager NumPy import did not fail in the plain environment")
    finally:
        source.write_text(original)
        clear()
    restored = subprocess.run([str(args.python), "-c", PROBE], capture_output=True, text=True)
    (args.output / "optional-imports-restored.txt").write_text(
        f"exit={restored.returncode}\n" + restored.stdout + restored.stderr
    )
    if restored.returncode:
        raise RuntimeError(restored.stdout + restored.stderr)
    print(restored.stdout)


if __name__ == "__main__":
    main()
