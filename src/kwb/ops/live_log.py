"""Immutable forecast publication. The only live authority is GitHub push activity."""

import argparse
import gzip
import hashlib
import json
import os
import subprocess
import time
import uuid
from collections import defaultdict
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from pathlib import Path

from kwb.forecast.baseline2 import Baseline2, Baseline2Config, nbm_row
from kwb.forecast.baselines import NoPrediction, decision_time, latest_forecast
from kwb.forecast.neural.config import STATIONS, NeuralConfig
from kwb.forecast.neural.features import NeuralFeatures
from kwb.forecast.neural.model import NeuralForecaster, quarter_start
from kwb.schemas import LiveForecast, LiveHistoryBatch, LivePublication, LiveStationForecast
from kwb.store import LiveHistoryStore, Store, aware_utc, strict_json

BOT = {
    "GIT_AUTHOR_NAME": "github-actions[bot]",
    "GIT_COMMITTER_NAME": "github-actions[bot]",
    "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
}


def decoded(payload):
    # Reuse strict duplicate/nonfinite validation, then deserialize weather numerics
    # as Python floats, matching the frozen model artifact loaders.
    strict_json(payload)
    return json.loads(payload)


def encoded(value):
    if hasattr(value, "model_dump_json"):
        return (value.model_dump_json() + "\n").encode()
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


def git(root, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(root), *map(str, args)],
        check=check,
        capture_output=True,
        text=True,
        env={**os.environ, **BOT},
    )


def eligible_target(now):
    now = aware_utc(now)
    if now.time() < day_time(4, 30):
        return now.date()
    if now.time() >= day_time(18):
        return now.date() + timedelta(days=1)
    return None


def deadline(day):
    return datetime.combine(day, day_time(4, 30), UTC)


def check_branch(mode, branch):
    expected = "forecast-log" if mode == "live" else "forecast-log-rehearsal"
    if mode not in {"live", "dry-run", "replay"} or branch != expected:
        raise ValueError("Mode refuses output branch: " + branch)


def workflow_mode(event, ref, dry_run):
    if event == "push":
        if ref != "refs/heads/phase3-live-log":
            raise ValueError("Push rehearsal requires implementation branch")
        return "dry-run"
    if event not in {"workflow_dispatch", "schedule"}:
        raise ValueError("Unsupported workflow event")
    if not dry_run and ref != "refs/heads/main":
        raise ValueError("Live workflow requires main")
    return "dry-run" if dry_run else "live"


def recipes():
    config = decoded(Path("config/live1.json").read_bytes())
    for name, expected in config["recipe_hashes"].items():
        if sha(Path(name).read_bytes()) != expected:
            raise ValueError("Frozen recipe changed: " + name)
    return config


def select_batch(store, days, horizon):
    """Select at each historical cutoff, before compacting; retain label revisions."""
    result = dict(forecasts=[], nbp=[], nbs=[], climate=[])
    for station in STATIONS:
        grouped = []
        for accessor in (store.get_forecasts, store.get_nbp_forecasts, store.get_nbs_forecasts):
            group = defaultdict(list)
            for row in accessor(station, horizon):
                group[row.target_date].append(row)
            grouped.append(group)
        for day in days:
            cutoff = decision_time(day)
            for field, group, choose in (
                ("forecasts", grouped[0], lambda rs, cutoff=cutoff: latest_forecast(rs, cutoff)),
                (
                    "nbp",
                    grouped[1],
                    lambda rs, day=day, cutoff=cutoff, station=station: nbm_row(
                        rs, day, cutoff, "NBP", station=station
                    ),
                ),
                (
                    "nbs",
                    grouped[2],
                    lambda rs, day=day, cutoff=cutoff, station=station: nbm_row(
                        rs, day, cutoff, "NBS", station=station
                    ),
                ),
            ):
                with suppress(NoPrediction):
                    result[field].append(choose(group.get(day, ())))
        result["climate"].extend(store.get_climate_issuances(station, horizon))
    return LiveHistoryBatch(**{k: tuple(v) for k, v in result.items()})


def feature_engine(store, horizon):
    readers = dict.fromkeys(STATIONS, store)
    return NeuralFeatures(readers, readers, readers, horizon)


def fit_hash(features, quarter, config):
    from kwb.ops.live_features import canonical_training_hash

    rows = features.training_rows(
        quarter,
        decision_time(quarter),
        feature_set=config.feature_set,
        rolling_errors=config.rolling_errors,
    )
    return canonical_training_hash(rows)


def models(store, log_root, day, additions):
    from kwb.forecast.neural.training import load_network

    bconfig = Baseline2Config.from_dict(
        decoded(Path("config/baseline2.json").read_bytes())["selected"]
    )
    nconfig = NeuralConfig.from_dict(decoded(Path("config/neural1.json").read_bytes())["selected"])
    features = feature_engine(store, decision_time(day))
    quarter = quarter_start(day)

    from kwb.ops.live_training import AuditedFeatures, committed_fit_warning
    from kwb.ops.live_warnings import warning_files

    path = log_root / "fits" / f"{quarter}.json"
    if not path.exists():
        features = AuditedFeatures(features)

    def fitted(q, fits, ledger):
        digest = fit_hash(features, q, nconfig)
        if digest != features.hashes[q]:
            raise ValueError("Training hash changed while weights were being created")
        additions[f"fits/{q}.json"] = encoded(
            dict(
                fits=fits,
                training_ledger=ledger,
                training_rows_sha256=digest,
            )
        )
        additions[f"fits/{q}-rows.json.gz"] = gzip.compress(
            encoded(features.documents[q]),
            mtime=0,
        )

    neural = NeuralForecaster(features, nconfig, on_fit=fitted)
    if path.exists():
        artifact = decoded(path.read_bytes())
        digest = fit_hash(features, quarter, nconfig)
        if artifact["training_rows_sha256"] != digest:
            warning = committed_fit_warning(
                LiveHistoryStore(log_root),
                quarter,
                nconfig,
                features,
                artifact["training_rows_sha256"],
                digest,
                day,
            )
            additions.update(warning_files([warning], log_root))
        neural.fits[quarter] = [(fit, load_network(fit, nconfig)) for fit in artifact["fits"]]
    return Baseline2(store, store, store, bconfig), neural, features


def prepare_forecast(store, log_root, day, now, code_commit, *, replay=False):
    cfg = recipes()
    additions = {}
    baseline, neural, features = models(store, log_root, day, additions)
    rows = []
    cutoff = decision_time(day)
    for station in STATIONS:
        bdist = ndist = vector = mask = None
        reasons, inputs = [], {}
        for name, accessor, choose in (
            ("ndfd", store.get_forecasts, lambda rs, cutoff=cutoff: latest_forecast(rs, cutoff)),
            (
                "nbp",
                store.get_nbp_forecasts,
                lambda rs, day=day, cutoff=cutoff, station=station: nbm_row(
                    rs, day, cutoff, "NBP", station=station
                ),
            ),
            (
                "nbs",
                store.get_nbs_forecasts,
                lambda rs, day=day, cutoff=cutoff, station=station: nbm_row(
                    rs, day, cutoff, "NBS", station=station
                ),
            ),
        ):
            try:
                selected = choose([r for r in accessor(station, cutoff) if r.target_date == day])
                inputs[name] = selected.model_dump(mode="json")
            except NoPrediction as error:
                reasons.append(name + ": " + str(error))
        try:
            bdist = baseline.predict(station, day, cutoff).to_dict()
        except NoPrediction as error:
            reasons.append("baseline2: " + str(error))
        try:
            row = features.row(station, day, cutoff, feature_set="L")
            vector, mask = row.values, row.eligible
            ndist = neural.predict(station, day, cutoff).to_dict()
        except NoPrediction as error:
            reasons.append("neural: " + str(error))
        rows.append(
            LiveStationForecast(
                station=station,
                baseline2=bdist,
                neural=ndist,
                features=vector,
                eligible=mask,
                reasons=tuple(reasons),
                inputs=inputs,
            )
        )
    result = LiveForecast(
        day=day,
        as_of=cutoff,
        run_at=now,
        code_commit=code_commit,
        mode="replay" if replay else "candidate",
        recipe_hashes=cfg["recipe_hashes"],
        stations=tuple(rows),
    )
    additions[f"forecasts/{day}.json"] = encoded(result)
    return additions


def write_new(root, additions):
    for relative, payload in additions.items():
        path = root / relative
        if Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise ValueError("Unsafe log path")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(payload)


def publish(root, branch, additions, message, *, transaction=None, before_push=None):
    """Fast-forward only. On a race, rebuild additive changes against the winning tip."""
    for _ in range(4):
        git(root, "fetch", "origin", branch)
        tip = git(root, "rev-parse", "FETCH_HEAD").stdout.strip()
        if (
            transaction
            and git(root, "cat-file", "-e", f"{tip}:{transaction}", check=False).returncode == 0
        ):
            return tip
        # A private index avoids modifying a checkout or exposing partly built state.
        index = root / (".live-index-" + uuid.uuid4().hex)
        env = {**os.environ, **BOT, "GIT_INDEX_FILE": str(index.resolve())}

        def indexed(*args, env=env):
            return subprocess.check_output(["git", "-C", str(root), *args], env=env)

        try:
            indexed("read-tree", tip)
            changed = False
            for name, payload in additions.items():
                if Path(name).is_absolute() or ".." in Path(name).parts:
                    raise ValueError("Unsafe publication path")
                old = subprocess.run(
                    ["git", "-C", str(root), "show", f"{tip}:{name}"], capture_output=True
                )
                if old.returncode == 0:
                    if old.stdout != payload:
                        raise ValueError("Immutable log file already exists: " + name)
                    continue
                obj = (
                    subprocess.check_output(
                        ["git", "-C", str(root), "hash-object", "-w", "--stdin"], input=payload
                    )
                    .decode()
                    .strip()
                )
                indexed("update-index", "--add", "--cacheinfo", "100644", obj, name)
                changed = True
            if not changed:
                return tip
            tree = indexed("write-tree").decode().strip()
            commit = indexed("commit-tree", tree, "-p", tip, "-m", message).decode().strip()
            if before_push:
                before_push()
            pushed = git(root, "push", "origin", f"{commit}:refs/heads/{branch}", check=False)
            if pushed.returncode == 0:
                return commit
        finally:
            index.unlink(missing_ok=True)
    raise RuntimeError("Concurrent publication did not converge")


def activities(repo, branch):
    # Cursor pagination is handled by gh through the endpoint's Link headers.
    pages = subprocess.check_output(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/activity?ref=refs%2Fheads%2F{branch}&per_page=100",
        ],
        text=True,
    )
    return [row for page in decoded(pages) for row in page]


def publication(day, commit, branch, events, *, replay=False):
    matches = [
        r
        for r in events
        if r["ref"] == "refs/heads/" + branch
        and r["after"] == commit
        and r["activity_type"] == "push"
    ]
    if not matches:
        raise RuntimeError("GitHub push activity not visible yet; confirmation remains pending")
    first = min(matches, key=lambda r: r["timestamp"])
    pushed = aware_utc(datetime.fromisoformat(first["timestamp"]))
    status = "replay" if replay else "live" if pushed < deadline(day) else "missed"
    if not replay and pushed < decision_time(day):
        raise ValueError("Forecast was published before its permitted cutoff")
    return LivePublication(
        day=day,
        forecast_commit=commit,
        activity_id=first["id"],
        pushed_at=pushed,
        ref="refs/heads/" + branch,
        status=status,
    )


def refresh_checkout(root, branch):
    git(root, "fetch", "origin", branch)
    git(root, "reset", "--hard", "FETCH_HEAD")


def confirm_pending(root, branch, repo, *, replay=False):
    store = LiveHistoryStore(root)
    receipts = {r["day"]: r for r in store.get_log_records("receipts")}
    events = None
    additions = {}
    for forecast in store.get_live_forecasts():
        if str(forecast.day) in receipts:
            continue
        if events is None:
            events = activities(repo, branch)
        commit = git(
            root, "log", "--diff-filter=A", "--format=%H", "--", f"forecasts/{forecast.day}.json"
        ).stdout.splitlines()[-1]
        receipt = publication(
            forecast.day, commit, branch, events, replay=replay or forecast.mode == "replay"
        )
        additions[f"receipts/{forecast.day}.json"] = encoded(receipt)
        receipts[str(forecast.day)] = receipt.model_dump(mode="json")
    live = sorted(r["day"] for r in receipts.values() if r["status"] == "live")
    if live and not (root / "start/live.json").exists():
        additions["start/live.json"] = encoded(dict(day=live[0]))
    if additions:
        publish(root, branch, additions, "Record GitHub publication evidence")
        refresh_checkout(root, branch)


def prepare_missed(store, target):
    starts = store.get_log_records("start")
    if not starts:
        return {}
    first = date.fromisoformat(starts[0]["day"])
    forecasts = {f.day for f in store.get_live_forecasts()}
    missed = {date.fromisoformat(r["day"]) for r in store.get_log_records("missed")}
    additions = {}
    day = first + timedelta(days=1)
    while day < target:
        if day not in forecasts and day not in missed:
            additions[f"missed/{day}.json"] = encoded(
                dict(day=str(day), reason="publication deadline passed without a forecast")
            )
        day += timedelta(days=1)
    return additions


def seed(root, output):
    from kwb.eval.baseline1 import dates

    horizon = datetime.now(UTC)

    class Historical:
        def get_forecasts(self, station, as_of):
            return Store(root / "data/nws_forecasts").get_forecasts(station, as_of)

        def get_nbp_forecasts(self, station, as_of):
            return Store(root / "data/nbm_text").get_nbp_forecasts(station, as_of)

        def get_nbs_forecasts(self, station, as_of):
            return Store(root / "data/nbm_text").get_nbs_forecasts(station, as_of)

        def get_climate_issuances(self, station, as_of):
            return Store(root / "data/climate").get_climate_issuances(station, as_of)

    batch = select_batch(Historical(), dates(date(2020, 9, 30), date(2026, 12, 14)), horizon)
    additions = {"history/seed.json.gz": gzip.compress(encoded(batch), mtime=0)}
    store = LiveHistoryStore(batches=(batch,))
    config = NeuralConfig.from_dict(decoded(Path("config/neural1.json").read_bytes())["selected"])
    artifact = decoded((root / "state/phase3-neural/test/fits/2026-10-01.json").read_bytes())
    artifact["training_rows_sha256"] = fit_hash(
        feature_engine(store, horizon), date(2026, 10, 1), config
    )
    additions["fits/2026-10-01.json"] = encoded(artifact)
    additions["config/live1.json"] = Path("config/live1.json").read_bytes()
    additions["README.md"] = (
        b"# Daily forecast log\n\nCode and instructions are on the main branch: docs/live-log.md.\n"
    )
    write_new(output, additions)
    print(json.dumps(dict(seed_bytes=sum(map(len, additions.values())), files=list(additions))))


def run(root, branch, repo, mode, *, now=None, replay_day=None, scratch=None):
    check_branch(mode, branch)
    now = aware_utc(now or datetime.now(UTC))
    day = eligible_target(now) if mode == "live" else replay_day
    if day is None:
        print("no eligible target date")
        return
    if mode == "live" and os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("Live command requires main workflow context")
    refresh_checkout(root, branch)
    if not (root / f"forecasts/{day}.json").exists() and not (root / f"missed/{day}.json").exists():
        from kwb.collectors.live_inputs import collect

        old = LiveHistoryStore(root)
        if mode == "live":
            batch, evidence, raw_files = collect(day, now, old, scratch)
        else:
            batch, evidence, raw_files = (
                LiveHistoryBatch(),
                {"mode": "replay", "inputs": "immutable seed"},
                0,
            )
        store = LiveHistoryStore(batches=(*old.batches, batch))
        additions = prepare_forecast(
            store,
            root,
            day,
            now,
            git(Path.cwd(), "rev-parse", "HEAD").stdout.strip(),
            replay=mode != "live",
        )
        from kwb.ops.live_warnings import warning_files

        additions.update(warning_files(store.warnings, root))
        additions.update(warning_files(evidence.get("cli", {}).get("warnings", []), root))
        additions[f"history/days/{day}.json.gz"] = gzip.compress(encoded(batch), mtime=0)
        additions[f"inputs/{day}.json.gz"] = gzip.compress(encoded(evidence), mtime=0)

        def before_push():
            if mode == "live" and datetime.now(UTC) >= deadline(day):
                raise RuntimeError("Publication deadline passed; no forecast pushed")

        print(
            json.dumps(
                dict(day=str(day), new_bytes=sum(map(len, additions.values())), raw_files=raw_files)
            )
        )
        publish(
            root,
            branch,
            additions,
            f"Publish {'replay' if mode != 'live' else 'forecast'} for {day}",
            transaction=f"forecasts/{day}.json",
            before_push=before_push,
        )
        refresh_checkout(root, branch)
        for attempt in range(6):
            try:
                confirm_pending(root, branch, repo, replay=mode != "live")
                break
            except RuntimeError:
                if attempt == 5:
                    raise
                time.sleep(5)
    confirm_pending(root, branch, repo, replay=mode != "live")
    # Even duplicate attempts can score new final labels and recover publication evidence.
    from kwb.collectors.live_inputs import collect_labels
    from kwb.eval.live_log import prepare_scores

    old = LiveHistoryStore(root)
    if mode == "live":
        labels, provenance = collect_labels(now, scratch)
    else:
        labels, provenance = LiveHistoryBatch(), {"mode": "replay", "labels": "immutable seed"}
    current = LiveHistoryStore(batches=(*old.batches, labels))
    additions = prepare_scores(old, current, now)
    from kwb.ops.live_warnings import warning_files

    additions.update(warning_files(current.warnings, root))
    additions.update(warning_files(provenance.get("warnings", []), root))
    identities = {(r.station, r.target_date, r.product_id) for r in old.climate_rows}
    new_labels = tuple(
        r for r in labels.climate if (r.station, r.target_date, r.product_id) not in identities
    )
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    if new_labels:
        additions[f"history/days/labels-{stamp}.json.gz"] = gzip.compress(
            encoded(LiveHistoryBatch(climate=new_labels)), mtime=0
        )
    if mode == "live":
        additions.update(prepare_missed(old, day))
    if additions:
        additions[f"labels/{now.strftime('%Y%m%dT%H%M%S%fZ')}.json"] = encoded(provenance)
        publish(root, branch, additions, "Score visible final CLI labels")
        refresh_checkout(root, branch)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("seed", "live", "dry-run", "replay"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--branch")
    parser.add_argument("--repo", default="prathikn20/Kalshi-Weather-Bot")
    parser.add_argument("--day", type=date.fromisoformat)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    if args.command == "seed":
        seed(args.root, args.scratch)
    else:
        run(
            args.root,
            args.branch,
            args.repo,
            args.command,
            replay_day=args.day,
            scratch=args.scratch,
        )


if __name__ == "__main__":
    main()
