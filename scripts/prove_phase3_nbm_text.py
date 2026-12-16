"""Temporarily violate production safeguards; retain failing/restored transcripts."""

import argparse
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    parser_file = Path("src/kwb/parse/nbm_text.py")
    collector = Path("src/kwb/collectors/nbm_text.py")
    store = Path("src/kwb/store.py")
    ops = Path("src/kwb/ops/nbm_text_backfill.py")
    mutants = [
        ("availability", store, "available_at<=?", "available_at<?", "become_visible"),
        (
            "high-time",
            parser_file,
            "high_time = midnight + timedelta(days=1)",
            "high_time = midnight + timedelta(hours=12)",
            "maximum_columns",
        ),
        ("missing-code", parser_file, "if number in {-99, 999}:", "if False:", "fixed_width"),
        ("station", parser_file, 'h[1] == b"KNYC"', 'h[1] == b"KXXX"', "maximum_columns"),
        ("header-time", parser_file, "cycle != raw.object.cycle_at", "False", "key_mismatched"),
        (
            "byte-offset",
            parser_file,
            "raw.range_start + start",
            "raw.range_start + start + 1",
            "range_extraction",
        ),
        (
            "visibility",
            ops,
            "obj.last_modified + timedelta(minutes=5) > cutoff",
            "obj.cycle_at + timedelta(minutes=5) > cutoff",
            "every_product",
        ),
        (
            "union-stop",
            ops,
            'summary["missing_union"] >= 42',
            'summary["missing_union"] >= 43',
            "every_product",
        ),
        ("resume", collector, "if complete.exists():", "if False:", "rerunning"),
        (
            "if-match",
            collector,
            'headers["If-Match"] = etag',
            'headers["If-Match"] = "wrong"',
            "use_if_match",
        ),
        (
            "budget",
            collector,
            "if used + limit + 1 > self.byte_cap:",
            "if False:",
            "budget_overruns",
        ),
        (
            "backoff",
            collector,
            (
                "if status == 503:\n"
                "                    self.sleep(min(2**retry, 30) + random.random())"
            ),
            "if status == 503:\n                    pass",
            "slow_down",
        ),
    ]
    mutants.extend(
        [
            (
                "versionless-parser",
                parser_file,
                "if token is not None and re.fullmatch",
                "if token is None or re.fullmatch",
                "real_versionless",
            ),
            (
                "versionless-fhr",
                parser_file,
                'cell(rows["UTC"], pos) != valid.hour',
                "False",
                "versionless_cards_with_wrong",
            ),
            (
                "versionless-search",
                collector,
                "isolate_card(body, at_object_end=end + 1 == obj.object_size)",
                (
                    'isolate_card(body.replace(b"NBM  ", b"BAD  "), '
                    "at_object_end=end + 1 == obj.object_size)"
                ),
                "search_finds_a_versionless",
            ),
            (
                "search-cap",
                collector,
                "if searched + end - start + 1 > SEARCH_CAP:",
                "if False:",
                "reaching_the_search_cap",
            ),
        ]
    )
    mutants.extend(
        [
            (
                "fixed-position",
                parser_file,
                "times[valid] = pos",
                'times[valid] = 11 if product == "NBP" else pos',
                "seven_utc",
            ),
            (
                "availability-clock",
                parser_file,
                "raw.object.last_modified + timedelta(minutes=5)",
                "raw.object.cycle_at + timedelta(minutes=5)",
                "become_visible",
            ),
        ]
    )
    for name, path, before, after, test in mutants:
        original = path.read_text()
        if original.count(before) != 1:
            raise ValueError(f"Mutation {name} needs a unique production target")
        command = [
            "uv",
            "run",
            "--locked",
            "--group",
            "ndfd",
            "pytest",
            "tests/test_nbm_text.py",
            "-q",
            "-k",
            test,
        ]
        try:
            path.write_text(original.replace(before, after))
            for cache in Path("src/kwb").rglob("*.pyc"):
                cache.unlink()
            failed = subprocess.run(command, capture_output=True, text=True)
            (args.output / (name + "-broken.txt")).write_text(
                f"exit={failed.returncode}\n" + failed.stdout + failed.stderr
            )
            if failed.returncode != 1 or "FAILED" not in failed.stdout:
                raise RuntimeError(f"Mutation {name} did not produce an assertion failure")
        finally:
            path.write_text(original)
        for cache in Path("src/kwb").rglob("*.pyc"):
            cache.unlink()
        passed = subprocess.run(command, capture_output=True, text=True)
        (args.output / (name + "-restored.txt")).write_text(
            f"exit={passed.returncode}\n" + passed.stdout + passed.stderr
        )
        if passed.returncode:
            raise RuntimeError(f"Restoration {name} failed")
        print(name, "failed 1, restored 0", flush=True)


if __name__ == "__main__":
    main()
