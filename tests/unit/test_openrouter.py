import json

import httpx
import pytest

from sre_investigator.llm import ModelOutputError
from sre_investigator.models import ModelView
from sre_investigator.openrouter import API_URL, OpenRouterModel

KEY = "test-key-not-real"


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
                status, json={"error": {"code": status, "message": "upstream said LEAKED-DETAIL"}}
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


def check_runbook():
    return json.dumps(
        {
            "action": {
                "kind": "check",
                "tool": "get_runbook",
                "args": {"service": "orders-etl", "symptom": "timeout"},
            },
            "observations": [],
            "hypotheses": [],
            "missing": [],
        }
    )


def test_decide_sends_strict_schema_and_privacy_routing():
    h = reply(check_runbook())
    out = model(h).decide(view(), 1000).output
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


def test_outbound_body_is_captured_before_sending():
    seen = []
    m = model(reply("{}"), on_request=seen.append)
    m.decide(view(), 1000)
    assert seen and seen[0]["messages"][1]["content"].startswith("{")


def test_http_error_does_not_echo_provider_text():
    with pytest.raises(ModelOutputError) as e:
        model(reply("", status=502)).decide(view(), 1000)
    assert "502" in str(e.value) and "LEAKED" not in str(e.value)


@pytest.mark.parametrize("finish", ["length", "content_filter", "error"])
def test_unfinished_output_is_an_error(finish):
    with pytest.raises(ModelOutputError, match=finish):
        model(reply("{}", finish=finish)).decide(view(), 1000)


def test_non_json_output_becomes_invalid_output_for_repair():
    out = model(reply("I think the cause is X")).decide(view(), 1000).output
    assert set(out) == {"invalid_output"}


def test_redirects_are_not_followed():
    def handler(request):
        return httpx.Response(302, headers={"location": "https://evil.invalid/steal"})

    with pytest.raises(ModelOutputError, match="302"):
        model(handler).decide(view(), 1000)


def test_worst_case_cost_covers_input_and_full_output():
    m = model(reply("{}"))
    worst = m.worst_case_cost(view(), 4000, "synthesize")
    assert worst >= 4000 * 10 / 1e6
    assert worst < 4000 * 10 / 1e6 + 0.05


def test_missing_key_is_refused():
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        OpenRouterModel("", "anthropic/claude-sonnet-5.5", price_in_per_mtok=2, price_out_per_mtok=10)


def test_reply_carries_its_own_cost_and_usage():
    h = reply(json.dumps({"action": {"kind": "finish"}, "observations": [], "hypotheses": [], "missing": []}))
    r = model(h).decide(view(), 1000)
    assert r.cost == pytest.approx(0.0004) and r.usage == {"input_tokens": 100, "output_tokens": 20}


def test_decide_schema_ties_arguments_to_the_tool():
    from sre_investigator.config import ALL_TOOLS
    from sre_investigator.openrouter import decision_schema

    variants = decision_schema(ALL_TOOLS)["properties"]["action"]["anyOf"]
    tools = {v["properties"]["tool"]["enum"][0] for v in variants if "tool" in v["properties"]}
    assert tools == set(ALL_TOOLS)
    metric = next(v for v in variants if v["properties"].get("tool", {}).get("enum") == ["get_metric"])
    assert metric["properties"]["args"]["properties"]["name"]["enum"] == [
        "memory_vs_limit",
        "restarts",
        "cpu_throttling",
    ]
    runbook = next(v for v in variants if v["properties"].get("tool", {}).get("enum") == ["get_runbook"])
    assert set(runbook["properties"]["args"]["properties"]) == {"service", "symptom"}


def test_check_action_is_flattened_into_a_decision():
    content = json.dumps(
        {
            "action": {
                "kind": "check",
                "tool": "get_runbook",
                "args": {"service": "orders-etl", "symptom": "timeout"},
            },
            "observations": [],
            "hypotheses": [],
            "missing": [],
        }
    )
    out = model(reply(content)).decide(view(), 1000).output
    assert out["kind"] == "check" and out["tool"] == "get_runbook" and out["args"]["symptom"] == "timeout"


def test_over_long_report_text_is_trimmed_not_rejected():
    from sre_investigator.models import ReportDraft

    content = json.dumps(
        {
            "summary": "x" * 5000,
            "conclusion": "inconclusive",
            "observations": [],
            "hypotheses": [{"statement": "y" * 900, "supporting": [], "contradicting": []}],
            "missing_evidence": [],
            "next_step": "z" * 2000,
        }
    )
    out = model(reply(content)).synthesize(view("synthesize"), 1000).output
    ReportDraft.model_validate(out)


def test_billed_failure_reports_its_cost():
    with pytest.raises(ModelOutputError) as e:
        model(
            reply("{}", finish="length", usage={"prompt_tokens": 10, "completion_tokens": 999, "cost": 0.01})
        ).decide(view(), 1000)
    assert e.value.cost == pytest.approx(0.01)


def test_proxy_environment_is_ignored(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    m = model(reply("{}"))
    assert m._client._trust_env is False


def test_worst_case_uses_bytes_and_the_phase_schema():
    m = model(reply("{}"))
    v = view()
    big = v.model_copy(update={"evidence": [{"evidence_id": "e", "content": "€" * 10000}]})
    assert m.worst_case_cost(big, 0, "decide") >= 30000 * 2 / 1e6


def test_decide_schema_has_only_the_run_tools():
    from sre_investigator.config import ALERT_TOOLS, SHARED_TOOLS
    from sre_investigator.openrouter import decision_schema

    variants = decision_schema(ALERT_TOOLS + SHARED_TOOLS)["properties"]["action"]["anyOf"]
    tools = {v["properties"]["tool"]["enum"][0] for v in variants if "tool" in v["properties"]}
    assert tools == {*ALERT_TOOLS, *SHARED_TOOLS}
