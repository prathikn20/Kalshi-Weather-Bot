"""Does the same-day forecast add information to the same-day price? One scoring, pass or fail.

The blend weight is fitted against the price on the tuning dates and judged once on the
judged dates, beside a control that blends the price with equal bracket probabilities.
`rehearsal` runs the identical path on dates that belong to neither.
"""

import argparse
import hashlib
import json
import subprocess
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import fmean

from kwb.eval.blend import SEED, blend_probabilities, holm_adjust, inference, row_scores
from kwb.eval.candle_comparison import quotes_for_event
from kwb.eval.market_comparison import ComparisonStop, quote_probabilities
from kwb.eval.sameday_selection import DELAYS, days_between, first_decision
from kwb.eval.scoring import brier_score
from kwb.forecast.baselines import NoPrediction
from kwb.forecast.sameday import (
    DECISION_HOURS,
    Parameters,
    SamedayForecaster,
    observed_floor,
    sameday_decision_time,
)
from kwb.parse.settlements import exception_events
from kwb.pricing import bracket_from_market, fair_values
from kwb.stations import configured
from kwb.store import Store, atomic_json

PRIMARY_HOUR = 12
METHODS = ("market", "model", "blend", "control", "uniform")
MINIMUM_CITIES = 3
CONTRASTS = ("blend_minus_market", "blend_minus_control")
CONFIG = Path("config/sameday1.json")


@dataclass(frozen=True)
class Window:
    """Inclusive dates that fit the weight, then inclusive dates that judge it."""

    tune_start: date
    tune_end: date
    judge_start: date
    judge_end: date

    def __post_init__(self):
        if not self.tune_start <= self.tune_end < self.judge_start <= self.judge_end:
            raise ValueError("Tuning dates must all come before the judged dates")

    def days(self) -> list[date]:
        return days_between(self.tune_start, self.judge_end + timedelta(days=1))


TEST = Window(date(2024, 10, 24), date(2025, 12, 31), date(2026, 1, 1), date(2026, 12, 24))
REHEARSAL = Window(date(2024, 8, 24), date(2024, 9, 22), date(2024, 9, 23), date(2024, 10, 23))


@dataclass(frozen=True)
class City:
    """One station's pinned inputs."""

    observations: object
    nbh: object
    labels: dict[date, int]
    settlements: dict[date, list]
    candles: object


def panel(cities, parameters, window, delay_minutes, *, fitted_for, exceptions=frozenset()):
    """Aligned model and price probabilities, plus a ledger row for everything left out.

    Rows are {hour: [...]}. A day whose climate high lies below the floor keeps its row,
    marked `below_floor`, so the report can score with and without such days. Parameters
    were fitted for predictions from the date `fitted_for` on, and refuse earlier ones.
    """
    rows, ledger = {hour: [] for hour in DECISION_HOURS}, []
    for station, city in sorted(cities.items()):
        series = configured()[station]["series"]
        model = SamedayForecaster(
            {station: city.observations},
            {station: city.nbh},
            {station: parameters[station]},
            fitted_as_of=first_decision(station, fitted_for),
            delay=timedelta(minutes=delay_minutes),
        )
        for day in window.days():
            markets = city.settlements.get(day, [])
            reason = None
            if not markets:
                reason = "no settled markets"
            elif any(
                m.label_status == "exception" or m.event_ticker in exceptions for m in markets
            ):
                reason = "excepted settlement"
            elif day not in city.labels:
                reason = "no final climate report"
            else:
                yes = [m.ticker for m in markets if m.label == "yes"]
                if len(markets) != 6 or len(yes) != 1:
                    raise ComparisonStop(f"Incomplete settlement event: {series} {day}")
                last = sameday_decision_time(station, day, DECISION_HOURS[-1])
                history = city.candles.get_event_candle_history(series, day, last)
            for hour in DECISION_HOURS:
                why = reason
                if why is None:
                    row, high, why = _row(station, day, hour, model, markets, history, yes[0])
                if why is not None:
                    ledger.append(dict(station=station, day=str(day), hour=hour, reason=why))
                    continue
                rows[hour].append(dict(row, below_floor=city.labels[day] < observed_floor(high)))
    return rows, ledger


def _row(station, day, hour, model, markets, history, settled):
    as_of = sameday_decision_time(station, day, hour)
    try:
        distribution = model.predict(station, day, as_of)
        high_so_far = model.read(station, day, as_of).high_so_far
    except NoPrediction as error:
        return None, None, str(error)
    quotes, reason, max_age = quotes_for_event(markets, history, as_of)
    if reason:
        return None, None, reason
    brackets = [bracket_from_market(m) for m in markets]
    inputs, reason = quote_probabilities(brackets, quotes, as_of=as_of, max_age=max_age)
    if reason:
        return None, None, reason
    ordered, market, _total = inputs
    return (
        dict(
            station=station,
            day=str(day),
            hour=hour,
            settled_key=settled,
            model=fair_values(distribution, ordered),
            market=market,
        ),
        high_so_far,
        None,
    )


def choose_weight(rows, window, *, uniform=False):
    """The existing blend test's grid search, over this window's tuning dates."""
    training = [
        r for r in rows if window.tune_start <= date.fromisoformat(r["day"]) <= window.tune_end
    ]
    if not training:
        raise ValueError("No aligned weight-fitting dates")
    losses = []
    for k in range(101):
        by_date = defaultdict(list)
        for row in training:
            other = {t: 1 / 6 for t in row["market"]} if uniform else row["model"]
            mixed = blend_probabilities(other, row["market"], k / 100)
            by_date[row["day"]].append(brier_score(mixed, row["settled_key"]))
        losses.append(fmean(fmean(values) for _, values in sorted(by_date.items())))
    best = min(range(101), key=lambda k: (losses[k], k))
    return dict(weight=best / 100, mean_brier=losses[best], dates=len(by_date))


def judge(rows, window, *, resamples=10000):
    """Fit both weights on the tuning dates, then compare once on the judged dates."""
    chosen, control = choose_weight(rows, window), choose_weight(rows, window, uniform=True)
    grouped = defaultdict(list)
    for row in rows:
        if window.judge_start <= date.fromisoformat(row["day"]) <= window.judge_end:
            grouped[row["day"]].append(row)
    daily, skipped = [], []
    for day in days_between(window.judge_start, window.judge_end + timedelta(days=1)):
        today = grouped.get(str(day), [])
        if len(today) < MINIMUM_CITIES:
            skipped.append(str(day))
            continue
        scores = [row_scores(r, chosen["weight"], control["weight"]) for r in today]
        daily.append(dict(day=str(day), **{k: fmean(s[k] for s in scores) for k in scores[0]}))
    if not daily:
        raise ComparisonStop("No judged date has enough cities")
    contrasts = {
        name: inference(
            [r["blend"] - r[name.rsplit("_", 1)[1]] for r in daily], seed=SEED, resamples=resamples
        )
        for name in CONTRASTS
    }
    return dict(
        weight=chosen,
        control_weight=control,
        judged_dates=len(daily),
        skipped_dates=skipped,
        mean_brier={
            k: fmean(r[k] for r in daily)
            for k in ("market", "model", "blend", "control", "uniform")
        },
        contrasts=contrasts,
        adds_information=chosen["weight"] > 0
        and all(contrasts[c]["interval_95"][1] < 0 for c in CONTRASTS),
    )


def report(panels, window, *, resamples=10000):
    """panels: delay in minutes -> (rows by hour, ledger). The verdict is fixed here."""
    if set(panels) != set(DELAYS):
        raise ValueError("Every assumed observation delay must be scored")
    results = {}
    for delay, (rows, _ledger) in sorted(panels.items()):
        results[delay] = {}
        for hour in DECISION_HOURS:
            kept = [r for r in rows[hour] if not r["below_floor"]]
            results[delay][hour] = dict(
                main=judge(kept, window, resamples=resamples),
                with_below_floor_days=judge(rows[hour], window, resamples=resamples),
                below_floor_days=len(rows[hour]) - len(kept),
            )
    secondary = [h for h in DECISION_HOURS if h != PRIMARY_HOUR]
    raw = [
        max(results[DELAYS[0]][h]["main"]["contrasts"][c]["p_negative"] for c in CONTRASTS)
        for h in secondary
    ]
    return dict(
        window={k: str(v) for k, v in asdict(window).items()},
        # Leaving out below-floor days helps the model, because they are its worst ones.
        # So the pass must also hold with them scored.
        passed=all(
            results[delay][PRIMARY_HOUR][version]["adds_information"]
            for delay in DELAYS
            for version in ("main", "with_below_floor_days")
        ),
        results=results,
        secondary_holm_p=dict(zip(secondary, holm_adjust(raw), strict=True)),
        ledger_counts={
            delay: dict(sorted(Counter(f"{r['hour']:02} {r['reason']}" for r in ledger).items()))
            for delay, (_rows, ledger) in sorted(panels.items())
        },
        ledger=panels[DELAYS[0]][1],
    )


def committed_config(commit):
    """The config must be the committed one, and the code must be exactly that commit."""
    if subprocess.check_output(["git", "status", "--porcelain"], text=True).strip():
        raise ComparisonStop("Scoring needs a clean checkout")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if commit != head:
        raise ComparisonStop("Checkout is not at the named commit")
    return json.loads(CONFIG.read_bytes()), hashlib.sha256(CONFIG.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("rehearsal", "test"))
    parser.add_argument("--commit", required=True)
    for name in ("observations", "nbh", "climate", "settlements", "candles", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    config, digest = committed_config(args.commit)
    window = TEST if args.stage == "test" else REHEARSAL
    now = datetime.now(UTC)
    args.output.mkdir(parents=True, exist_ok=True)
    started = dict(commit=args.commit, config_sha256=digest, started_at=now.isoformat())
    # Opening with "x" fails if the file exists, so the test cannot be scored twice.
    with (args.output / f"{args.stage}-started.json").open("x") as stream:
        json.dump(started, stream)
    cities = {}
    for station, row in configured().items():
        settlements = defaultdict(list)
        for market in Store(args.settlements).get_settlements(row["series"], now):
            settlements[market.target_date].append(market)
        cities[station] = City(
            observations=Store(args.observations).observation_reader(station, now),
            nbh=Store(args.nbh).nbh_reader(station, now),
            labels={
                r.target_date: r.label
                for r in Store(args.climate).get_climate_highs(station, now)
                if r.label is not None
            },
            settlements=dict(settlements),
            candles=Store(args.candles / station),
        )
    # The rehearsal dates helped fit these parameters, so its scores are not evidence.
    test = args.stage == "test"
    fitted_for = date.fromisoformat(config["test_start"]) if test else window.tune_start
    panels = {
        delay: panel(
            cities,
            {
                s: Parameters.from_dict(v)
                for s, v in config["parameters_by_delay_minutes"][str(delay)].items()
            },
            window,
            delay,
            fitted_for=fitted_for,
            exceptions=exception_events(Path("config/settlement_exceptions.csv")),
        )
        for delay in DELAYS
    }
    result = dict(stage=args.stage, **started, **report(panels, window))
    atomic_json(args.output / f"{args.stage}-report.json", result)
    print(json.dumps(dict(passed=result["passed"], ledger=result["ledger_counts"]), indent=2))


if __name__ == "__main__":
    main()
