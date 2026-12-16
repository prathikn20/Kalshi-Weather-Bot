"""Audit climate inventory and CLI/expiration agreement without model quantities."""

import argparse
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from kwb.parse.climate import coverage
from kwb.store import Store, atomic_json


def audit(climate, settlements, now):
    # An inventory audit may inspect all archived issuances; this does not feed a model.
    archived = climate.get_climate_highs("KNYC", datetime.max.replace(tzinfo=UTC))
    report = coverage(
        climate, date(2020, 4, 16), date(2026, 12, 14), datetime.max.replace(tzinfo=UTC)
    )
    assert len(archived) == 2539
    assert report["stored_days"] == 2432 and report["requested_days"] == 2434
    assert report["missing_days"] == ["2025-06-02", "2025-06-03"]
    assert not report["missing_highs"] and all(r.high_f is not None for r in archived)
    assert [r["day"] for r in report["nonfinal"]] == ["2025-06-18", "2025-11-13"]
    assert [str(r.target_date) for r in archived if not r.is_final] == [
        "2025-06-18",
        "2025-11-13",
        "2026-12-15",
    ]
    assert [r["day"] for r in report["issued_over_24h_after_day_end"]] == [
        "2021-02-07",
        "2024-09-24",
    ]
    assert [str(r.target_date) for r in archived if r.product_id.endswith("-CCA")] == [
        "2022-09-28",
        "2024-11-08",
        "2024-11-09",
        "2025-02-02",
    ]
    highs = {r.target_date: r for r in climate.get_climate_highs("KNYC", now)}
    outcomes = settlements.get_settlements("KXHIGHNY", now)
    comparison, excluded = [], []
    for r in outcomes:
        if r.label != "yes" or r.label_status != "labeled":
            continue
        high = highs.get(r.target_date)
        if high is None or high.label is None:
            excluded.append(
                {"day": str(r.target_date), "reason": "CLI label unavailable or nonfinal"}
            )
            continue
        try:
            value = Decimal(r.expiration_value)
            if not value.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            excluded.append({"day": str(r.target_date), "reason": "nonnumeric expiration value"})
            continue
        comparison.append(
            {
                "day": str(r.target_date),
                "cli": high.high_f,
                "expiration": str(value),
                "agree": value == high.high_f,
            }
        )
    return {
        "archived_rows": len(archived),
        "inventory": report,
        "run_time": now.isoformat(),
        "visible_at_run_time": coverage(climate, date(2020, 4, 16), date(2026, 12, 14), now),
        "agreement": {
            "compared": len(comparison),
            "agreed": sum(r["agree"] for r in comparison),
            "days": comparison,
            "excluded": excluded,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--climate", type=Path, required=True)
    parser.add_argument("--settlements", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = audit(Store(args.climate), Store(args.settlements), datetime.now(UTC))
    atomic_json(args.report, report)
    print(
        {
            "archived_rows": report["archived_rows"],
            "inventory": report["inventory"],
            "agreement": {k: v for k, v in report["agreement"].items() if k != "days"},
        }
    )


if __name__ == "__main__":
    main()
