import json
import subprocess
from datetime import UTC, datetime

import httpx
import pytest

from sre_investigator.cluster import ClusterSource
from sre_investigator.sources import SourceUnavailable

NS, POD = "orders--production", "orders-api-7c9d8f6b5-x2k4p"
POD_JSON = {
    "spec": {
        "nodeName": "node-a",
        "containers": [{"name": "app", "resources": {"limits": {"memory": "1Gi"}}}],
    },
    "status": {
        "phase": "Running",
        "containerStatuses": [
            {
                "name": "app",
                "image": "registry.example.invalid/orders-api:1.15.0",
                "restartCount": 3,
                "lastState": {
                    "terminated": {
                        "reason": "OOMKilled",
                        "exitCode": 137,
                        "startedAt": "2026-04-02T09:41:10Z",
                        "finishedAt": "2026-04-02T09:58:40Z",
                    }
                },
            }
        ],
    },
}
EVENTS_JSON = {
    "items": [
        {
            "lastTimestamp": "2026-04-02T09:58:40Z",
            "type": "Warning",
            "reason": "BackOff",
            "involvedObject": {"kind": "Pod", "name": POD},
            "message": "Back-off restarting failed container app",
        }
    ]
}
RS_JSON = {
    "items": [
        {
            "metadata": {
                "creationTimestamp": "2026-04-02T09:20:00Z",
                "annotations": {"deployment.kubernetes.io/revision": "8"},
                "ownerReferences": [{"kind": "Deployment", "name": "orders-api"}],
            },
            "spec": {"template": {"spec": {"containers": [{"image": "orders-api:1.15.0"}]}}},
        },
        {
            "metadata": {
                "creationTimestamp": "2026-03-30T12:00:00Z",
                "annotations": {"deployment.kubernetes.io/revision": "7"},
                "ownerReferences": [{"kind": "Deployment", "name": "orders-api"}],
            },
            "spec": {"template": {"spec": {"containers": [{"image": "orders-api:1.14.0"}]}}},
        },
        {
            "metadata": {"ownerReferences": [{"kind": "Deployment", "name": "orders-api-gateway"}]},
            "spec": {},
        },
    ]
}


class FakeKubectl:
    def __init__(self, replies=None, returncode=0, stderr=""):
        self.calls: list[list[str]] = []
        self.replies = replies or {}
        self.returncode = returncode
        self.stderr = stderr

    def __call__(self, argv, timeout_s):
        self.calls.append(argv)
        path = argv[-1]
        body = next((v for k, v in self.replies.items() if path.startswith(k)), "")
        out = body if isinstance(body, str) else json.dumps(body)
        return subprocess.CompletedProcess(argv, self.returncode, out, self.stderr)


def source(kubectl=None, handler=None):
    transport = httpx.MockTransport(handler or (lambda r: httpx.Response(500)))
    return ClusterSource(
        "my-ctx", "https://prom.example.invalid/query", runner=kubectl or FakeKubectl(), transport=transport
    )


def test_every_kubectl_call_is_get_raw_on_a_fixed_context():
    k = FakeKubectl(
        {
            f"/api/v1/namespaces/{NS}/pods/{POD}/log": "2026-04-02T09:58:31Z INFO x\n",
            f"/api/v1/namespaces/{NS}/pods/{POD}": POD_JSON,
            f"/api/v1/namespaces/{NS}/events": EVENTS_JSON,
            f"/apis/apps/v1/namespaces/{NS}/replicasets": RS_JSON,
        }
    )
    s = source(k)
    s.pod(NS, POD)
    s.events(NS, POD)
    s.previous_log(NS, POD, "app")
    s.rollouts(NS, "orders-api")
    assert len(k.calls) == 4
    for argv in k.calls:
        assert argv[:3] == ["kubectl", "--context", "my-ctx"]
        assert argv[-3:-1] == ["get", "--raw"]
        assert argv[-1].startswith(("/api/v1/namespaces/orders--production/", "/apis/apps/v1/namespaces/"))
    assert "previous=true" in k.calls[2][-1] and "timestamps=true" in k.calls[2][-1]


def test_pod_events_and_rollouts_are_mapped():
    k = FakeKubectl(
        {
            f"/api/v1/namespaces/{NS}/pods/{POD}": POD_JSON,
            f"/api/v1/namespaces/{NS}/events": EVENTS_JSON,
            f"/apis/apps/v1/namespaces/{NS}/replicasets": RS_JSON,
        }
    )
    s = source(k)
    pod = s.pod(NS, POD)
    assert pod["containers"][0]["last_state"] == {
        "reason": "OOMKilled",
        "exit_code": 137,
        "started_at": "2026-04-02T09:41:10Z",
        "finished_at": "2026-04-02T09:58:40Z",
    }
    assert pod["containers"][0]["memory_limit"] == "1Gi" and pod["node"] == "node-a"
    assert s.events(NS, POD)[0]["object"] == f"Pod/{POD}"
    assert [r["revision"] for r in s.rollouts(NS, "orders-api")] == ["7", "8"]


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.pod("../kube-system", POD),
        lambda s: s.pod(NS, "x/../../secrets"),
        lambda s: s.previous_log(NS, POD, "app&previous=false"),
        lambda s: s.rollouts(NS, "Orders"),
    ],
)
def test_bad_names_never_reach_kubectl(call):
    k = FakeKubectl()
    with pytest.raises(SourceUnavailable, match="invalid"):
        call(source(k))
    assert k.calls == []


def test_kubectl_errors_become_unavailable():
    with pytest.raises(SourceUnavailable, match="not found"):
        source(FakeKubectl(returncode=1, stderr='pods "x" NotFound')).pod(NS, POD)
    with pytest.raises(SourceUnavailable, match="kubectl error"):
        source(FakeKubectl(returncode=1, stderr="Unauthorized")).pod(NS, POD)
    with pytest.raises(SourceUnavailable, match="not JSON"):
        source(FakeKubectl({"/api": "<html>"})).pod(NS, POD)


def test_metric_uses_get_with_a_fixed_template():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": {"result": [{"values": [[1775120400, "0.5"]]}]}})

    start, end = datetime(2026, 4, 2, 8, tzinfo=UTC), datetime(2026, 4, 2, 10, tzinfo=UTC)
    points = source(handler=handler).metric(NS, POD, "memory_vs_limit", start, end)
    assert points == [["2026-04-02T09:00:00+00:00", 0.5]]
    (req,) = seen
    assert req.method == "GET" and req.url.host == "prom.example.invalid"
    assert req.url.path == "/query/api/v1/query_range"
    query = req.url.params["query"]
    assert f'namespace="{NS}",pod="{POD}"' in query and "container_memory_working_set_bytes" in query
    assert req.url.params["start"] == str(int(start.timestamp()))


def test_metric_errors_and_empty_results():
    start, end = datetime(2026, 4, 2, 8, tzinfo=UTC), datetime(2026, 4, 2, 10, tzinfo=UTC)
    empty = source(handler=lambda r: httpx.Response(200, json={"data": {"result": []}}))
    assert empty.metric(NS, POD, "restarts", start, end) == []
    with pytest.raises(SourceUnavailable, match="http 302"):
        source(handler=lambda r: httpx.Response(302, headers={"location": "https://evil.example"})).metric(
            NS, POD, "restarts", start, end
        )
    with pytest.raises(SourceUnavailable, match="unknown template"):
        source().metric(NS, POD, "up", start, end)


@pytest.mark.parametrize(
    ("context", "url"),
    [
        ("my-ctx; rm -rf /", "https://prom.example.invalid"),
        ("my-ctx", "http://prom.example.invalid"),
        ("my-ctx", "https://user:pw@prom.example.invalid"),
        ("my-ctx", "https://prom.example.invalid/?x=1"),
    ],
)
def test_bad_settings_are_refused(context, url):
    with pytest.raises(ValueError):
        ClusterSource(context, url)


def test_kubectl_nanosecond_timestamps_drive_the_time_cut():
    from sre_investigator.tools import cut_log_after

    log = "2026-04-02T09:58:31.123456789Z early\nno time\n2026-04-02T10:05:00.987654321Z LATE\nmore"
    kept, dropped = cut_log_after(log, datetime(2026, 4, 2, 10, tzinfo=UTC))
    assert "LATE" not in kept and "more" not in kept and dropped == 2
