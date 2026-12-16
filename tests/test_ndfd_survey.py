"""The complete inventory is required before extraction can be authorized."""

from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

from kwb.ops.ndfd_survey import CAP_BYTES, SurveyCapExceeded, enforce_cap, survey


def test_an_oversized_survey_stops_before_any_grib_download():
    cache = Mock()
    with pytest.raises(SurveyCapExceeded, match="exceeds"):
        enforce_cap({"complete": True, "total_bytes": CAP_BYTES + 1})
        cache.fetch_object("must never be reached")
    cache.fetch_object.assert_not_called()
    enforce_cap({"complete": True, "total_bytes": CAP_BYTES})


def test_an_incomplete_survey_cannot_authorize_grib_downloads():
    with pytest.raises(ValueError, match="Incomplete"):
        enforce_cap({"complete": False, "total_bytes": 0})


def test_the_survey_counts_every_selected_object_and_reports_long_gaps():
    cache = Mock(root=Path("unused"))
    prefix = "wmo/maxt/2026/"
    objects = [
        ("wmo/maxt/2026/11/13/YGUZ98_KWBN_202611130000", 10),
        ("wmo/maxt/2026/11/13/YGUZ98_KWBN_202611131200", 20),
        ("wmo/maxt/2026/11/13/YGUZ97_KWBN_202611131200", 30),
    ]
    contents = "".join(
        f"<Contents><Key>{key}</Key><Size>{size}</Size><ETag>etag</ETag></Contents>"
        for key, size in objects
    )
    cache.cached_response.return_value = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<Name>noaa-ndfd-pds</Name><Prefix>{prefix}</Prefix><KeyCount>3</KeyCount>"
        f"<IsTruncated>false</IsTruncated>{contents}</ListBucketResult>"
    ).encode()
    report = survey(cache, date(2026, 11, 13), date(2026, 11, 13), "test")
    assert report["complete"]
    assert report["total_objects"] == 2
    assert report["total_bytes"] == 30
    assert report["by_year"] == {"2026": {"objects": 2, "bytes": 30}}
    assert len(report["gaps_over_six_hours"]) == 2
    assert report["excluded"] == {"days_4_7": 1}
    cache.fetch_object.assert_not_called()


def test_the_survey_command_publishes_the_report_and_refuses_an_oversized_inventory(
    monkeypatch, tmp_path
):
    import json
    import sys

    from kwb.ops import ndfd_survey

    cache = Mock()
    monkeypatch.setattr(ndfd_survey, "NDFDCache", lambda root: cache)
    monkeypatch.setattr(
        ndfd_survey,
        "survey",
        lambda *args, **kwargs: {"complete": True, "total_bytes": CAP_BYTES + 1},
    )
    report = tmp_path / "survey.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "survey",
            "--cache",
            str(tmp_path / "cache"),
            "--report",
            str(report),
            "--snapshot",
            "test",
        ],
    )
    with pytest.raises(SurveyCapExceeded):
        ndfd_survey.main()
    assert json.loads(report.read_text())["total_bytes"] == CAP_BYTES + 1
    cache.fetch_object.assert_not_called()
    cache.close.assert_called_once()
