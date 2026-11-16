"""OpenRouter chat-completions adapter (stage B). The API key comes only from the caller; it never
enters prompts, evidence, traces or reports."""

import json
from collections.abc import Callable
from typing import Any

import httpx

from sre_investigator.config import ALL_TOOLS
from sre_investigator.llm import ModelOutputError, load_prompt
from sre_investigator.models import ModelView

API_URL = "https://openrouter.ai/api/v1/chat/completions"
CHARS_PER_TOKEN_LOW = 2.5

ARG_NAMES = ("project_id", "pipeline_id", "job_id", "before", "after", "service", "query", "symptom")
INT_ARGS = {"project_id", "pipeline_id", "job_id"}


def _nullable(type_: str) -> dict[str, Any]:
    return {"anyOf": [{"type": type_}, {"type": "null"}]}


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

DECISION_SCHEMA = _obj(
    {
        "kind": {"type": "string", "enum": ["check", "finish"]},
        "tool": {"anyOf": [{"type": "string", "enum": list(ALL_TOOLS)}, {"type": "null"}]},
        "args": _obj({a: _nullable("integer" if a in INT_ARGS else "string") for a in ARG_NAMES}),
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


def _decision(raw: dict[str, Any]) -> dict[str, Any]:
    args = raw.get("args")
    if isinstance(args, dict):
        raw = raw | {"args": {k: v for k, v in args.items() if v is not None}}
    if raw.get("kind") == "finish":
        raw = {k: v for k, v in raw.items() if k not in ("tool", "args")}
    return raw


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
            headers={"Authorization": f"Bearer {api_key}"},
        )
        self.last_usage: dict[str, int] | None = None
        self.last_cost: float | None = None

    def worst_case_cost(self, view: ModelView, max_output_tokens: int) -> float:
        chars = len(load_prompt()) + len(view.model_dump_json()) + len(json.dumps(REPORT_SCHEMA))
        return (chars / CHARS_PER_TOKEN_LOW * self._price_in + max_output_tokens * self._price_out) / 1e6

    def decide(self, view: ModelView, max_output_tokens: int) -> dict[str, Any]:
        out = self.complete_json(
            load_prompt(), view.model_dump_json(), "decision", DECISION_SCHEMA, max_output_tokens
        )
        return _decision(out)

    def synthesize(self, view: ModelView, max_output_tokens: int) -> dict[str, Any]:
        return self.complete_json(
            load_prompt(), view.model_dump_json(), "report", REPORT_SCHEMA, max_output_tokens
        )

    def complete_json(
        self, system: str, user: str, schema_name: str, schema: dict[str, Any], max_output_tokens: int
    ) -> dict[str, Any]:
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
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError):
            raise ModelOutputError("provider response has an unexpected shape") from None
        self.last_usage = {
            "input_tokens": int(usage.get("prompt_tokens", 0)),
            "output_tokens": int(usage.get("completion_tokens", 0)),
        }
        cost = usage.get("cost")
        self.last_cost = float(cost) if isinstance(cost, int | float) else None
        finish = choice.get("finish_reason")
        if finish != "stop":
            raise ModelOutputError(f"finish_reason {finish}")
        content = (choice.get("message") or {}).get("content") or ""
        try:
            parsed = json.loads(content)
        except ValueError:
            return {"invalid_output": "not valid JSON"}
        return parsed if isinstance(parsed, dict) else {"invalid_output": "not a JSON object"}
