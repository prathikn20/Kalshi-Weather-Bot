"""Choose one same-day candidate on dates before 2024-10-24 and write its config.

No price is read here. The config must be committed before any price is.
"""

import argparse
import json
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import fmean

import numpy as np

from kwb.forecast.baselines import NoPrediction
from kwb.forecast.sameday import (
    CANDIDATES,
    DECISION_HOURS,
    Parameters,
    features,
    fit,
    integer_crps,
    observed_floor,
    sameday_decision_time,
)
from kwb.stations import configured
from kwb.store import Store, atomic_json

FIT_START = date(2020, 9, 30)
SELECTION_START = date(2023, 10, 24)
TEST_START = date(2024, 10, 24)
DELAYS = (30, 60, 90)  # Minutes. 30 is the main result; the others must agree with it.


def days_between(start: date, stop: date) -> list[date]:
    """Dates from start up to, not including, stop."""
    return [start + timedelta(days=i) for i in range((stop - start).days)]


def first_decision(station: str, day: date) -> datetime:
    return sameday_decision_time(station, day, DECISION_HOURS[0])


def cases(observations, nbh, climate, station, days, *, label_as_of, delay, ledger):
    """(features, label) for every usable decision. Every other decision goes in the ledger."""
    labels = {
        r.target_date: r.label
        for r in climate.get_climate_highs(station, label_as_of)
        if r.label is not None
    }
    result = []
    for day in days:
        for hour in DECISION_HOURS:
            reason = None
            if day not in labels:
                reason = "final climate report not visible"
            else:
                try:
                    as_of = sameday_decision_time(station, day, hour)
                    row = features(observations, nbh, station, day, as_of, delay=delay)
                except NoPrediction as error:
                    reason = str(error)
                else:
                    if labels[day] < observed_floor(row.high_so_far):
                        reason = "climate high below the observed floor"
            if reason:
                ledger.append(dict(station=station, day=str(day), hour=hour, reason=reason))
            else:
                result.append((row, labels[day]))
    return result


def training_cases(observations, nbh, climate, station, before, *, delay, ledger):
    """Cases a fit may use for predictions from `before` on: earlier days, visible labels."""
    return cases(
        observations,
        nbh,
        climate,
        station,
        days_between(FIT_START, before),
        label_as_of=first_decision(station, before),
        delay=delay,
        ledger=ledger,
    )


def score(parameters: Parameters, rows) -> np.ndarray:
    dists = [parameters.distribution(row) for row, _ in rows]
    return integer_crps(
        np.array([d.reached for d in dists]),
        np.array([d.center for d in dists]),
        np.array([d.scale for d in dists]),
        np.array([label for _, label in rows]),
    )


def select(readers, now):
    """readers: station -> (observation, NBH and climate readers)."""
    delay = timedelta(minutes=DELAYS[0])
    ledger, by_station = [], {}
    for station, sources in sorted(readers.items()):
        training = training_cases(*sources, station, SELECTION_START, delay=delay, ledger=ledger)
        judged = cases(
            *sources,
            station,
            days_between(SELECTION_START, TEST_START),
            label_as_of=now,
            delay=delay,
            ledger=ledger,
        )
        by_station[station] = training, judged
    results = {}
    for candidate in CANDIDATES:
        scores = []
        for station, (training, judged) in by_station.items():
            values = score(fit(candidate, training), judged)
            scores += [
                dict(station=station, hour=row.hour, crps=float(v))
                for (row, _), v in zip(judged, values, strict=True)
            ]
        results[candidate] = dict(
            mean_crps=fmean(s["crps"] for s in scores),
            by_hour={
                str(h): fmean(s["crps"] for s in scores if s["hour"] == h) for h in DECISION_HOURS
            },
            by_station={
                station: fmean(s["crps"] for s in scores if s["station"] == station)
                for station in by_station
            },
            decisions=len(scores),
        )
    winner = min(CANDIDATES, key=lambda c: results[c]["mean_crps"])
    return winner, results, ledger


def refit(readers, candidate):
    """Fit the winner on everything before the test, separately for each assumed delay."""
    fitted, ledger = {}, []
    for minutes in DELAYS:
        fitted[str(minutes)] = {
            station: fit(
                candidate,
                training_cases(
                    *sources,
                    station,
                    TEST_START,
                    delay=timedelta(minutes=minutes),
                    ledger=ledger,
                ),
            ).to_dict()
            for station, sources in sorted(readers.items())
        }
    return fitted, ledger


def counts(ledger):
    tally = Counter(f"{r['station']} {r['reason']}" for r in ledger)
    return dict(sorted(tally.items()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("observations", "nbh", "climate", "config", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    now = datetime.now(UTC)
    horizon = max(first_decision(s, TEST_START) for s in configured())
    readers = {
        station: (
            Store(args.observations).observation_reader(station, horizon),
            Store(args.nbh).nbh_reader(station, horizon),
            Store(args.climate).climate_reader(station, now),
        )
        for station in configured()
    }
    winner, results, ledger = select(readers, now)
    parameters, refit_ledger = refit(readers, winner)
    atomic_json(
        args.report,
        dict(
            selected=winner,
            candidates=results,
            ledger=ledger,
            ledger_counts=counts(ledger),
            refit_ledger_counts=counts(refit_ledger),
            run_at=now.isoformat(),
        ),
    )
    atomic_json(
        args.config,
        dict(
            candidate=winner,
            decision_hours_local_standard=list(DECISION_HOURS),
            fit_start=str(FIT_START),
            selection_start=str(SELECTION_START),
            test_start=str(TEST_START),
            labels="final climate reports visible at 09:00 standard time on test_start",
            parameters_by_delay_minutes=parameters,
        ),
    )
    print(json.dumps({c: r["mean_crps"] for c, r in results.items()}, indent=2), winner)


if __name__ == "__main__":
    main()
