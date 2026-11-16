import json

import httpx
import pytest

from sre_investigator.llm import ModelOutputError
from sre_investigator.models import ModelView
from sre_investigator.openrouter import API_URL, OpenRouterModel

KEY = "sk-or-v1-TESTKEY000000000000000000"


def view(phase="decide"):
    return ModelView(
        investigation_id="r1",
        phase=phase,
        task="t",
        scope={"project_id": 101},
        evidence=[{"evidence_id": "ev-1", "content": "ERROR boom"}],
        failed_checks=[],
        budget={},
        prompt_version="p",
    )


def reply(content, finish="stop", usage=None, status=200):
    def handler(request):
        handler.requests.append(request)
        if status != 200:
            return httpx.Response(
                status, json={"error": {"code": status, "message": "upstream said sk-or-v1-LEAK"}}
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": content}}],
                "usage": usage or {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.0004},
            },
        )

    handler.requests = []
    return handler


def model(handler, **kw):
    return OpenRouterModel(
        KEY,
        "anthropic/claude-sonnet-5.5",
        transport=httpx.MockTransport(handler),
        price_in_per_mtok=2,
        price_out_per_mtok=10,
        **kw,
    )


def test_decide_sends_strict_schema_and_privacy_routing():
    h = reply(
        json.dumps(
            {
                "kind": "check",
                "tool": "get_runbook",
                "args": {
                    "project_id": None,
                    "pipeline_id": None,
                    "job_id": None,
                    "before": None,
                    "after": None,
                    "service": "orders-etl",
                    "query": None,
                    "symptom": "timeout",
                },
                "observations": [],
                "hypotheses": [],
                "missing": [],
            }
        )
    )
    out = model(h).decide(view(), 1000)
    assert out["args"] == {"service": "orders-etl", "symptom": "timeout"}
    req = h.requests[0]
    assert str(req.url) == API_URL
    assert req.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(req.content)
    assert body["model"] == "anthropic/claude-sonnet-5.5" and body["max_tokens"] == 1000
    assert body["provider"]["zdr"] is True and body["provider"]["data_collection"] == "deny"
    assert body["provider"]["require_parameters"] is True
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["messages"][0]["role"] == "system" and "untrusted" in body["messages"][0]["content"]
    assert KEY not in req.content.decode()


def test_usage_and_cost_are_reported():
    m = model(
        reply(
            json.dumps(
                {
                    "kind": "finish",
                    "tool": None,
                    "args": {},
                    "observations": [],
                    "hypotheses": [],
                    "missing": [],
                }
            )
        )
    )
    m.decide(view(), 1000)
    assert m.last_usage == {"input_tokens": 100, "output_tokens": 20}
    assert m.last_cost == pytest.approx(0.0004)


def test_outbound_body_is_captured_before_sending():
    seen = []
    m = model(reply("{}"), on_request=seen.append)
    m.decide(view(), 1000)
    assert seen and seen[0]["messages"][1]["content"].startswith("{")


def test_http_error_does_not_echo_provider_text():
    with pytest.raises(ModelOutputError) as e:
        model(reply("", status=502)).decide(view(), 1000)
    assert "502" in str(e.value) and "LEAK" not in str(e.value)


@pytest.mark.parametrize("finish", ["length", "content_filter", "error"])
def test_unfinished_output_is_an_error(finish):
    with pytest.raises(ModelOutputError, match=finish):
        model(reply("{}", finish=finish)).decide(view(), 1000)


def test_non_json_output_becomes_invalid_output_for_repair():
    out = model(reply("I think the cause is X")).decide(view(), 1000)
    assert set(out) == {"invalid_output"}


def test_redirects_are_not_followed():
    def handler(request):
        return httpx.Response(302, headers={"location": "https://evil.invalid/steal"})

    with pytest.raises(ModelOutputError, match="302"):
        model(handler).decide(view(), 1000)


def test_worst_case_cost_covers_input_and_full_output():
    m = model(reply("{}"))
    worst = m.worst_case_cost(view(), 4000)
    assert worst >= 4000 * 10 / 1e6
    assert worst < 4000 * 10 / 1e6 + 0.05


def test_missing_key_is_refused():
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        OpenRouterModel("", "anthropic/claude-sonnet-5.5", price_in_per_mtok=2, price_out_per_mtok=10)
