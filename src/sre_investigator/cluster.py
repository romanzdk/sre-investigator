"""Read-only Kubernetes + Prometheus source for pod-restart alerts (stage C2).

Kubernetes is read through the owner's own kube context with exactly one command shape:
`kubectl --context <fixed> get --raw <path>`, where <path> comes from the templates below with names that
passed the Kubernetes name pattern. Even when the context could write, this client has no code path that
runs any other kubectl verb. Prometheus / Thanos is read with HTTP GET on one fixed origin, with fixed
query templates; the model only picks a template name.
"""

import json
import re
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from sre_investigator.config import K8S_NAME
from sre_investigator.sources import LiveSource, SourceUnavailable

STEP_S = 300
MAX_OUTPUT_BYTES = 20_000_000
MAX_REPLICASETS = 500
# One series per query (aggregated over containers) so the evidence stays a plain time series.
QUERIES = {
    "memory_vs_limit": 'max(max by (container) (container_memory_working_set_bytes{{{sel},container!="",'
    'container!="POD"}}) / on (container) max by (container) (kube_pod_container_resource_limits'
    '{{{sel},resource="memory"}}))',
    "restarts": "sum(kube_pod_container_status_restarts_total{{{sel}}})",
    "cpu_throttling": "max(sum by (container) (rate(container_cpu_cfs_throttled_periods_total{{{sel}}}[5m])) "
    "/ sum by (container) (rate(container_cpu_cfs_periods_total{{{sel}}}[5m])))",
}

Runner = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def _run(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    """Output goes to a temp file so memory stays bounded; more than MAX_OUTPUT_BYTES is refused."""
    with tempfile.TemporaryFile() as out:
        done = subprocess.run(argv, stdout=out, stderr=subprocess.PIPE, timeout=timeout_s, check=False)  # noqa: S603 - argv list, no shell, fixed verb
        if out.tell() > MAX_OUTPUT_BYTES:
            raise SourceUnavailable(f"kubectl output over {MAX_OUTPUT_BYTES} bytes")
        out.seek(0)
        text = out.read().decode(errors="replace")
    return subprocess.CompletedProcess(
        argv, done.returncode, text, done.stderr.decode(errors="replace")[:2000]
    )


def _name(value: str) -> str:
    if not re.fullmatch(K8S_NAME, value) or len(value) > 253:
        raise SourceUnavailable("invalid Kubernetes name")
    return value


def _iso(value: Any) -> str | None:
    return str(value) if value else None


class ClusterSource(LiveSource):
    def __init__(
        self,
        context: str,
        prometheus_url: str,
        *,
        timeout_s: float = 20,
        log_tail_lines: int = 2000,
        runner: Runner = _run,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        parts = urlsplit(prometheus_url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query:
            raise ValueError("prometheus_url must be a plain https URL")
        if not re.fullmatch(r"[\w.@-]{1,100}", context):
            raise ValueError("invalid kube context name")
        self._context = context
        self._timeout_s = timeout_s
        self._tail = log_tail_lines
        self._runner = runner
        self._http = httpx.Client(
            base_url=prometheus_url.rstrip("/"),
            timeout=timeout_s,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _raw(self, path: str, what: str) -> str:
        if not path.startswith(("/api/v1/namespaces/", "/apis/apps/v1/namespaces/")):
            raise SourceUnavailable(f"{what}: path not allowed")
        argv = ["kubectl", "--context", self._context, f"--request-timeout={int(self._timeout_s)}s"]
        try:
            done = self._runner([*argv, "get", "--raw", path], self._timeout_s + 5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceUnavailable(f"{what}: kubectl failed ({type(exc).__name__})") from None
        if done.returncode != 0:
            reason = (
                "not found" if "NotFound" in done.stderr or "not found" in done.stderr else "kubectl error"
            )
            raise SourceUnavailable(f"{what}: {reason}")
        return done.stdout

    def _json(self, path: str, what: str) -> dict[str, Any]:
        try:
            data = json.loads(self._raw(path, what))
        except ValueError:
            raise SourceUnavailable(f"{what}: response is not JSON") from None
        if not isinstance(data, dict):
            raise SourceUnavailable(f"{what}: unexpected response shape")
        return data

    def pod(self, namespace: str, pod: str) -> dict[str, Any]:
        ns, name = _name(namespace), _name(pod)
        data = self._json(f"/api/v1/namespaces/{ns}/pods/{name}", f"pod {name}")
        spec, status = data.get("spec") or {}, data.get("status") or {}
        limits = {
            c.get("name"): ((c.get("resources") or {}).get("limits") or {}).get("memory")
            for c in spec.get("containers", [])
            if isinstance(c, dict)
        }
        containers = []
        for c in status.get("containerStatuses", []):
            if not isinstance(c, dict):
                continue
            ended = (c.get("lastState") or {}).get("terminated")
            current = c.get("state") or {}
            item: dict[str, Any] = {
                "name": c.get("name"),
                "image": c.get("image"),
                "restart_count": c.get("restartCount"),
                "memory_limit": limits.get(c.get("name")),
                "state": next(
                    (f"{k}: {(v or {}).get('reason') or ''}".strip(": ") for k, v in current.items()), None
                ),
            }
            if isinstance(ended, dict):
                item["last_state"] = {
                    "reason": ended.get("reason"),
                    "exit_code": ended.get("exitCode"),
                    "started_at": _iso(ended.get("startedAt")),
                    "finished_at": _iso(ended.get("finishedAt")),
                }
            containers.append(item)
        return {
            "uid": (data.get("metadata") or {}).get("uid"),
            "name": name,
            "namespace": ns,
            "phase": status.get("phase"),
            "node": spec.get("nodeName"),
            "containers": containers,
        }

    def events(self, namespace: str, pod: str) -> list[dict[str, Any]]:
        ns, name = _name(namespace), _name(pod)
        uid = str(self.pod(ns, name).get("uid") or "")
        selector = f"involvedObject.kind=Pod,involvedObject.name={name}"
        if re.fullmatch(r"[0-9a-f-]{36}", uid):
            selector += f",involvedObject.uid={uid}"  # a recreated pod with the same name has a new uid
        query = urlencode({"fieldSelector": selector})
        data = self._json(f"/api/v1/namespaces/{ns}/events?{query}", f"events of {name}")
        out = []
        for e in data.get("items", []):
            if not isinstance(e, dict):
                continue
            obj = e.get("involvedObject") or {}
            out.append(
                {
                    "time": _iso(e.get("firstTimestamp") or e.get("eventTime") or e.get("lastTimestamp")),
                    "last_seen": _iso(
                        e.get("lastTimestamp") or (e.get("series") or {}).get("lastObservedTime")
                    ),
                    "count": e.get("count") or (e.get("series") or {}).get("count"),
                    "type": e.get("type"),
                    "reason": e.get("reason"),
                    "object": f"{obj.get('kind')}/{obj.get('name')}",
                    "message": e.get("message"),
                }
            )
        return out

    def previous_log(self, namespace: str, pod: str, container: str) -> str:
        ns, name, c = _name(namespace), _name(pod), _name(container)
        # timestamps=true dates every line, so the time cut works on lines that carry no time of their own
        query = urlencode({"container": c, "previous": "true", "tailLines": self._tail, "timestamps": "true"})
        return self._raw(f"/api/v1/namespaces/{ns}/pods/{name}/log?{query}", f"previous log of {c}")

    def rollouts(self, namespace: str, workload: str) -> list[dict[str, Any]]:
        ns, w = _name(namespace), _name(workload)
        data = self._json(
            f"/apis/apps/v1/namespaces/{ns}/replicasets?limit={MAX_REPLICASETS}", f"rollouts of {w}"
        )
        out = []
        for rs in (r for r in data.get("items", []) if isinstance(r, dict)):
            meta = rs.get("metadata") or {}
            owners = meta.get("ownerReferences") or []
            if not any(
                o.get("kind") == "Deployment" and o.get("name") == w for o in owners if isinstance(o, dict)
            ):
                continue
            template = ((rs.get("spec") or {}).get("template") or {}).get("spec") or {}
            out.append(
                {
                    "revision": (meta.get("annotations") or {}).get("deployment.kubernetes.io/revision"),
                    "created_at": _iso(meta.get("creationTimestamp")),
                    "image": ", ".join(str(c.get("image")) for c in template.get("containers", [])),
                }
            )
        if not out:
            raise SourceUnavailable(
                f"rollouts of {w}: no ReplicaSets owned by Deployment {w} "
                "(other workload kinds are not supported)"
            )
        return sorted(out, key=lambda r: int(r["revision"]) if str(r["revision"]).isdigit() else 0)

    def metric(self, namespace: str, pod: str, name: str, start: datetime, end: datetime) -> list[list[Any]]:
        if name not in QUERIES:
            raise SourceUnavailable(f"metric {name}: unknown template")
        sel = f'namespace="{_name(namespace)}",pod="{_name(pod)}"'
        params: dict[str, str | int] = {
            "query": QUERIES[name].format(sel=sel),
            "start": int(start.timestamp()),
            "end": int(end.timestamp()),
            "step": STEP_S,
            # Thanos keeps raw samples only a few days; without this, older windows come back empty
            "max_source_resolution": "5m",
        }
        try:
            response = self._http.get("/api/v1/query_range", params=params)
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"metric {name}: request failed ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise SourceUnavailable(f"metric {name}: http {response.status_code}")
        try:
            result = response.json()["data"]["result"]
            values = result[0]["values"] if result else []
            return [[datetime.fromtimestamp(float(t), UTC).isoformat(), float(v)] for t, v in values]
        except (ValueError, KeyError, IndexError, TypeError):
            raise SourceUnavailable(f"metric {name}: unexpected response shape") from None
