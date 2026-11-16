"""GitLab live source against a mocked GitLab API. All values are SYNTHETIC. No network."""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from sre_investigator.gitlab import GitLabSource, clean_trace
from sre_investigator.sources import LOG_HEAD_CUT, SourceUnavailable, SourceUnsupported
from sre_investigator.tools import cut_log_after

BASE = "https://gitlab.example.invalid"
TOKEN = "test-token-not-real"
ZERO = "0" * 40
SHA_A, SHA_B = "a" * 40, "b" * 40

PIPELINE = {
    "id": 77,
    "project_id": 101,
    "status": "failed",
    "ref": "main",
    "sha": SHA_B,
    "before_sha": SHA_A,
    "created_at": "2026-03-10T08:00:00Z",
    "web_url": f"{BASE}/group/orders-etl/-/pipelines/77",
}


def job(job_id, status="failed", finished="2026-03-10T08:05:00Z", allow_failure=False, name=None):
    return {
        "id": job_id,
        "name": name or f"job-{job_id}",
        "stage": "test",
        "status": status,
        "failure_reason": "script_failure" if status == "failed" else None,
        "finished_at": finished,
        "allow_failure": allow_failure,
        "pipeline": {"id": 77, "project_id": 101},
    }


JOBS = [job(502, "success"), job(501)]
TRACE = (
    "\x1b[0KRunning with gitlab-runner\r\n"
    "section_start:1773129600:step_script\r\x1b[0K\x1b[0K\x1b[36;1mExecuting step\x1b[0;m\r\n"
    "\x1b[31;1mERROR: integration test failed: expected 3 rows, got 0\x1b[0;m\r\n"
    "progress 10%\rprogress 100%\n"
    "section_end:1773129700:step_script\r\x1b[0K\n"
)


def api(overrides=None, headers=None):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        routes = {
            "/api/v4/projects/101/pipelines/77": (200, PIPELINE),
            "/api/v4/projects/101/pipelines/77/jobs": (200, JOBS),
            "/api/v4/projects/101/pipelines/77/bridges": (200, []),
            "/api/v4/projects/101/jobs/501": (200, JOBS[1]),
            "/api/v4/projects/101/jobs/501/trace": (200, TRACE),
            "/api/v4/projects/101/repository/commits": (
                200,
                [{"id": SHA_B, "title": "change loader", "committed_date": "2026-03-10T07:50:00.000+00:00"}],
            ),
        } | (overrides or {})
        status, body = routes.get(request.url.path, (404, {"message": "404 Not Found"}))
        extra = (headers or {}).get(request.url.path, lambda r: {})(request)
        if isinstance(body, str):
            return httpx.Response(status, text=body, headers=extra)
        return httpx.Response(status, json=body, headers=extra)

    return handler, seen


def source(handler, **kw):
    return GitLabSource(BASE, TOKEN, transport=httpx.MockTransport(handler), **kw)


def test_pipeline_with_jobs_maps_to_the_source_shape():
    h, seen = api()
    p = source(h).pipeline(101, 77)
    assert p["status"] == "failed" and p["before_sha"] == SHA_A
    assert sorted(j["id"] for j in p["jobs"]) == [501, 502]
    assert all(r.method == "GET" for r in seen)
    assert all(r.headers["PRIVATE-TOKEN"] == TOKEN for r in seen)
    assert all(str(r.url).startswith(f"{BASE}/api/v4/projects/101/") for r in seen)


def test_jobs_are_read_across_pages():
    pages = {"1": [job(i) for i in range(1, 101)], "2": [job(500)]}

    def jobs_route(request):
        return {"X-Next-Page": "2"} if request.url.params.get("page", "1") == "1" else {}

    def handler(request):
        if request.url.path.endswith("/pipelines/77/jobs"):
            page = request.url.params.get("page", "1")
            return httpx.Response(200, json=pages[page], headers=jobs_route(request))
        return api()[0](request)

    p = source(handler).pipeline(101, 77)
    assert len(p["jobs"]) == 101 and not p.get("jobs_truncated")


def test_allow_failure_and_bridges_are_kept():
    h, _ = api(
        {
            "/api/v4/projects/101/pipelines/77/jobs": (200, [job(501, allow_failure=True)]),
            "/api/v4/projects/101/pipelines/77/bridges": (
                200,
                [{"id": 600, "name": "deploy-child", "status": "failed", "downstream_pipeline": {"id": 99}}],
            ),
        }
    )
    p = source(h).pipeline(101, 77)
    assert p["jobs"][0]["allow_failure"] is True
    assert p["failed_bridges"] == [
        {"name": "deploy-child", "downstream_pipeline_id": 99, "finished_at": None}
    ]


def test_job_relation_comes_from_gitlab():
    h, _ = api()
    j = source(h).job(101, 501)
    assert j["pipeline_id"] == 77 and j["project_id"] == 101


def test_job_log_is_cleaned_and_crlf_lines_survive():
    h, _ = api()
    log = source(h).job_log(101, 501)
    assert "\x1b" not in log and "section_start" not in log and "\r" not in log
    assert "Running with gitlab-runner" in log
    assert "ERROR: integration test failed: expected 3 rows, got 0" in log
    assert "progress 100%" in log and "progress 10%" not in log


def test_runner_timestamped_crlf_trace_goes_through_the_time_cut():
    raw = (
        "2026-03-10T08:04:59.100000Z 01O \x1b[31mERROR early failure\x1b[0m\r\n"
        "2026-03-10T08:06:00.000000Z 01E ERROR after the incident\r\n"
        "  continuation of the late error\r\n"
    )
    text, dropped = cut_log_after(clean_trace(raw), datetime(2026, 3, 10, 8, 5, tzinfo=UTC))
    assert text.startswith("2026-03-10T08:04:59.100000Z 01O ERROR early failure")
    assert dropped >= 2 and "after the incident" not in text


def test_huge_log_keeps_head_and_tail_and_says_so():
    big = "ERROR the first failure\n" + "noise line\n" * 200_000 + "=== 1 failed ===\n"
    h, _ = api({"/api/v4/projects/101/jobs/501/trace": (200, big)})
    log = source(h, max_log_bytes=100_000).job_log(101, 501)
    assert len(log.encode()) <= 100_000 + 200
    assert log.startswith("ERROR the first failure") and log.rstrip().endswith("=== 1 failed ===")
    assert LOG_HEAD_CUT in log


def test_commit_range_comes_without_diffs():
    h, seen = api()
    changes = source(h).changes(101, SHA_A, SHA_B)
    assert changes == [
        {"sha": SHA_B, "title": "change loader", "committed_at": "2026-03-10T07:50:00.000+00:00"}
    ]
    assert seen[-1].url.path.endswith("/repository/commits")
    assert seen[-1].url.params["ref_name"] == f"{SHA_A}..{SHA_B}"


def test_zero_before_sha_without_merge_request_is_unavailable():
    h, _ = api()
    with pytest.raises(SourceUnavailable, match="no previous commit"):
        source(h).changes(101, ZERO, SHA_B)


def test_merge_request_pipeline_uses_the_merge_base():
    h, _ = api(
        {
            "/api/v4/projects/101/pipelines/77": (
                200,
                PIPELINE | {"before_sha": ZERO, "ref": "refs/merge-requests/12/head"},
            ),
            "/api/v4/projects/101/merge_requests/12": (200, {"iid": 12, "diff_refs": {"base_sha": "c" * 40}}),
        }
    )
    p = source(h).pipeline(101, 77)
    assert p["before_sha"] == "c" * 40


@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "not found"), (401, "access denied"), (403, "access denied"), (502, "gitlab http 502")],
)
def test_errors_are_unavailable_and_never_echo_the_token(status, message):
    h, _ = api({"/api/v4/projects/101/pipelines/77": (status, {"message": TOKEN})})
    with pytest.raises(SourceUnavailable, match=message) as e:
        source(h).pipeline(101, 77)
    assert TOKEN not in str(e.value)


def test_unexpected_json_shape_is_unavailable():
    h, _ = api({"/api/v4/projects/101/pipelines/77": (200, ["not", "a", "dict"])})
    with pytest.raises(SourceUnavailable, match="unexpected"):
        source(h).pipeline(101, 77)


def test_redirects_are_not_followed():
    def handler(request):
        return httpx.Response(302, headers={"location": "https://evil.invalid/steal"})

    with pytest.raises(SourceUnavailable, match="302"):
        source(handler).pipeline(101, 77)


def test_past_incidents_are_not_connected():
    h, _ = api()
    with pytest.raises(SourceUnsupported):
        source(h).incidents("orders-etl")


@pytest.mark.parametrize(
    "url", ["http://gitlab.example.invalid", "https://user:pw@gitlab.example.invalid", "ftp://x"]
)
def test_base_url_must_be_plain_https(url):
    with pytest.raises(ValueError):
        GitLabSource(url, TOKEN)


def test_missing_token_is_refused():
    with pytest.raises(ValueError, match="GITLAB_TOKEN"):
        GitLabSource(BASE, "")


def test_proxy_environment_is_ignored(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    h, _ = api()
    assert source(h)._client._trust_env is False


def test_full_investigation_against_mocked_gitlab_only_reads(tmp_path):
    from sre_investigator import workflow
    from sre_investigator.config import load_settings
    from sre_investigator.llm import ScriptedModel
    from sre_investigator.models import InvestigationInput, RunStatus
    from sre_investigator.storage import Store
    from sre_investigator.tracing import MemoryTraceSink

    root = Path(__file__).parents[2]
    settings = load_settings(root / "config.example.toml").model_copy(
        update={"runbook_root": root / "runbooks"}
    )
    h, seen = api()
    script = {
        "decisions": [
            {
                "kind": "check",
                "tool": "get_changes",
                "args": {"project_id": 101, "before": SHA_A, "after": SHA_B},
            }
        ],
        "synthesis": [
            {
                "summary": "Integration test failed on missing rows.",
                "conclusion": "suspected_cause",
                "observations": [{"statement": "test got 0 rows", "evidence_ids": ["#2"]}],
                "hypotheses": [{"statement": "loader change broke it", "supporting": ["#2", "#3"]}],
                "next_step": "check the commit",
            }
        ],
    }
    report = workflow.run_investigation(
        InvestigationInput(
            project_id=101, pipeline_id=77, incident_time=datetime(2026, 3, 10, 8, 10, tzinfo=UTC)
        ),
        settings,
        source=source(h),
        model=ScriptedModel(script),
        store=Store(tmp_path / "db.sqlite3"),
        trace=MemoryTraceSink(),
    )
    assert report.run_status == RunStatus.COMPLETED and report.mode["source"] == "live"
    assert {r.method for r in seen} == {"GET"}
    assert TOKEN not in json.dumps(report.model_dump(mode="json"))


def test_default_limits_keep_the_first_error_of_a_huge_log(case_dir=None):
    from sre_investigator.sanitization import Sanitizer

    big = "ERROR the first failure\n" + "noise line\n" * 400_000 + "=== 1 failed ===\n"
    h, _ = api({"/api/v4/projects/101/jobs/501/trace": (200, big)})
    cleaned = Sanitizer(b"k").clean(source(h).job_log(101, 501))
    assert cleaned.text.startswith("ERROR the first failure") and "=== 1 failed ===" in cleaned.text


def test_long_commit_list_is_marked_as_cut():
    def handler(request):
        if request.url.path.endswith("/repository/commits"):
            commits = [
                {"id": "b" * 40, "title": f"c{i}", "committed_date": "2026-03-10T07:00:00+00:00"}
                for i in range(100)
            ]
            return httpx.Response(200, json=commits, headers={"X-Next-Page": "2"})
        return api()[0](request)

    changes = source(handler).changes(101, SHA_A, SHA_B)
    assert changes[-1] == {"list_truncated": True}


def test_failed_bridges_carry_their_finish_time():
    h, _ = api(
        {
            "/api/v4/projects/101/pipelines/77/bridges": (
                200,
                [
                    {
                        "id": 600,
                        "name": "child",
                        "status": "failed",
                        "finished_at": "2026-03-10T09:00:00Z",
                        "downstream_pipeline": {"id": 99},
                    }
                ],
            )
        }
    )
    assert source(h).pipeline(101, 77)["failed_bridges"][0]["finished_at"] == "2026-03-10T09:00:00Z"
