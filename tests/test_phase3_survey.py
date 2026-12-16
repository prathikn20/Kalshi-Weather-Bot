"""Budget and timestamp invariants for the read-only input survey."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


def client_module():
    path = Path(__file__).resolve().parents[1] / "scripts/survey_phase3_inputs.py"
    spec = importlib.util.spec_from_file_location("survey_phase3_inputs", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Response:
    status = 200
    headers = {}

    def __init__(self, body=b"public-source"):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self, limit):
        return self.body[:limit]


def test_a_five_hundred_and_first_survey_object_attempt_is_refused_before_network_access(tmp_path):
    module = client_module()
    calls = []
    survey = module.Survey(tmp_path, open_url=lambda *a, **k: calls.append(True) or Response())
    survey.db.executemany(
        "INSERT INTO requests(key,kind,reservation,bytes,status) VALUES(?,?,?,?,?)",
        [(str(i), "object", 0, 0, 200) for i in range(500)],
    )
    with pytest.raises(RuntimeError, match="object-read cap"):
        survey.object("noaa-gefs-pds", "new-key", max_bytes=100)
    assert calls == []
    assert survey.counts()[0]["requests"] == 500


def test_the_survey_byte_cap_includes_listing_responses_and_blocks_the_network_call(tmp_path):
    module = client_module()
    calls = []
    survey = module.Survey(tmp_path, open_url=lambda *a, **k: calls.append(True) or Response(b"x"))
    survey.db.execute(
        "INSERT INTO requests(key,kind,reservation,bytes,status) VALUES(?,?,?,?,?)",
        ("prior-listing", "listing", 4_999_999_998, 4_999_999_998, 200),
    )
    with pytest.raises(RuntimeError, match="byte cap"):
        survey.fetch("https://noaa-gefs-pds.s3.amazonaws.com/", max_bytes=2)
    assert calls == []
    assert sum(row["bytes"] for row in survey.counts()) == 4_999_999_998


def test_later_archive_uploads_remain_availability_unknown_instead_of_using_cycle_time():
    module = client_module()
    cycle = datetime(2020, 6, 15, 12, tzinfo=UTC)
    decision = cycle + timedelta(hours=6)
    assert module.availability_status(cycle + timedelta(days=100), cycle, decision) == (
        "later re-upload; historical availability unknown"
    )
    assert module.availability_status(decision, cycle, decision) == "listed before decision"
    assert module.availability_status(decision + timedelta(microseconds=1), cycle, decision) == (
        "published after decision"
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        module.availability_status(cycle.replace(tzinfo=None), cycle, decision)


def test_cached_survey_responses_are_reused_without_spending_the_budget_twice(tmp_path):
    module = client_module()
    calls = []
    survey = module.Survey(tmp_path, open_url=lambda *a, **k: calls.append(True) or Response())
    expected = survey.object("noaa-gefs-pds", "same-key", max_bytes=100)
    resumed = module.Survey(tmp_path, open_url=lambda *a, **k: calls.append(True) or Response())
    assert resumed.object("noaa-gefs-pds", "same-key", max_bytes=100) == expected
    assert len(calls) == 1
    assert resumed.counts() == survey.counts()
