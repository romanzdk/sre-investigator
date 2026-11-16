import json

import pytest

from sre_investigator.sources import FixtureSource, LiveSource, SourceUnavailable, SourceUnsupported

CASE = {
    "synthetic": True,
    "pipeline": {
        "id": 5001,
        "project_id": 101,
        "status": "failed",
        "jobs": [
            {"id": 9001, "name": "load", "status": "failed"},
            {"id": 9002, "name": "dq", "status": "failed"},
        ],
    },
    "job_logs": {"9001": "ERROR boom", "9002": {"unavailable": "log expired"}},
    "jobs_index": {"9100": {"pipeline_id": 4999, "project_id": 101}},
    "changes": {"unavailable": "GitLab compare API returned 503"},
    "incidents": [],
}


@pytest.fixture
def source(tmp_path):
    (tmp_path / "case.json").write_text(json.dumps(CASE))
    return FixtureSource(tmp_path)


def test_pipeline_is_returned_for_matching_project(source):
    assert source.pipeline(101, 5001)["status"] == "failed"


def test_pipeline_of_other_project_is_not_found(source):
    with pytest.raises(SourceUnavailable, match="not found"):
        source.pipeline(102, 5001)


def test_job_relation_comes_from_pipeline_or_index(source):
    assert source.job(101, 9001)["pipeline_id"] == 5001
    assert source.job(101, 9100)["pipeline_id"] == 4999


def test_missing_log_is_an_error_not_empty(source):
    with pytest.raises(SourceUnavailable, match="log expired"):
        source.job_log(101, 9002)
    with pytest.raises(SourceUnavailable, match="not found"):
        source.job_log(101, 12345)


def test_unavailable_section_raises(source):
    with pytest.raises(SourceUnavailable, match="503"):
        source.changes(101, "aaaaaaa", "bbbbbbb")


def test_empty_incident_list_is_a_successful_empty_result(source):
    assert source.incidents("orders-etl") == []


def test_non_synthetic_fixture_is_refused(tmp_path):
    (tmp_path / "case.json").write_text(json.dumps({**CASE, "synthetic": False}))
    with pytest.raises(ValueError, match="SYNTHETIC"):
        FixtureSource(tmp_path)


def test_live_source_is_explicitly_unsupported():
    with pytest.raises(SourceUnsupported):
        LiveSource().pipeline(101, 5001)
