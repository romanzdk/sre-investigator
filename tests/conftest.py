import socket

import pytest


class NetworkBlocked(RuntimeError):
    pass


def _blocked(*_args: object, **_kwargs: object) -> None:
    raise NetworkBlocked("network access is disabled in tests")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)


SYNTHETIC_CASE = {
    "synthetic": True,
    "pipeline": {
        "id": 5001,
        "project_id": 101,
        "status": "failed",
        "ref": "main",
        "sha": "bbbbbbb",
        "before_sha": "aaaaaaa",
        "created_at": "2026-03-10T08:00:00+00:00",
        "web_url": "https://git.example.invalid/data/orders-etl/-/pipelines/5001?private_token=CANARYurl",
        "jobs": [
            {
                "id": 9001,
                "name": "load_orders",
                "stage": "load",
                "status": "failed",
                "failure_reason": "script_failure",
                "finished_at": "2026-03-10T08:05:00+00:00",
            },
            {"id": 9002, "name": "lint", "stage": "test", "status": "success"},
        ],
    },
    "jobs_index": {"9100": {"pipeline_id": 4999, "project_id": 101}},
    "job_logs": {
        "9001": "\n".join(
            [f"INFO step {i}" for i in range(50)]
            + [
                "export TOKEN=glpat-CANARYaaaaBBBBccccDDDD1234",
                "ERROR column orders.discount_code does not exist",
                "contact oncall@example.com",
            ]
            + [f"INFO cleanup {i}" for i in range(5)]
        ),
        "9100": "ERROR other pipeline",
    },
    "changes": [
        {"sha": "bbbbbbb", "committed_at": "2026-03-10T07:50:00+00:00", "title": "drop discount_code column"},
        {
            "sha": "ccccccc",
            "committed_at": "2026-03-11T09:00:00+00:00",
            "title": "FIX: restore column (later)",
        },
    ],
    "incidents": [
        {
            "key": "OPS-1",
            "service": "orders-etl",
            "created_at": "2026-01-05T10:00:00+00:00",
            "summary": "load failed after column rename",
            "resolved_at": "2026-01-05T12:00:00+00:00",
            "resolution": "re-added the column",
        },
        {
            "key": "OPS-9",
            "service": "orders-etl",
            "created_at": "2026-03-12T10:00:00+00:00",
            "summary": "postmortem of this incident",
            "resolution": "future info",
        },
    ],
}


@pytest.fixture
def write_case(tmp_path):
    import copy
    import json

    def write(name="case", **overrides):
        d = tmp_path / name
        d.mkdir()
        (d / "case.json").write_text(json.dumps(copy.deepcopy(SYNTHETIC_CASE) | overrides))
        return d

    return write


@pytest.fixture
def case_dir(write_case):
    return write_case()
