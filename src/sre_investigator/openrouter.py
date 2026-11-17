"""OpenRouter chat-completions adapter (stage B). The API key comes only from the caller; it never
enters prompts, evidence, traces or reports."""

import json
from collections.abc import Callable, Iterable
from typing import Any

import httpx

from sre_investigator.llm import ModelOutputError, Phase, Reply, load_prompt
from sre_investigator.models import ModelView
from sre_investigator.tools import METRICS

API_URL = "https://openrouter.ai/api/v1/chat/completions"

TOOL_ARG_TYPES: dict[str, dict[str, Any]] = {
    "get_pipeline_context": {"project_id": "integer", "pipeline_id": "integer"},
    "get_job_log_excerpt": {"project_id": "integer", "job_id": "integer"},
    "get_changes": {"project_id": "integer", "before": "string", "after": "string"},
    "search_past_incidents": {"service": "string", "query": "string"},
    "get_runbook": {"service": "string", "symptom": "string"},
    "get_pod_status": {"pod": "string"},
    "get_pod_events": {"pod": "string"},
    "get_previous_logs": {"pod": "string", "container": "string"},
    "get_metric": {"pod": "string", "name": {"type": "string", "enum": list(METRICS)}},
    "get_rollout": {"workload": "string"},
}
TEXT_LIMITS = {"summary": 1500, "next_step": 800, "statement": 500}


def _obj(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


_STRINGS = {"type": "array", "items": {"type": "string"}}
_OBSERVATION = _obj({"statement": {"type": "string"}, "evidence_ids": _STRINGS})
_HYPOTHESIS = _obj({"statement": {"type": "string"}, "supporting": _STRINGS, "contradicting": _STRINGS})


def decision_schema(tools: Iterable[str]) -> dict[str, Any]:
    """Only the run's allowed tools: one schema with every tool compiles to a grammar the provider refuses."""
    actions = [_obj({"kind": {"type": "string", "enum": ["finish"]}})] + [
        _obj(
            {
                "kind": {"type": "string", "enum": ["check"]},
                "tool": {"type": "string", "enum": [tool]},
                "args": _obj(
                    {n: t if isinstance(t, dict) else {"type": t} for n, t in TOOL_ARG_TYPES[tool].items()}
                ),
            }
        )
        for tool in sorted(tools)
        if tool in TOOL_ARG_TYPES
    ]
    return _obj(
        {
            "action": {"anyOf": actions},
            "observations": {"type": "array", "items": _OBSERVATION},
            "hypotheses": {"type": "array", "items": _HYPOTHESIS},
            "missing": _STRINGS,
        }
    )


REPORT_SCHEMA = _obj(
    {
        "summary": {"type": "string"},
        "conclusion": {
            "type": "string",
            "enum": ["supported_cause", "suspected_cause", "inconclusive", "not_evaluated"],
        },
        "observations": {"type": "array", "items": _OBSERVATION},
        "hypotheses": {"type": "array", "items": _HYPOTHESIS},
        "missing_evidence": _STRINGS,
        "next_step": {"type": "string"},
    }
)


def _view_schema(view: ModelView) -> dict[str, Any]:
    return decision_schema(view.scope.get("tools") or {})


def _decision(raw: dict[str, Any]) -> dict[str, Any]:
    action = raw.get("action")
    if not isinstance(action, dict):
        return raw
    return {k: v for k, v in raw.items() if k != "action"} | action


def _trim(value: Any, key: str = "") -> Any:
    """Cut over-long text instead of rejecting the whole answer (strict schemas cannot carry maxLength)."""
    if isinstance(value, str) and key in TEXT_LIMITS:
        return value[: TEXT_LIMITS[key]]
    if isinstance(value, list):
        return [_trim(v, key) for v in value]
    if isinstance(value, dict):
        return {k: _trim(v, k) for k, v in value.items()}
    return value


class OpenRouterModel:
    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        price_in_per_mtok: float,
        price_out_per_mtok: float,
        reasoning_effort: str = "medium",
        timeout_s: float = 120,
        transport: httpx.BaseTransport | None = None,
        on_request: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("OPENROUTER_API_KEY is not set")
        self.name = f"openrouter:{model}"
        self._model = model
        self._price_in = price_in_per_mtok
        self._price_out = price_out_per_mtok
        self._effort = reasoning_effort
        self._on_request = on_request
        self._client = httpx.Client(
            transport=transport,
            timeout=timeout_s,
            follow_redirects=False,
            trust_env=False,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    def close(self) -> None:
        self._client.close()

    def worst_case_cost(self, view: ModelView, max_output_tokens: int, phase: Phase) -> float:
        """Upper bound: no tokenizer emits more tokens than UTF-8 bytes; output is capped by max_tokens."""
        schema = REPORT_SCHEMA if phase == "synthesize" else _view_schema(view)
        sent = load_prompt() + view.model_dump_json() + json.dumps(schema)
        input_tokens = len(sent.encode()) + 200
        return (input_tokens * self._price_in + max_output_tokens * self._price_out) / 1e6

    def decide(self, view: ModelView, max_output_tokens: int) -> Reply:
        reply = self.complete_json(
            load_prompt(), view.model_dump_json(), "decision", _view_schema(view), max_output_tokens
        )
        return Reply(_trim(_decision(reply.output)), reply.usage, reply.cost)

    def synthesize(self, view: ModelView, max_output_tokens: int) -> Reply:
        reply = self.complete_json(
            load_prompt(), view.model_dump_json(), "report", REPORT_SCHEMA, max_output_tokens
        )
        return Reply(_trim(reply.output), reply.usage, reply.cost)

    def complete_json(
        self, system: str, user: str, schema_name: str, schema: dict[str, Any], max_output_tokens: int
    ) -> Reply:
        body: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_output_tokens,
            "reasoning": {"effort": self._effort},
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
            "provider": {
                "zdr": True,
                "data_collection": "deny",
                "require_parameters": True,
                "max_price": {"prompt": self._price_in, "completion": self._price_out},
            },
        }
        if self._on_request:
            self._on_request(body)
        try:
            response = self._client.post(API_URL, json=body)
        except httpx.HTTPError as exc:
            raise ModelOutputError(f"provider request failed ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise ModelOutputError(f"provider http {response.status_code}")
        try:
            data = response.json()
            choice = data["choices"][0]
            raw_usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError):
            raise ModelOutputError("provider response has an unexpected shape") from None
        usage = {
            "input_tokens": int(raw_usage.get("prompt_tokens", 0)),
            "output_tokens": int(raw_usage.get("completion_tokens", 0)),
        }
        raw_cost = raw_usage.get("cost")
        cost = float(raw_cost) if isinstance(raw_cost, int | float) else None
        finish = choice.get("finish_reason")
        if finish != "stop":
            raise ModelOutputError(f"finish_reason {finish}", cost=cost, usage=usage)
        content = (choice.get("message") or {}).get("content") or ""
        try:
            parsed = json.loads(content)
        except ValueError:
            return Reply({"invalid_output": "not valid JSON"}, usage, cost)
        if not isinstance(parsed, dict):
            return Reply({"invalid_output": "not a JSON object"}, usage, cost)
        return Reply(parsed, usage, cost)
