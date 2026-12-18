"""Named comparison and portable provenance; prediction values are never rounded."""

import hashlib
import json

FEATURE_NAMES = (
    "ndfd",
    "txnmn",
    "txn",
    "excess",
    "txnsd",
    "txnp1",
    "txnp2",
    "txnp5",
    "txnp7",
    "txnp9",
    "xnd",
    "tmp_06",
    "tmp_09",
    "tmp_12",
    "day_sin",
    "day_cos",
    "latitude",
    "longitude",
    "rolling_error_10",
    "rolling_error_30",
)
CALENDAR = frozenset(("day_sin", "day_cos"))


def canonical_training_rows(rows):
    canonical = []
    for row in sorted(rows, key=lambda r: (r.day, r.station)):
        if len(row.values) != len(FEATURE_NAMES) or len(row.eligible) != len(FEATURE_NAMES):
            raise ValueError("Canonical training hash requires the frozen L feature set")
        canonical.append(
            dict(
                station=row.station,
                day=str(row.day),
                label=row.label,
                anchor=row.anchor,
                masks=list(row.eligible),
                features={
                    name: value
                    for name, value in zip(FEATURE_NAMES, row.values, strict=True)
                    if name not in CALENDAR
                },
            )
        )
    return canonical


def canonical_training_hash(rows):
    payload = json.dumps(
        dict(format_version=1, rows=canonical_training_rows(rows)),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def feature_differences(row, reference, *, platform, reasons=()):
    """Report all differences. Only two named calendar features permit a tolerance."""
    expected = reference["values"]
    if len(row.values) != len(FEATURE_NAMES) or len(expected) != len(FEATURE_NAMES):
        raise ValueError("Unexpected feature width")
    differences = []
    for name, actual, wanted in zip(FEATURE_NAMES, row.values, expected, strict=True):
        if actual != wanted:
            size = abs(actual - wanted)
            tolerance = 1e-15 if name in CALENDAR and platform != "darwin" else 0.0
            differences.append(
                dict(
                    station=row.station,
                    date=str(row.day),
                    feature=name,
                    actual=actual,
                    expected=wanted,
                    size=size,
                    allowed=size <= tolerance,
                )
            )
    for name, actual, wanted in (
        ("masks", list(row.eligible), reference["eligible"]),
        ("anchor", row.anchor, reference["anchor"]),
        ("reasons", list(reasons), reference["reasons"]),
    ):
        if actual != wanted:
            differences.append(
                dict(
                    station=row.station,
                    date=str(row.day),
                    feature=name,
                    actual=actual,
                    expected=wanted,
                    size=None,
                    allowed=False,
                )
            )
    return differences
