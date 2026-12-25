"""METAR availability, corrections and raw boundaries on a trimmed real response."""

import copy
import gzip
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from pydantic import ValidationError

from kwb.collectors.asos import HEADER, AsosCollector, year_ranges
from kwb.parse.asos import is_original, parse, temperature_tenths_c
from kwb.schemas import Observation
from kwb.store import Store, StoreError

FIXTURE = Path(__file__).parent / "fixtures/asos/AUS-2026-01-02.json.gz"
NOW = datetime(2026, 12, 26, tzinfo=UTC)
LATER = datetime(2027, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def observation_test_process(request, monkeypatch):
    """Keep Arrow out of the parent process, whose memory the compactor tests measure."""
    if os.environ.get("KWB_OBSERVATION_TEST_PROCESS") == "1":
        return
    result = subprocess.run(
        [sys.executable, "-m", "pytest", request.node.nodeid, "-q"],
        env={**os.environ, "KWB_OBSERVATION_TEST_PROCESS": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    monkeypatch.setattr(request.node, "obj", lambda **kwargs: None)


def envelope():
    return json.loads(gzip.decompress(FIXTURE.read_bytes()))


def save(root, env, index=0):
    env = copy.deepcopy(env)
    received = NOW + timedelta(seconds=index)
    env["received_at"] = received.isoformat()
    env["requested_at"] = (received - timedelta(seconds=1)).isoformat()
    root.mkdir(parents=True, exist_ok=True)
    path = root / (received.strftime("%Y-%m-%dT%H%M%S.%fZ") + ".json.gz")
    path.write_bytes(gzip.compress(json.dumps(env).encode()))
    return path


def loaded(tmp_path, env=None):
    store = Store(tmp_path / "store")
    report = parse([save(tmp_path / "raw", env or envelope())], store)
    return store, report


def test_a_report_becomes_visible_exactly_thirty_minutes_after_its_valid_time(tmp_path):
    store, _ = loaded(tmp_path)
    first = store.get_observations("KAUS", LATER)[0]
    visible = first.valid_at + timedelta(minutes=30)
    tick = timedelta(microseconds=1)
    reader = store.observation_reader("KAUS", LATER)
    for source in (store, reader):
        assert source.get_observations("KAUS", visible - tick) == []
        assert source.get_observations("KAUS", visible) == [first]


def test_the_pinned_reader_matches_plain_reads_at_every_report_boundary(tmp_path):
    store, _ = loaded(tmp_path)
    reader = store.observation_reader("KAUS", LATER)
    rows = store.get_observations("KAUS", LATER)
    assert len(rows) > 40
    for row in rows[::12]:
        for shift in (-1, 0, 1):
            as_of = row.available_at + timedelta(microseconds=shift)
            assert reader.get_observations("KAUS", as_of) == store.get_observations("KAUS", as_of)


def test_a_pinned_reader_refuses_reads_past_its_horizon_or_for_another_station(tmp_path):
    store, _ = loaded(tmp_path)
    reader = store.observation_reader("KAUS", NOW)
    with pytest.raises(StoreError):
        reader.get_observations("KAUS", NOW + timedelta(microseconds=1))
    with pytest.raises(StoreError):
        reader.get_observations("KNYC", NOW)


def test_corrected_reports_are_counted_but_never_returned_to_a_model(tmp_path):
    store, report = loaded(tmp_path)
    corrected = [line for line in envelope()["body"].splitlines() if " COR " in line]
    assert corrected and report["stations"]["KAUS"]["not_original"] == len(corrected)
    rows = store.get_observations("KAUS", LATER)
    assert len(rows) == report["stations"]["KAUS"]["reports"] - len(corrected)
    assert not any(" COR " in r.metar for r in rows)


def test_temperature_comes_only_from_the_tenths_group_in_the_remarks():
    real = "KAUS 021553Z COR 23007KT 10SM FEW300 23/06 A2983 RMK AO2 SLP095 T02280056"
    assert temperature_tenths_c(real) == 228
    assert temperature_tenths_c("KNYC 230451Z M01/M02 A2968 RMK AO2 T10111022 10000 $") == -11
    assert temperature_tenths_c("KNYC 151851Z AUTO 10SM CLR A2944 RMK AO2 SLPNO $") is None
    assert temperature_tenths_c("KNYC 172048Z AUTO 01/M01 A3005 RMK AO2") is None
    # The six-hour maximum group covers a window, not a moment, and is never read.
    assert temperature_tenths_c("KNYC 151751Z AUTO 31/19 A2991 RMK AO2 10350 20272") is None


def test_merged_messages_and_text_filled_in_later_are_not_original_reports():
    # Real archive rows: two transmissions in one row, and a later GHCNh backfill.
    merged = (
        "KMIA 241653Z 11013KT 10SM SCT028 BKN032 27/18 A3022 RMK AO2 SLP232 T02780194 T02670183 $"
    )
    late = "METAR LAX 010000Z AUTO 35013KT 18/00 RMK AO2 SLP130 T01780000 IEM_GHCNH"
    assert temperature_tenths_c(merged) is None and not is_original(merged)
    assert not is_original(late)
    assert is_original("KNYC 151851Z AUTO 10SM CLR A2944 RMK AO2 SLPNO T02280056 $")


def test_a_report_whose_text_disagrees_with_its_row_is_rejected(tmp_path):
    env = envelope()
    lines = env["body"].splitlines()
    lines[1] = lines[1].replace("KAUS 02", "KAUS 03", 1)
    env["body"] = "\n".join(lines)
    with pytest.raises(StoreError, match="identity disagrees"):
        loaded(tmp_path, env)


def test_overlapping_responses_that_disagree_are_rejected(tmp_path):
    store, _ = loaded(tmp_path)
    env = envelope()
    assert parse([save(tmp_path / "same", env, 1)], store)["stations"]
    before = store.get_observations("KAUS", LATER)
    env["body"] = env["body"].replace("SLP", "XLP", 1)
    with pytest.raises(StoreError, match="disagree"):
        parse([save(tmp_path / "changed", env, 2)], store)
    assert store.get_observations("KAUS", LATER) == before


def test_availability_cannot_be_stored_as_the_valid_time(tmp_path):
    store, _ = loaded(tmp_path)
    row = store.get_observations("KAUS", LATER)[0]
    with pytest.raises(ValidationError, match="30 minutes"):
        Observation.model_validate({**row.model_dump(), "available_at": row.valid_at})


class Provider:
    """Play one (status, body) per request on a simulated clock."""

    def __init__(self, *outcomes):
        self.outcomes, self.starts, self.clock = list(outcomes), [], NOW

    def now(self):
        self.clock += timedelta(milliseconds=1)
        return self.clock

    def sleep(self, seconds):
        self.clock += timedelta(seconds=seconds)

    def open_url(self, request, timeout):
        self.starts.append(self.clock)
        status, body = self.outcomes.pop(0)
        response = BytesIO(body)
        response.status = status
        return response

    def collector(self, root):
        return AsosCollector(root, open_url=self.open_url, now=self.now, sleep=self.sleep)


def test_responses_are_archived_unmodified_and_completed_requests_are_never_repeated(tmp_path):
    body = envelope()["body"].encode()
    provider = Provider((200, body))
    span = ("KAUS", date(2026, 1, 2), date(2026, 1, 4))
    paths = provider.collector(tmp_path).collect(*span)
    assert json.loads(gzip.decompress(paths[0].read_bytes()))["body"].encode() == body
    assert provider.collector(tmp_path).collect(*span) == paths
    assert len(provider.starts) == 1


def test_a_refusal_is_archived_then_retried_after_at_least_a_minute(tmp_path):
    refusal = b"Too many requests from your IP address, slow down.   "
    provider = Provider((200, refusal), (200, HEADER.encode() + b"\n"))
    provider.collector(tmp_path).collect("KAUS", date(2026, 1, 2), date(2026, 1, 4))
    assert provider.starts[1] - provider.starts[0] >= timedelta(minutes=1)
    assert len(list(tmp_path.glob("*/*.json.gz"))) == 2


def test_requests_start_at_least_six_seconds_apart(tmp_path):
    table = (200, HEADER.encode() + b"\n")
    provider = Provider(table, table, table)
    provider.collector(tmp_path).collect("KAUS", date(2024, 12, 1), date(2026, 2, 1))
    gaps = [b - a for a, b in zip(provider.starts[:-1], provider.starts[1:], strict=True)]
    assert len(gaps) == 2 and min(gaps) >= timedelta(seconds=6)


def test_yearly_requests_cover_the_range_once_without_gaps_or_overlap():
    ranges = year_ranges(date(2024, 12, 31), date(2026, 1, 1))
    assert ranges == [
        (date(2024, 12, 31), date(2025, 1, 1)),
        (date(2025, 1, 1), date(2026, 1, 1)),
    ]


def test_an_incomplete_utc_day_is_never_archived(tmp_path):
    with pytest.raises(ValueError, match="complete UTC days"):
        Provider().collector(tmp_path).collect("KAUS", NOW.date(), NOW.date() + timedelta(days=1))
