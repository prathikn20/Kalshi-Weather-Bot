"""Arrival-delay boundaries use observed absence, never filename age."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest

from kwb.ops.ndfd_lag import measure
from kwb.schemas import Envelope
from kwb.store import RawEnvelope, read_envelopes


def poll(minute, keys=(), *, incomplete=False, day_offset=0):
    start = datetime(2026, 11, 13, 12, tzinfo=UTC) + timedelta(minutes=minute, days=day_offset)
    pages = []
    for index, day in enumerate((13, 12)):
        if incomplete and index:
            continue
        prefix = (start - timedelta(days=13 - day)).strftime("wmo/maxt/%Y/%m/%d/")
        params = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
        contents = "".join(
            f"<Contents><Key>{k}</Key></Contents>" for k in keys if k.startswith(prefix)
        )
        count = sum(k.startswith(prefix) for k in keys)
        body = f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Name>noaa-ndfd-pds</Name><Prefix>{prefix}</Prefix><KeyCount>{count}</KeyCount><IsTruncated>false</IsTruncated>{contents}</ListBucketResult>'
        env = Envelope(
            request_url="https://noaa-ndfd-pds.s3.amazonaws.com/?" + urlencode(params),
            request_params=params,
            http_status=200,
            requested_at=start + timedelta(seconds=index),
            received_at=start + timedelta(seconds=index + 1),
            body=body,
        )
        pages.append(RawEnvelope(str((minute, index)), "fixture", "synthetic", env))
    return pages


def key(minute=0):
    return f"wmo/maxt/2026/11/13/YGUZ98_KWBN_2026111312{minute:02}"


def test_censored_startup_and_outage_arrivals_never_enter_the_delay_sample():
    report = measure([*poll(0, [key()]), *poll(10, [key(), key(5)])])
    assert report["n"] == 0
    assert report["censored_count"] == 2
    assert report["censored_per_reason"] == {"startup": 1, "outage_or_incomplete_previous_poll": 1}


def test_a_continuously_observed_forty_minute_delay_enters_the_uncensored_sample():
    pages = [raw for minute in range(0, 40, 5) for raw in poll(minute)]
    report = measure([*pages, *poll(40, [key()])])
    assert report["n"] == 1
    assert report["rows"][0]["censored_reason"] is None
    assert report["rows"][0]["delay_seconds"] == 2401
    assert report["uncensored_share"] == 1


def test_lag_is_the_filename_based_99th_percentile_rounded_up_to_five_minutes():
    pages = []
    for i in range(100):
        stamp = datetime(2026, 11, 13, 12, tzinfo=UTC) + timedelta(days=i)
        obj = stamp.strftime("wmo/maxt/%Y/%m/%d/YGUZ98_KWBN_%Y%m%d%H%M")
        delay = 5 if i < 98 else (40 if i == 98 else 60)
        pages.extend(poll(delay - 5, day_offset=i))
        pages.extend(poll(delay, [obj], day_offset=i))
    report = measure(pages)
    assert report["n"] == 100
    assert report["p99_seconds"] == 2401
    assert report["max_seconds"] == 3601
    assert report["lag_seconds"] == 2700
    assert report["count_above_l"] == 1


def test_an_incomplete_previous_poll_censors_the_first_sighting():
    report = measure([*poll(35, incomplete=True), *poll(40, [key()])])
    assert report["n"] == 0
    assert report["gate_passed"] is False


def test_real_saved_multi_domain_arrival_pages_do_not_become_conus_samples():
    root = Path(__file__).parent / "fixtures/ndfd/2026-11-13"
    envelopes, _ = read_envelopes(sorted(root.glob("*.json.gz")), source="ndfd")
    report = measure(envelopes)
    assert len(report["input_envelopes"]) == 2
    assert report["keys_seen"] == 0
    assert report["n"] == 0


def test_the_measurement_gate_requires_at_least_half_the_seen_keys_to_be_uncensored():
    report = measure([*poll(0, [key()]), *poll(5, [key(), key(1), key(2)])])
    assert report["uncensored_share"] == pytest.approx(2 / 3)
    assert report["gate_passed"]
    report = measure([*poll(5, [key(), key(1)]), *poll(10, [key(), key(1), key(2)])])
    assert report["uncensored_share"] == pytest.approx(1 / 3)
    assert not report["gate_passed"]


def test_real_adjacent_archived_polls_bracket_an_uncensored_arrival():
    root = Path(__file__).parent / "fixtures/ndfd_lag"
    envelopes, _ = read_envelopes(sorted(root.glob("*.json.gz")), source="ndfd")
    report = measure(envelopes)
    assert report["n"] > 0
    assert report["successful_polls"] == 2
    assert any(r["delay_seconds"] > 300 for r in report["rows"] if r["censored_reason"] is None)


def test_exactly_half_uncensored_keys_pass_the_measurement_gate():
    report = measure([*poll(0, [key()]), *poll(5, [key(), key(1)])])
    assert report["uncensored_share"] == 0.5
    assert report["gate_passed"]


def test_the_previous_poll_must_have_completely_listed_the_keys_date_prefix():
    new_key = "wmo/maxt/2026/11/14/YGUZ98_KWBN_202611140000"
    report = measure([*poll(715), *poll(720, [new_key])])
    assert report["n"] == 0
    assert report["censored_per_reason"] == {"previous_prefix_not_completely_listed": 1}


def test_malformed_xml_in_the_previous_poll_censors_the_arrival():
    pages = poll(35)
    raw = pages[0]
    pages[0] = RawEnvelope(
        raw.source_id, raw.sha256, raw.locator, raw.envelope.model_copy(update={"body": "<invalid"})
    )
    report = measure([*pages, *poll(40, [key()])])
    assert report["n"] == 0
    assert report["censored_per_reason"] == {"outage_or_incomplete_previous_poll": 1}


def test_filename_dates_can_differ_from_the_listed_date_prefix():
    obj = "wmo/maxt/2026/11/13/YGUZ98_KWBN_202611122347"
    report = measure([*poll(5), *poll(10, [obj])])
    assert report["n"] == 1
    assert report["rows"][0]["delay_seconds"] == 44581
