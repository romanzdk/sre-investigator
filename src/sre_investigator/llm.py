"""Model interface. Implementations return raw dicts; the workflow validates them with Pydantic."""

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from typing import Any, Literal, Protocol

from sre_investigator.models import ModelView

Phase = Literal["decide", "synthesize"]


class ModelOutputError(Exception):
    def __init__(
        self, message: str, *, cost: float | None = None, usage: dict[str, int] | None = None
    ) -> None:
        super().__init__(message)
        self.cost = cost
        self.usage = usage


@dataclass(frozen=True)
class Reply:
    """One model answer with the usage and cost of exactly that call (no shared mutable state)."""

    output: dict[str, Any]
    usage: dict[str, int] | None = None
    cost: float | None = None


class Model(Protocol):
    name: str

    def worst_case_cost(self, view: ModelView, max_output_tokens: int, phase: Phase) -> float: ...

    def decide(self, view: ModelView, max_output_tokens: int) -> Reply: ...
    def synthesize(self, view: ModelView, max_output_tokens: int) -> Reply: ...
    def close(self) -> None: ...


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

    def __init__(
        self,
        script: dict[str, Any],
        *,
        on_request: Callable[[dict[str, Any]], None] | None = None,
        cost_per_call: float | None = None,
        worst_cost: float = 0.0,
        usage_per_call: dict[str, int] | None = None,
    ) -> None:
        self._decisions: list[Any] = list(script.get("decisions", []))
        self._synthesis: list[Any] = list(script.get("synthesis", []))
        self._on_request = on_request
        self._cost = cost_per_call
        self._worst = worst_cost
        self._usage = usage_per_call
        self.requests: list[ModelView] = []

    def worst_case_cost(self, view: ModelView, max_output_tokens: int, phase: Phase) -> float:
        return self._worst

    def close(self) -> None:
        pass

    def _record(self, view: ModelView) -> None:
        self.requests.append(view)
        if self._on_request:
            self._on_request(view.model_dump())

    def _reply(self, output: dict[str, Any]) -> Reply:
        return Reply(output, self._usage, self._cost)

    def _next_decision(self) -> Any:
        return self._decisions.pop(0) if self._decisions else {"kind": "finish"}

    def _play(self, entry: Any, view: ModelView) -> dict[str, Any]:
        if isinstance(entry, dict) and "sleep" in entry:
            time.sleep(float(entry["sleep"]))
            entry = {k: v for k, v in entry.items() if k != "sleep"}
        resolved: dict[str, Any] = _resolve(entry, [e["evidence_id"] for e in view.evidence])
        return resolved

    def decide(self, view: ModelView, max_output_tokens: int) -> Reply:
        self._record(view)
        return self._reply(self._play(self._next_decision(), view))

    def synthesize(self, view: ModelView, max_output_tokens: int) -> Reply:
        self._record(view)
        if not self._synthesis:
            raise ModelOutputError("script has no synthesis entry")
        return self._reply(self._play(self._synthesis.pop(0), view))
