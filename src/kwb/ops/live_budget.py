"""Conservative allocated-byte guard for task-owned files, including environments."""

import os
import subprocess
from pathlib import Path


class LiveDiskBudget:
    def __init__(self, scratch):
        roots = [Path.cwd(), Path(scratch)]
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"], text=True
        ).strip()
        main = Path(common).resolve().parent
        roots.append(main / "state/phase3-live")
        self.roots = []
        for root in sorted({p.resolve() for p in roots}, key=lambda p: len(p.parts)):
            if not any(root.is_relative_to(parent) for parent in self.roots):
                self.roots.append(root)

    def check(self, extra=0):
        used = 0
        for root in self.roots:
            if root.exists():
                result = subprocess.check_output(["du", "-sk", str(root)], text=True)
                used += int(result.split()[0]) * 1024
        if used + extra > 2_000_000_000:
            raise RuntimeError("STOP: two GB live-log disk cap exceeded")
        return used


def main():
    budget = LiveDiskBudget(os.environ.get("SCRATCH", "state/phase3-live"))
    print(budget.check())


if __name__ == "__main__":
    main()
