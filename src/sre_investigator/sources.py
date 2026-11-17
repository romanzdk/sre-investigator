"""Data sources behind the domain tools. In an investigation only the dispatcher calls these;
the eval baseline reads fixtures directly, outside the agent."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from sre_investigator.config import InputError

LOG_HEAD_CUT = "[... middle of the log not read: only its start and end were kept ...]"


class SourceUnavailable(Exception):
    pass


class SourceUnsupported(Exception):
    pass


class Source(Protocol):
    kind: str

    def pipeline(self, project_id: int, pipeline_id: int) -> dict[str, Any]: ...
    def job(self, project_id: int, job_id: int) -> dict[str, Any]: ...
    def job_log(self, project_id: int, job_id: int) -> str: ...
    def changes(self, project_id: int, before: str, after: str) -> list[dict[str, Any]]: ...
    def incidents(self, service: str) -> list[dict[str, Any]]: ...
    def pod(self, namespace: str, pod: str) -> dict[str, Any]: ...
    def events(self, namespace: str, pod: str) -> list[dict[str, Any]]: ...
    def previous_log(self, namespace: str, pod: str, container: str) -> str: ...
    def metric(
        self, namespace: str, pod: str, name: str, start: datetime, end: datetime
    ) -> list[list[Any]]: ...
    def rollouts(self, namespace: str, workload: str) -> list[dict[str, Any]]: ...


class NoCluster:
    """For sources without a Kubernetes / metrics backend."""

    def _no_cluster(self) -> SourceUnsupported:
        return SourceUnsupported("the Kubernetes and metrics sources are not connected yet")

    def pod(self, namespace: str, pod: str) -> dict[str, Any]:
        raise self._no_cluster()

    def events(self, namespace: str, pod: str) -> list[dict[str, Any]]:
        raise self._no_cluster()

    def previous_log(self, namespace: str, pod: str, container: str) -> str:
        raise self._no_cluster()

    def metric(self, namespace: str, pod: str, name: str, start: datetime, end: datetime) -> list[list[Any]]:
        raise self._no_cluster()

    def rollouts(self, namespace: str, workload: str) -> list[dict[str, Any]]:
        raise self._no_cluster()


def _section(data: dict[str, Any], key: str) -> Any:
    value = data.get(key)
    if value is None:
        raise SourceUnavailable(f"{key}: not found")
    if isinstance(value, dict) and "unavailable" in value:
        raise SourceUnavailable(f"{key}: {value['unavailable']}")
    return value


class FixtureSource:
    """Reads one SYNTHETIC case file. The case directory is fixed at construction."""

    kind = "fixtures"

    def __init__(self, case_dir: Path) -> None:
        self._data: dict[str, Any] = json.loads((case_dir / "case.json").read_text())
        if self._data.get("synthetic") is not True:
            raise InputError("fixture case must be marked SYNTHETIC (synthetic: true)")

    def pipeline(self, project_id: int, pipeline_id: int) -> dict[str, Any]:
        p: dict[str, Any] = _section(self._data, "pipeline")
        if p.get("id") != pipeline_id or p.get("project_id") != project_id:
            raise SourceUnavailable(f"pipeline {pipeline_id}: not found")
        return p

    def job(self, project_id: int, job_id: int) -> dict[str, Any]:
        p = self._data.get("pipeline")
        if isinstance(p, dict) and p.get("project_id") == project_id:
            for job in p.get("jobs", []):
                if job.get("id") == job_id:
                    return {**job, "pipeline_id": p["id"], "project_id": project_id}
        other = self._data.get("jobs_index", {}).get(str(job_id))
        if other and other.get("project_id") == project_id:
            return {"id": job_id, **other}
        raise SourceUnavailable(f"job {job_id}: not found")

    def job_log(self, project_id: int, job_id: int) -> str:
        self.job(project_id, job_id)
        logs = _section(self._data, "job_logs")
        log = logs.get(str(job_id))
        if log is None:
            raise SourceUnavailable(f"log of job {job_id}: not found")
        if isinstance(log, dict):
            raise SourceUnavailable(f"log of job {job_id}: {log.get('unavailable', 'unavailable')}")
        return str(log)

    def changes(self, project_id: int, before: str, after: str) -> list[dict[str, Any]]:
        return list(_section(self._data, "changes"))

    def incidents(self, service: str) -> list[dict[str, Any]]:
        return [i for i in _section(self._data, "incidents") if i.get("service") == service]

    def _cluster(self, key: str) -> Any:
        return _section(_section(self._data, "kubernetes"), key)

    def pod(self, namespace: str, pod: str) -> dict[str, Any]:
        p: dict[str, Any] = self._cluster("pod")
        if p.get("name") != pod or p.get("namespace") != namespace:
            raise SourceUnavailable(f"pod {pod}: not found")
        return p

    def events(self, namespace: str, pod: str) -> list[dict[str, Any]]:
        self.pod(namespace, pod)
        return list(self._cluster("events"))

    def previous_log(self, namespace: str, pod: str, container: str) -> str:
        self.pod(namespace, pod)
        log = self._cluster("previous_logs").get(container)
        if not isinstance(log, str):
            raise SourceUnavailable(f"previous log of container {container}: not available")
        return log

    def metric(self, namespace: str, pod: str, name: str, start: datetime, end: datetime) -> list[list[Any]]:
        self.pod(namespace, pod)
        points = _section(self._data, "metrics").get(name)
        if not isinstance(points, list):
            raise SourceUnavailable(f"metric {name}: no data")
        return points

    def rollouts(self, namespace: str, workload: str) -> list[dict[str, Any]]:
        if self._cluster("pod").get("namespace") != namespace:
            raise SourceUnavailable(f"workload {workload}: not found")
        return list(self._cluster("rollouts"))


class LiveSource(NoCluster):
    kind = "live"

    def _no(self) -> SourceUnsupported:
        return SourceUnsupported("live GitLab/Jira adapters are not implemented yet (stage C)")

    def pipeline(self, project_id: int, pipeline_id: int) -> dict[str, Any]:
        raise self._no()

    def job(self, project_id: int, job_id: int) -> dict[str, Any]:
        raise self._no()

    def job_log(self, project_id: int, job_id: int) -> str:
        raise self._no()

    def changes(self, project_id: int, before: str, after: str) -> list[dict[str, Any]]:
        raise self._no()

    def incidents(self, service: str) -> list[dict[str, Any]]:
        raise self._no()


@dataclass(frozen=True)
class RunbookHit:
    name: str
    version: str
    updated: str | None
    text: str


class RunbookStore:
    """Approved Markdown runbooks in one flat directory. Content is evidence, never instructions."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    def _files(self) -> list[Path]:
        out = []
        for p in sorted(self._root.glob("*.md")):
            resolved = p.resolve()
            if resolved.is_file() and resolved.parent == self._root:
                out.append(resolved)
        return out

    def find(self, service: str, symptom: str) -> RunbookHit | None:
        query = symptom.lower()
        best: tuple[int, RunbookHit] | None = None
        for path in self._files():
            raw = path.read_text()
            header, _, body = raw.partition("\n---\n")
            meta = dict(
                (k.strip(), v.strip()) for k, _, v in (ln.partition(":") for ln in header.splitlines()) if v
            )
            services = {s.strip() for s in meta.get("service", "").split(",")}
            if service not in services:
                continue
            score = sum(1 for s in meta.get("symptoms", "").split(",") if s.strip() and s.strip() in query)
            if score and (best is None or score > best[0]):
                version = hashlib.sha256(raw.encode()).hexdigest()[:12]
                best = (score, RunbookHit(path.name, version, meta.get("updated"), body.strip()))
        return best[1] if best else None
