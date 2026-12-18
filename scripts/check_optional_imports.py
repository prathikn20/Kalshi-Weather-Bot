"""Run in a fresh base-only environment; never import optional numeric packages."""

import importlib
import importlib.util
from pathlib import Path

for name in ("torch", "scipy"):
    assert importlib.util.find_spec(name) is None, f"{name} unexpectedly installed"
for path in sorted(Path("src/kwb").rglob("*.py")):
    parts = path.with_suffix("").parts[1:]
    module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
    importlib.import_module(module)
print("Every kwb module imports without neural and ndfd; torch and scipy absent.")
