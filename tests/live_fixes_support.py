"""Simulated clocks/responses and local-only replay publication for reliability checks."""

import gzip
import io
import json
import subprocess
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from kwb.collectors import live_inputs
from kwb.collectors.climate import ClimateCollector as RealCollector
from kwb.forecast.neural.config import STATIONS
from kwb.ops import live_log as live
from kwb.schemas import LiveHistoryBatch
from kwb.store import LiveHistoryStore

FIXTURES = Path("tests/fixtures")


def response_template(station):
    folder = FIXTURES / "climate" if station == "KNYC" else FIXTURES / "cities_cli" / station
    for path in folder.glob("*.json.gz"):
        envelope = json.loads(gzip.decompress(path.read_bytes()))
        return json.loads(envelope["body"])
    raise AssertionError("Missing retained real CLI fixture")


class Response(io.BytesIO):
    status = 200


def labels_response(station, year, now, days=(), empty_all=False):
    if empty_all or year == 2027 and not days:
        path = next((FIXTURES / "live_fixes").glob("2026-*.json.gz"))
        return json.loads(json.loads(gzip.decompress(path.read_bytes()))["body"])
    response = response_template(station)
    if year == 2027:
        template = response["results"][0]
        response["results"] = []
        for day in days:
            issue = datetime.combine(day + timedelta(days=1), datetime.min.time(), UTC) + timedelta(
                hours=12
            )
            item = dict(
                template,
                valid=str(day),
                high=60,
                product=issue.strftime("%Y%m%d%H%M") + "-" + template["product"].split("-", 1)[1],
            )
            item["link"] = "/api/1/nwstext/" + item["product"]
            response["results"].append(item)
    else:
        stored = next(
            r for r in history_batch().climate if r.station == station and r.label is not None
        )
        item = dict(
            response["results"][0],
            valid=str(stored.target_date),
            product=stored.product_id,
            high=stored.high_f,
        )
        item["link"] = "/api/1/nwstext/" + stored.product_id
        response["results"] = [item]
    response["generated_at"] = now.isoformat()
    return response


def simulated_collector(now, days=(), empty_all=False):
    def factory(raw):
        def open_url(request, timeout):
            params = parse_qs(urlparse(request.full_url).query)
            payload = labels_response(
                params["station"][0], int(params["year"][0]), now, days, empty_all
            )
            return Response(json.dumps(payload).encode())

        tick = 0

        def clock():
            nonlocal tick
            tick += 1
            return now + timedelta(microseconds=tick)

        return RealCollector(raw, open_url=open_url, now=clock, sleep=lambda _: None)

    return factory


@cache
def history_batch():
    return LiveHistoryBatch.model_validate_json(
        gzip.decompress((FIXTURES / "live_fixes/history.json.gz").read_bytes())
    )


def target_batch(batch, day):
    fields = {}
    for field in ("forecasts", "nbp", "nbs"):
        selected = []
        for station in STATIONS:
            row = max(
                (r for r in getattr(batch, field) if r.station == station),
                key=lambda r: r.target_date,
            )
            shift = day - row.target_date
            data = row.model_dump()
            for name, value in tuple(data.items()):
                if isinstance(value, datetime):
                    data[name] = value + shift
            data["target_date"] = day
            if field == "forecasts":
                data["key"] = data["filename_time"].strftime(
                    "wmo/maxt/%Y/%m/%d/YGUZ98_KWBN_%Y%m%d%H%M"
                )
            else:
                data["key"] = (
                    data["cycle_at"].strftime("blend.%Y%m%d/%H/text/blend_")
                    + row.product.lower()
                    + data["cycle_at"].strftime("tx.t%Hz")
                )
            selected.append(type(row).model_validate(data))
        fields[field] = tuple(selected)
    return LiveHistoryBatch(**fields)


def replay_repo(root, batch):
    remote = root / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    log = root / "log"
    subprocess.run(["git", "clone", str(remote), str(log)], check=True, capture_output=True)
    live.write_new(log, {"history/seed.json.gz": gzip.compress(live.encoded(batch), mtime=0)})
    live.git(log, "add", "history/seed.json.gz")
    live.git(log, "commit", "-m", "Seed isolated year-boundary replay")
    live.git(log, "push", "origin", "HEAD:refs/heads/forecast-log-rehearsal")
    live.refresh_checkout(log, "forecast-log-rehearsal")
    return log


def year_boundary(root, source=None):
    from kwb.eval.live_log import prepare_scores
    from kwb.ops.live_warnings import warning_files

    root.mkdir(parents=True, exist_ok=True)
    batch = history_batch() if source is None else LiveHistoryStore(source).batches[0]
    log = replay_repo(root, batch)
    saved_factory = live_inputs.ClimateCollector
    events = []
    for now in (
        datetime(2026, 12, 31, 18, 23, tzinfo=UTC),
        datetime(2027, 1, 1, 18, 23, tzinfo=UTC),
    ):
        day = live.eligible_target(now)
        live_inputs.ClimateCollector = simulated_collector(now)
        labels, evidence = live_inputs.collect_labels(now, root / "raw-replay")
        old = LiveHistoryStore(log)
        weather = target_batch(batch, day)
        identities = {(r.station, r.target_date, r.product_id) for r in old.climate_rows}
        fresh = LiveHistoryBatch(
            **{name: getattr(weather, name) for name in ("forecasts", "nbp", "nbs")},
            climate=tuple(
                r
                for r in labels.climate
                if (r.station, r.target_date, r.product_id) not in identities
            ),
        )
        store = LiveHistoryStore(batches=(*old.batches, fresh))
        additions = live.prepare_forecast(
            store, log, day, now, "local-year-boundary-replay", replay=True
        )
        additions.update(warning_files(evidence["warnings"], log))
        additions.update(warning_files(store.warnings, log))
        additions[f"history/days/{day}.json.gz"] = gzip.compress(live.encoded(fresh), mtime=0)
        commit = live.publish(
            log,
            "forecast-log-rehearsal",
            additions,
            "Publish year-boundary replay",
            transaction=f"forecasts/{day}.json",
        )
        live.refresh_checkout(log, "forecast-log-rehearsal")
        receipt = dict(
            day=str(day), forecast_commit=commit, status="replay", pushed_at=now.isoformat()
        )
        live.publish(
            log,
            "forecast-log-rehearsal",
            {f"receipts/{day}.json": live.encoded(receipt)},
            "Record replay receipt",
        )
        live.refresh_checkout(log, "forecast-log-rehearsal")
        forecast = next(f for f in LiveHistoryStore(log).get_live_forecasts() if f.day == day)
        assert len(forecast.stations) == 7 and all(
            s.baseline2 is not None and s.neural is not None for s in forecast.stations
        )
        events.append(
            dict(
                clock=now.isoformat(),
                target=str(day),
                forecast_commit=commit,
                warnings=evidence["warnings"],
                files=list(additions),
            )
        )
    now = datetime(2027, 1, 5, 18, 23, tzinfo=UTC)
    live_inputs.ClimateCollector = simulated_collector(now, (date(2027, 1, 1), date(2027, 1, 2)))
    labels, _ = live_inputs.collect_labels(now, root / "raw-score-replay")
    old = LiveHistoryStore(log)
    current = LiveHistoryStore(batches=(*old.batches, labels))
    additions = prepare_scores(old, current, now)
    assert len([p for p in additions if p.startswith("scores/")]) == 14
    score_commit = live.publish(
        log, "forecast-log-rehearsal", additions, "Score both year-boundary replay dates"
    )
    live.refresh_checkout(log, "forecast-log-rehearsal")
    assert all(r["mode"] == "replay" for r in LiveHistoryStore(log).get_log_records("scores"))
    assert (log / "fits/2027-01-01.json").exists() and not (log / "fits/2027-01-02.json").exists()
    assert len(LiveHistoryStore(log).get_log_records("warnings")) >= 7
    live_inputs.ClimateCollector = saved_factory
    return dict(
        mode="replay",
        events=events,
        scored_station_days=14,
        score_commit=score_commit,
        fit_commit=events[0]["forecast_commit"],
        log=str(log),
    )


def hash_reliability(root, creation=False):
    from dataclasses import replace

    from kwb.forecast.neural import training
    from kwb.forecast.neural.features import FeatureRow
    from kwb.ops.live_features import canonical_training_hash

    root.mkdir(parents=True, exist_ok=True)
    day = date(2027, 1, 2)
    now = datetime(2027, 1, 1, 18, 23, tzinfo=UTC)
    source = history_batch()
    weather = target_batch(source, day)
    batch = LiveHistoryBatch(
        **{
            name: getattr(source, name) + getattr(weather, name)
            for name in ("forecasts", "nbp", "nbs")
        },
        climate=source.climate,
    )
    log = replay_repo(root, batch)

    class Features:
        ledger = []
        calls = 0
        rows = tuple(
            FeatureRow(
                station,
                date(2026, 3, 1) + timedelta(days=i),
                tuple((j + 1) / 100 for j in range(20)),
                (True,) * 20,
                60.0,
                float(60 + i % 5 - 2),
            )
            for i in range(200)
            for station in STATIONS
        )

        def row(self, station, target, *args, **kwargs):
            return FeatureRow(station, target, self.rows[0].values, self.rows[0].eligible, 60.0)

        def training_rows(self, *args, **kwargs):
            self.calls += 1
            if creation and self.calls > 1:
                return (replace(self.rows[0], label=90.0),) + self.rows[1:]
            return self.rows

    features = Features()
    saved_engine = live.feature_engine
    live.feature_engine = lambda *args: features
    store = LiveHistoryStore(log)
    if creation:
        try:
            live.prepare_forecast(store, log, day, now, "creation-replay", replay=True)
        except ValueError as error:
            assert "while weights were being created" in str(error)
            return dict(mode="replay", creation_mismatch_raised=True)
        raise AssertionError("A creation-time mismatch was accepted")
    first = live.prepare_forecast(store, log, day, now, "hash-replay", replay=True)
    fitted = {p: v for p, v in first.items() if p.startswith("fits/")}
    live.publish(log, "forecast-log-rehearsal", fitted, "Commit quarterly replay weights")
    live.refresh_checkout(log, "forecast-log-rehearsal")
    original = (log / "fits/2027-01-01.json").read_bytes()
    before = live.prepare_forecast(store, log, day, now, "hash-replay", replay=True)
    old_hash = canonical_training_hash(features.rows)
    features.rows = (replace(features.rows[0], label=90.0),) + features.rows[1:]
    new_hash = canonical_training_hash(features.rows)
    assert old_hash != new_hash

    def refuse_refit(*args, **kwargs):
        raise AssertionError("Committed weights were retrained")

    training.fit_ensemble = refuse_refit
    after = live.prepare_forecast(store, log, day, now, "hash-replay", replay=True)
    assert after[f"forecasts/{day}.json"] == before[f"forecasts/{day}.json"]
    warnings = [live.decoded(v) for p, v in after.items() if p.startswith("warnings/")]
    assert (
        len(warnings) == 1
        and warnings[0]["stored_hash"] == old_hash
        and warnings[0]["rebuilt_hash"] == new_hash
    )
    assert len(warnings[0]["rows"]) == 1
    assert warnings[0]["rows"][0]["first"]["label"] != warnings[0]["rows"][0]["rebuilt"]["label"]
    commit = live.publish(
        log,
        "forecast-log-rehearsal",
        after,
        "Publish unchanged replay forecast and mismatch warning",
    )
    live.refresh_checkout(log, "forecast-log-rehearsal")
    assert (log / "fits/2027-01-01.json").read_bytes() == original
    live.feature_engine = saved_engine
    return dict(
        mode="replay",
        forecast_unchanged=True,
        weight_bytes_unchanged=True,
        warning=warnings[0],
        commit=commit,
    )
