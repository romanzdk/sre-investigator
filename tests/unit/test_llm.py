import pytest

from sre_investigator.llm import ModelOutputError, ScriptedModel, load_prompt, prompt_version
from sre_investigator.models import ModelView


def view(n_evidence=2):
    return ModelView(
        investigation_id="r1",
        phase="decide",
        task="t",
        scope={},
        evidence=[{"evidence_id": f"ev-r1-{i:02d}"} for i in range(1, n_evidence + 1)],
        failed_checks=[],
        budget={},
        prompt_version="x",
    )


def test_placeholders_resolve_to_evidence_ids_in_view():
    m = ScriptedModel(
        {
            "decisions": [
                {
                    "kind": "finish",
                    "observations": [{"statement": "s", "evidence_ids": ["#2", "#9", "ev-foreign"]}],
                }
            ]
        }
    )
    out = m.decide(view(), 100).output
    assert out["observations"][0]["evidence_ids"] == ["ev-r1-02", "#9", "ev-foreign"]


def test_every_request_is_recorded():
    m = ScriptedModel({"decisions": [], "synthesis": [{"summary": "x"}]})
    m.decide(view(), 100)
    m.synthesize(view(), 100)
    assert [r.phase for r in m.requests] == ["decide", "decide"]
    assert len(m.requests) == 2


def test_exhausted_script_finishes():
    assert ScriptedModel({})._next_decision() == {"kind": "finish"}


def test_missing_synthesis_is_an_error():
    with pytest.raises(ModelOutputError):
        ScriptedModel({}).synthesize(view(), 100)


def test_prompt_is_versioned_and_says_data_is_untrusted():
    assert len(prompt_version()) == 12
    assert "untrusted" in load_prompt().lower()


def test_sleep_key_is_removed_after_waiting():
    m = ScriptedModel({"decisions": [{"sleep": 0.01, "kind": "finish"}]})
    assert m.decide(view(), 100).output == {"kind": "finish"}


def test_prompt_describes_the_action_shape_the_schema_requires():
    assert '"action"' in load_prompt()
