"""Read-only GitLab source (stage C). Only HTTP GET, one fixed origin, no redirects, no proxy env.

The token is sent only as the PRIVATE-TOKEN header; it never enters evidence, errors or reports.
Even when the token itself could write, this client has no code path that sends anything but GET.
"""

import re
from collections import deque
from typing import Any
from urllib.parse import urlsplit

import httpx

from sre_investigator.sources import LOG_HEAD_CUT, NoCluster, SourceUnavailable, SourceUnsupported

ZERO_SHA = "0" * 40
MAX_PAGES = 10
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SECTION = re.compile(r"section_(?:start|end):\d+:[\w.-]+(?:\[[^\]]*\])?")
_MR_REF = re.compile(r"^refs/merge-requests/(\d+)/head$")


def clean_trace(text: str) -> str:
    """Remove terminal colour codes and GitLab section markers; a carriage return inside a line is a
    progress-bar overwrite, so only the text after the last one is kept (a trailing CR is a line end)."""
    text = _SECTION.sub("", _ANSI.sub("", text))
    lines = []
    for line in text.split("\n"):
        line = line.removesuffix("\r")
        lines.append(line.rsplit("\r", 1)[-1])
    return "\n".join(lines)


class GitLabSource(NoCluster):
    kind = "live"

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 20,
        max_log_bytes: int = 2_000_000,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            raise ValueError("GitLab base_url must be a plain https URL")
        if not token:
            raise ValueError("GITLAB_TOKEN is not set")
        origin = f"https://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
        self._max_log_bytes = max_log_bytes
        self._client = httpx.Client(
            base_url=f"{origin}/api/v4",
            headers={"PRIVATE-TOKEN": token},
            timeout=timeout_s,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def _check(self, response: httpx.Response, what: str) -> None:
        if response.status_code == 200:
            return
        if response.status_code == 404:
            raise SourceUnavailable(f"{what}: not found")
        if response.status_code in (401, 403):
            raise SourceUnavailable(f"{what}: access denied")
        raise SourceUnavailable(f"{what}: gitlab http {response.status_code}")

    def _get(self, path: str, what: str, params: dict[str, Any] | None = None) -> httpx.Response:
        try:
            response = self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"{what}: request failed ({type(exc).__name__})") from None
        self._check(response, what)
        return response

    def _json(self, response: httpx.Response, what: str, shape: type) -> Any:
        try:
            data = response.json()
        except ValueError:
            raise SourceUnavailable(f"{what}: response is not JSON") from None
        if not isinstance(data, shape):
            raise SourceUnavailable(f"{what}: unexpected response shape")
        return data

    def _object(self, path: str, what: str) -> dict[str, Any]:
        data: dict[str, Any] = self._json(self._get(path, what), what, dict)
        return data

    def _pages(self, path: str, what: str, params: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        items: list[dict[str, Any]] = []
        page = "1"
        for _ in range(MAX_PAGES):
            response = self._get(path, what, params | {"per_page": 100, "page": page})
            items += [i for i in self._json(response, what, list) if isinstance(i, dict)]
            page = response.headers.get("X-Next-Page", "")
            if not page:
                return items, False
        return items, True

    def pipeline(self, project_id: int, pipeline_id: int) -> dict[str, Any]:
        base = f"/projects/{project_id}/pipelines/{pipeline_id}"
        p = self._object(base, f"pipeline {pipeline_id}")
        jobs, jobs_cut = self._pages(f"{base}/jobs", f"jobs of pipeline {pipeline_id}", {})
        bridges, _ = self._pages(f"{base}/bridges", f"bridges of pipeline {pipeline_id}", {})
        before = p.get("before_sha")
        mr = _MR_REF.match(str(p.get("ref") or ""))
        if (not before or before == ZERO_SHA) and mr:
            merge_request = self._object(
                f"/projects/{project_id}/merge_requests/{mr.group(1)}", "merge request"
            )
            before = (merge_request.get("diff_refs") or {}).get("base_sha") or before
        return {
            "id": p.get("id"),
            "project_id": p.get("project_id"),
            "status": p.get("status"),
            "ref": p.get("ref"),
            "sha": p.get("sha"),
            "before_sha": before,
            "created_at": p.get("created_at"),
            "web_url": p.get("web_url"),
            "jobs": [
                {
                    k: j.get(k)
                    for k in (
                        "id",
                        "name",
                        "stage",
                        "status",
                        "failure_reason",
                        "finished_at",
                        "allow_failure",
                    )
                }
                for j in jobs
            ],
            "jobs_truncated": jobs_cut,
            "failed_bridges": [
                {
                    "name": b.get("name"),
                    "downstream_pipeline_id": (b.get("downstream_pipeline") or {}).get("id"),
                    "finished_at": b.get("finished_at"),
                }
                for b in bridges
                if b.get("status") == "failed"
            ],
        }

    def job(self, project_id: int, job_id: int) -> dict[str, Any]:
        j = self._object(f"/projects/{project_id}/jobs/{job_id}", f"job {job_id}")
        pipeline = j.get("pipeline") or {}
        return {
            "id": j.get("id"),
            "pipeline_id": pipeline.get("id"),
            "project_id": pipeline.get("project_id", project_id),
            "finished_at": j.get("finished_at"),
        }

    def job_log(self, project_id: int, job_id: int) -> str:
        """Stream the trace; keep its first and last half of max_log_bytes and mark the cut middle."""
        what = f"log of job {job_id}"
        half = self._max_log_bytes // 2
        head = bytearray()
        tail: deque[bytes] = deque()
        tail_size = 0
        cut = False
        try:
            with self._client.stream("GET", f"/projects/{project_id}/jobs/{job_id}/trace") as response:
                self._check(response, what)
                for chunk in response.iter_bytes():
                    if len(head) < half:
                        take = chunk[: half - len(head)]
                        head += take
                        chunk = chunk[len(take) :]
                    if not chunk:
                        continue
                    tail.append(chunk)
                    tail_size += len(chunk)
                    while tail_size - len(tail[0]) >= half:
                        tail_size -= len(tail.popleft())
                        cut = True
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"{what}: request failed ({type(exc).__name__})") from None
        rest = b"".join(tail)
        if len(rest) > half:
            rest, cut = rest[-half:], True
        if not cut:
            return clean_trace((bytes(head) + rest).decode("utf-8", errors="replace"))
        first = bytes(head).decode("utf-8", errors="replace").rsplit("\n", 1)[0]
        last = rest.decode("utf-8", errors="replace").split("\n", 1)[-1]
        return clean_trace(f"{first}\n{LOG_HEAD_CUT}\n{last}")

    def changes(self, project_id: int, before: str, after: str) -> list[dict[str, Any]]:
        if not before or set(before) == {"0"}:
            raise SourceUnavailable("changes: no previous commit for this pipeline")
        commits, cut = self._pages(
            f"/projects/{project_id}/repository/commits", "changes", {"ref_name": f"{before}..{after}"}
        )
        items: list[dict[str, Any]] = [
            {"sha": c.get("id"), "title": c.get("title"), "committed_at": c.get("committed_date")}
            for c in commits
        ]
        return [*items, {"list_truncated": True}] if cut else items

    def incidents(self, service: str) -> list[dict[str, Any]]:
        raise SourceUnsupported("past incidents (Jira) are not connected")
