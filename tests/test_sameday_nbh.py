"""Hourly NBM cards: byte-range capture, availability and layout on real responses."""

import base64
import copy
import gzip
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest
from pydantic import ValidationError

from kwb.collectors.nbh_text import NBHCollector
from kwb.parse.nbh_text import parse, parse_card
from kwb.schemas import NBHForecast, nbh_key
from kwb.stations import climate_bounds, configured
from kwb.store import Store, StoreError

FIXTURES = Path(__file__).parent / "fixtures/nbh"
LATER = datetime(2027, 1, 1, tzinfo=UTC)
TICK = timedelta(microseconds=1)


@pytest.fixture(autouse=True)
def nbh_test_process(request, monkeypatch):
    """Keep Arrow out of the parent process, whose memory the compactor tests measure."""
    if os.environ.get("KWB_NBH_TEST_PROCESS") == "1":
        return
    result = subprocess.run(
        [sys.executable, "-m", "pytest", request.node.nodeid, "-q"],
        env={**os.environ, "KWB_NBH_TEST_PROCESS": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    monkeypatch.setattr(request.node, "obj", lambda **kwargs: None)


def records(day="2026-12-24"):
    lines = gzip.decompress((FIXTURES / f"{day}.jsonl.gz").read_bytes()).splitlines()
    return [json.loads(line) for line in lines]


def response(day="2026-12-24", station="KNYC"):
    return next(r["response"] for r in records(day) if r["station"] == station and "response" in r)


def edited(source, change):
    """Apply an edit of equal length to the card bytes."""
    result = copy.deepcopy(source)
    body = base64.b64decode(source["body_base64"])
    changed = change(body)
    assert changed != body and len(changed) == len(body)
    result["body_base64"] = base64.b64encode(changed).decode()
    return result


def loaded(tmp_path):
    store = Store(tmp_path / "store")
    return store, parse(FIXTURES.glob("*.jsonl.gz"), store)


def test_cards_from_the_first_and_latest_layouts_give_the_printed_hours():
    old = parse_card(response("2020-11-19"), "KNYC", "x")
    new = parse_card(response(), "KNYC", "x")
    for row, day in ((old, "2020-11-19"), (new, "2026-12-24")):
        card = (
            base64.b64decode(response(day)["body_base64"]).split(b" KNYC ")[1].split(b" KNYG ")[0]
        )
        printed = {line[1:4]: line for line in card.splitlines()}
        assert [t for _, t, _ in row.hours()] == [int(x) for x in printed[b"TMP"][4:].split()]
        assert [s for *_, s in row.hours()] == [int(x) for x in printed[b"TSD"][4:].split()]
        assert [v.hour for v, *_ in row.hours()] == [int(x) for x in printed[b"UTC"][4:].split()]
        assert row.hours()[0][0] == row.cycle_at + timedelta(hours=1)


def test_a_card_becomes_visible_exactly_five_minutes_after_its_upload(tmp_path):
    store, _ = loaded(tmp_path)
    reader = store.nbh_reader("KNYC", LATER)
    for row in store.get_nbh("KNYC", LATER):
        visible = row.last_modified + timedelta(minutes=5)
        assert row not in store.get_nbh("KNYC", visible - TICK)
        assert row in store.get_nbh("KNYC", visible)
        assert reader.latest_nbh("KNYC", visible - TICK) != row
        assert reader.latest_nbh("KNYC", visible) == row


def test_the_latest_card_is_the_newest_visible_cycle_even_when_uploads_are_out_of_order(tmp_path):
    first = parse_card(response(), "KNYC", "x")
    values = first.model_dump()
    late_cycle = first.cycle_at + timedelta(hours=1)
    # The newer cycle uploads first; the older one arrives an hour later.
    early_upload = late_cycle + timedelta(minutes=50)
    newer = NBHForecast.model_validate(
        {
            **values,
            "cycle_at": late_cycle,
            "key": nbh_key(late_cycle),
            "last_modified": early_upload,
            "available_at": early_upload + timedelta(minutes=5),
        }
    )
    late_upload = early_upload + timedelta(hours=1)
    older = NBHForecast.model_validate(
        {
            **values,
            "last_modified": late_upload,
            "available_at": late_upload + timedelta(minutes=5),
        }
    )
    store = Store(tmp_path)
    store.publish_nbh([newer, older])
    reader = store.nbh_reader("KNYC", LATER)
    assert reader.latest_nbh("KNYC", newer.available_at - TICK) is None
    assert reader.latest_nbh("KNYC", newer.available_at) == newer
    assert reader.latest_nbh("KNYC", older.available_at) == newer


def test_a_missing_object_is_ledgered_and_never_filled(tmp_path):
    store, report = loaded(tmp_path)
    missing = [r for r in records() if "missing" in r]
    assert len(missing) == 1 and len(report["unusable"]) == 1
    assert report["unusable"][0][1:3] == [missing[0]["station"], missing[0]["key"]]
    stored = {r.key for r in store.get_nbh(missing[0]["station"], LATER)}
    assert missing[0]["key"] not in stored and stored


def test_a_card_whose_hours_disagree_with_its_cycle_is_rejected():
    def shift(body):
        at = body.index(b" UTC ", body.index(b" KNYC "))
        at = body.index(b"\n UTC ", at - 1) + 1 if body[at - 1 : at] != b"\n" else at
        return body[: at + 5] + b"  0" + body[at + 8 :]

    with pytest.raises(ValueError, match="UTC row disagrees"):
        parse_card(edited(response(), shift), "KNYC", "x")


def test_a_card_from_another_cycle_than_its_key_is_rejected():
    changed = copy.deepcopy(response())
    cycle = parse_card(changed, "KNYC", "x").cycle_at
    changed["key"] = nbh_key(cycle - timedelta(hours=1))
    with pytest.raises(ValueError, match="disagrees with its object key"):
        parse_card(changed, "KNYC", "x")


def test_a_card_cut_off_before_the_next_header_is_rejected():
    changed = copy.deepcopy(response())
    start = changed["range"][0]
    body = base64.b64decode(changed["body_base64"])[:2000]
    size = changed["headers"]["content-range"].partition("/")[2]
    changed["range"] = [start, start + len(body) - 1]
    changed["headers"]["content-range"] = f"bytes {start}-{start + len(body) - 1}/{size}"
    changed["body_base64"] = base64.b64encode(body).decode()
    with pytest.raises(ValueError, match="No complete KNYC card"):
        parse_card(changed, "KNYC", "x")


def test_a_second_version_of_a_stored_card_is_rejected_and_a_rerun_changes_nothing(tmp_path):
    store, _ = loaded(tmp_path)
    before = store.get_nbh("KNYC", LATER)
    parse(FIXTURES.glob("*.jsonl.gz"), store)
    assert store.get_nbh("KNYC", LATER) == before
    values = before[0].model_dump()
    values["temperature_f"] = (values["temperature_f"][0] + 1, *values["temperature_f"][1:])
    with pytest.raises(StoreError, match="Conflicting NBH card"):
        store.publish_nbh([NBHForecast.model_validate(values)])


def test_availability_cannot_be_stored_as_the_cycle_time():
    row = parse_card(response(), "KNYC", "x")
    with pytest.raises(ValidationError, match="plus five minutes"):
        NBHForecast.model_validate({**row.model_dump(), "available_at": row.cycle_at})


class Bucket:
    """Serve synthetic objects built from the real cards, with switchable layouts."""

    def __init__(self, *, upload_lag=timedelta(minutes=55), absent=(), padded=(), cut=()):
        self.upload_lag, self.absent, self.padded = upload_lag, set(absent), set(padded)
        self.cut = set(cut)
        self.ranges, self.whole = [], []
        self.card = base64.b64decode(response()["body_base64"])
        self.card = self.card[self.card.index(b" KNYC ") :].split(b" KNYG ")[0]

    def body(self, cycle):
        stamp = f"{cycle.month}/{cycle.day:02}/{cycle.year}  {cycle:%H%M} UTC".encode()
        names = [s.encode() for s in sorted(configured())] + [b"KZZZ"]
        cards = b"".join(
            b" " + n + b"   NBM  NBH GUIDANCE    " + stamp + b"\n" + self.card.split(b"\n", 1)[1]
            for n in names
        )
        return (b" " * 5000 + b"\n" if cycle in self.padded else b"") + cards

    def open_url(self, request, timeout):
        key = request.full_url.split(".com/", 1)[1]
        cycle = datetime.strptime(key[6:14] + key[15:17], "%Y%m%d%H").replace(tzinfo=UTC)
        if cycle in self.absent:
            raise HTTPError(request.full_url, 404, "missing", Message(), BytesIO())
        body, status = self.body(cycle), 200
        if cycle in self.cut:
            body = body[:4000]
        size, asked = len(body), request.get_header("Range")
        headers = {
            "Last-Modified": f"{cycle + self.upload_lag:%a, %d %b %Y %H:%M:%S} GMT",
            "ETag": '"x"',
        }
        if asked:
            start, end = map(int, asked.removeprefix("bytes=").split("-"))
            if start >= size:
                # S3's real 416 reply has no Content-Range header, only this XML body.
                xml = f"<Error><ActualObjectSize>{size}</ActualObjectSize></Error>".encode()
                raise HTTPError(request.full_url, 416, "past end", Message(), BytesIO(xml))
            end = min(end, size - 1)
            body, status = body[start : end + 1], 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            self.ranges.append(cycle)
        else:
            self.whole.append(cycle)
        result = BytesIO(body)
        result.status, result.headers = status, headers
        return result

    def collect(self, root, day=date(2026, 7, 15)):
        path = NBHCollector(root, open_url=self.open_url, sleep=lambda s: None).collect_day(day)
        return [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]


def cycles(rows, station):
    keys = [r.get("key") or r["response"]["key"] for r in rows if r["station"] == station]
    return [int(key[15:17]) for key in keys]


def test_each_decision_archives_the_newest_card_that_was_visible_by_then(tmp_path):
    start, _ = climate_bounds("KNYC", date(2026, 7, 15))
    assert start.hour == 5  # Local standard time, although July clocks show daylight time.
    assert cycles(Bucket().collect(tmp_path / "a"), "KNYC") == [12, 15, 18]
    # An upload finishing after the decision is kept in raw, then an older cycle is added.
    late = Bucket(upload_lag=timedelta(hours=1, minutes=56))
    assert cycles(late.collect(tmp_path / "b"), "KNYC") == [11, 12, 14, 15, 17, 18]


def test_a_layout_is_read_whole_once_and_then_reused_by_object_size(tmp_path):
    july = [datetime(2026, 7, 15, h, tzinfo=UTC) for h in range(24)]
    bucket = Bucket(padded=july[15:18])
    rows = bucket.collect(tmp_path)
    assert len(bucket.whole) == 2
    assert all("response" in r for r in rows)
    for row in rows:
        assert b" " + row["station"].encode() in base64.b64decode(row["response"]["body_base64"])


def test_an_absent_cycle_is_recorded_and_the_next_older_one_is_archived(tmp_path):
    rows = Bucket(absent=[datetime(2026, 7, 15, 15, tzinfo=UTC)]).collect(tmp_path)
    new_york = [r for r in rows if r["station"] == "KNYC"]
    assert cycles(rows, "KNYC") == [12, 14, 15, 18]
    assert [("missing" in r) for r in new_york] == [False, False, True, False]


def test_a_truncated_object_is_recorded_as_missing_its_card(tmp_path):
    rows = Bucket(cut=[datetime(2026, 7, 15, 15, tzinfo=UTC)]).collect(tmp_path)
    by_cycle = {r.get("key") or r["response"]["key"]: r for r in rows if r["station"] == "KNYC"}
    assert "no KNYC card" in by_cycle[nbh_key(datetime(2026, 7, 15, 15, tzinfo=UTC))]["missing"]
    assert cycles(rows, "KNYC") == [12, 14, 15, 18]


def test_a_finished_day_is_never_requested_again(tmp_path):
    first = Bucket()
    rows = first.collect(tmp_path)
    again = Bucket()
    assert again.collect(tmp_path) == rows
    assert not again.ranges and not again.whole
    shutil.rmtree(tmp_path)
