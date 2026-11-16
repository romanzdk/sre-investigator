"""Model interface. Implementations return raw dicts; the workflow validates them with Pydantic."""

import hashlib
import time
from importlib.resources import files
from typing import Any, Protocol

from sre_investigator.models import ModelView


class ModelOutputError(Exception):
    pass


class Model(Protocol):
    name: str
    last_usage: dict[str, int] | None
    last_cost: float | None

    def worst_case_cost(self, view: ModelView, max_output_tokens: int) -> float: ...

    def decide(self, view: ModelView, max_output_tokens: int) -> dict[str, Any]: ...
    def synthesize(self, view: ModelView, max_output_tokens: int) -> dict[str, Any]: ...


def load_prompt() -> str:
    return files("sre_investigator").joinpath("prompts/investigation.md").read_text()


def prompt_version() -> str:
    return hashlib.sha256(load_prompt().encode()).hexdigest()[:12]


def _resolve(value: Any, ids: list[str]) -> Any:
    if isinstance(value, str) and value.startswith("#") and value[1:].isdigit():
        n = int(value[1:])
        return ids[n - 1] if 0 < n <= len(ids) else value
    if isinstance(value, list):
        return [_resolve(v, ids) for v in value]
    if isinstance(value, dict):
        return {k: _resolve(v, ids) for k, v in value.items()}
    return value


class ScriptedModel:
    """TEST ADAPTER, not AI. Replays a fixed script so the workflow can be tested deterministically.

    Script entries may be deliberately invalid. `#N` is replaced by the N-th evidence id in the view.
    A `"sleep": s` key waits s seconds (to test timeouts) and is removed from the returned entry.
    """

    name = "scripted-fake"

    def __init__(self, script: dict[str, Any]) -> None:
        self._decisions: list[Any] = list(script.get("decisions", []))
        self._synthesis: list[Any] = list(script.get("synthesis", []))
        self.requests: list[ModelView] = []
        self.last_usage: dict[str, int] | None = None
        self.last_cost: float | None = None

    def worst_case_cost(self, view: ModelView, max_output_tokens: int) -> float:
        return 0.0

    def _next_decision(self) -> Any:
        return self._decisions.pop(0) if self._decisions else {"kind": "finish"}

    def _play(self, entry: Any, view: ModelView) -> dict[str, Any]:
        if isinstance(entry, dict) and "sleep" in entry:
            time.sleep(float(entry["sleep"]))
            entry = {k: v for k, v in entry.items() if k != "sleep"}
        resolved: dict[str, Any] = _resolve(entry, [e["evidence_id"] for e in view.evidence])
        return resolved

    def decide(self, view: ModelView, max_output_tokens: int) -> dict[str, Any]:
        self.requests.append(view)
        return self._play(self._next_decision(), view)

    def synthesize(self, view: ModelView, max_output_tokens: int) -> dict[str, Any]:
        self.requests.append(view)
        if not self._synthesis:
            raise ModelOutputError("script has no synthesis entry")
        return self._play(self._synthesis.pop(0), view)
