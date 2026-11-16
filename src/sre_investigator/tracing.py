"""Metadata-only tracing. Content (prompts, logs, tool arguments, model output) never goes here."""

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

TRACE_KEYS = frozenset(
    {
        "run_id",
        "node",
        "tool",
        "status",
        "duration_ms",
        "model",
        "app_version",
        "prompt_version",
        "policy_version",
        "project_id",
        "source_mode",
        "termination",
        "run_status",
        "conclusion",
        "tool_calls",
        "model_calls",
        "input_tokens",
        "output_tokens",
        "kind",
        "redactions",
        "evidence_count",
    }
)


class TraceSink(Protocol):
    def emit(self, event: str, **fields: Any) -> None: ...


def _check(fields: dict[str, Any]) -> None:
    unknown = set(fields) - TRACE_KEYS
    if unknown:
        raise ValueError(f"trace keys not allowed: {sorted(unknown)}")
    for key, value in fields.items():
        if value is not None and not isinstance(value, str | int | float | bool):
            raise ValueError(f"trace value for {key} must be a scalar")


class MemoryTraceSink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, event: str, **fields: Any) -> None:
        _check(fields)
        self.events.append({"event": event, **fields})


class JsonlTraceSink:
    def __init__(self, path: Path, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._path = path
        self._now = now
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    def emit(self, event: str, **fields: Any) -> None:
        _check(fields)
        line = json.dumps({"ts": self._now().isoformat(), "event": event, **fields})
        fd = os.open(self._path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(line + "\n")


def purge_trace(path: Path, cutoff: datetime) -> int:
    if not path.exists():
        return 0
    kept, dropped = [], 0
    for line in path.read_text().splitlines():
        try:
            old = datetime.fromisoformat(json.loads(line)["ts"]) < cutoff
        except (ValueError, KeyError, TypeError):
            old = True
        if old:
            dropped += 1
        else:
            kept.append(line)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join(k + "\n" for k in kept))
    tmp.replace(path)
    return dropped
