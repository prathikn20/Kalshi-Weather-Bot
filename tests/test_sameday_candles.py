"""Which day-D prices are requested, and where the download is allowed to run."""

import gzip
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from kwb.collectors.kalshi_candles import BASE
from kwb.ops.sameday_candles import FIRST_DAY, LAST_DAY, archived_cutoff, build_plan
from kwb.parse.kalshi_candles import parse
from kwb.stations import climate_bounds, configured
from kwb.store import read_envelopes

NOW = datetime(2026, 12, 26, tzinfo=UTC)
CUTOFF = datetime(2026, 11, 11, tzinfo=UTC)
WORKFLOW = Path("deploy/sameday-data.yml")


def market(series, day, index, *, opened=None):
    event = f"{series}-{day:%y%b%d}".upper()
    midnight = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return SimpleNamespace(
        ticker=f"{event}-B{index}",
        event_ticker=event,
        target_date=day,
        open_time=opened or midnight - timedelta(hours=9),
        settlement_ts=midnight + timedelta(days=1, hours=15),
    )


class Source:
    """Settled markets for a few days, the same in every city."""

    def __init__(self, days, **options):
        self.days, self.options = days, options

    def get_settlements(self, series, as_of):
        assert as_of == NOW
        return [market(series, day, i, **self.options) for day in self.days for i in range(6)]


def test_no_requested_price_is_later_than_three_in_the_afternoon_standard_time():
    # Winter, both clock changes and summer.
    days = [date(2025, 1, 10), date(2026, 3, 8), date(2026, 7, 15), date(2026, 11, 1)]
    plan = build_plan(Source(days), CUTOFF, NOW)
    for station, requests in plan["requests"].items():
        assert len(requests) == 6 * len(days)
        ends = {r["params"]["end_ts"] for r in requests}
        assert ends == {
            int((climate_bounds(station, d)[0] + timedelta(hours=15)).timestamp()) for d in days
        }
        assert all(r["params"]["start_ts"] < r["params"]["end_ts"] for r in requests)


def test_each_market_is_requested_from_the_side_of_the_cutoff_that_serves_it():
    old, new = date(2026, 7, 15), date(2026, 12, 1)
    plan = build_plan(Source([old, new]), CUTOFF, NOW)
    for station, requests in plan["requests"].items():
        series = configured()[station]["series"]
        for r in requests:
            path = r["url"].removeprefix(BASE)
            if "26JUL15" in path:
                assert path.startswith("/historical/markets/" + series)
            else:
                assert path.startswith(f"/series/{series}/markets/{series}-26DEC01")
    assert {m["tier"] for m in plan["metadata"].values()} == {"historical", "live"}


def test_every_day_has_requests_or_a_ledger_row_and_nothing_outside_the_range_is_asked_for():
    outside = [FIRST_DAY - timedelta(days=1), LAST_DAY + timedelta(days=1)]
    plan = build_plan(Source([FIRST_DAY, LAST_DAY, *outside]), CUTOFF, NOW)
    total = (LAST_DAY - FIRST_DAY).days + 1
    for station in configured():
        requested = {m["target_date"] for m in plan["metadata"].values() if m["station"] == station}
        missing = {r["day"] for r in plan["ledger"] if r["station"] == station}
        assert requested == {str(FIRST_DAY), str(LAST_DAY)}
        assert len(requested | missing) == total and not requested & missing


def test_a_market_that_opened_after_the_last_decision_is_ledgered_and_not_requested():
    day = date(2026, 7, 15)
    late = datetime(2026, 7, 16, 3, tzinfo=UTC)
    plan = build_plan(Source([day], opened=late), CUTOFF, NOW)
    assert not any(plan["requests"].values())
    reasons = [r["reason"] for r in plan["ledger"] if r["day"] == str(day)]
    assert reasons == ["market opened after the last decision"] * 6 * len(configured())


def write_cutoff(root, second, value):
    received = NOW + timedelta(seconds=second)
    path = root / "2026-12-26" / (received.strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json.gz")
    path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(
        request_url=BASE + "/historical/cutoff",
        request_params={},
        http_status=200,
        requested_at=received.isoformat(),
        received_at=received.isoformat(),
        body=json.dumps({"market_settled_ts": value}),
    )
    path.write_bytes(gzip.compress(json.dumps(env).encode()))


def test_a_cutoff_that_moved_during_collection_stops_the_plan(tmp_path):
    write_cutoff(tmp_path, 0, "2026-11-11T00:00:00Z")
    write_cutoff(tmp_path, 1, "2026-11-11T00:00:00Z")
    assert archived_cutoff(tmp_path) == CUTOFF
    write_cutoff(tmp_path, 2, "2026-11-12T00:00:00Z")
    with pytest.raises(ValueError, match="one historical cutoff"):
        archived_cutoff(tmp_path)


def test_the_existing_parser_accepts_a_real_response_under_same_day_metadata():
    fixture = next(Path("tests/fixtures/kalshi_candles/historical").glob("*.json.gz"))
    envelope = read_envelopes([fixture], source="kalshi_candles")[0][0].envelope
    ticker = envelope.request_url.split("/")[-2]
    original = json.loads(Path("tests/fixtures/kalshi_candles/metadata.json").read_text())[ticker]
    day = date.fromisoformat(original["target_date"])
    decision = climate_bounds("KNYC", day)[0] + timedelta(hours=15)
    published = []
    store = SimpleNamespace(publish_market_candles=lambda rows: published.extend(rows))
    metadata = {ticker: dict(original, decision_at=decision.isoformat())}
    parse([fixture], store, metadata)
    assert published and all(r.available_at > r.end_period_at for r in published)


def test_the_download_runs_only_in_a_private_repo_with_one_job_that_can_write():
    text = WORKFLOW.read_text()
    assert not (Path(".github/workflows") / WORKFLOW.name).exists()
    plan = text.split("  plan:\n")[1]
    guard = "if: ${{ !github.event.repository.private }}"
    assert plan.index(guard) < plan.index("uses:")
    before, save = text.split("  save:\n")
    assert "contents: write" not in before and save.count("contents: write") == 1
    assert "repository: prathikn20" not in save and "uv run" not in save
    assert "secrets." not in text and "schedule:" not in text
    actions = re.findall(r"uses: (\S+)", text)
    assert actions and all(re.search(r"@[0-9a-f]{40}$", a) for a in actions)


def test_the_download_makes_one_request_at_a_time_after_a_fifty_request_pilot():
    text = WORKFLOW.read_text()
    collect = text.split("  collect:\n")[1].split("  save:\n")[0]
    assert "needs: pilot" in collect and "max-parallel: 1" in collect
    assert "fail-fast: true" in collect
    assert text.count("--pilot-requests 50") == 1
    stations = re.search(r"station: \[(.*)\]", collect)[1].split(", ")
    assert sorted(stations) == sorted(configured())
