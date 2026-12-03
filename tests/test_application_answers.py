import json
from unittest.mock import Mock

import pytest

from src.application_answers import prepare_answers, validate_application_profile
from src.screening_providers import REASONING_MODEL, Screeners, ScreeningConfig


def question(label, kind="multi_value_single_select"):
    return {"label": label, "required": True, "fields": [{
        "type": kind, "values": [{"label": "Yes"}, {"label": "No"}],
    }]}


def test_answers_follow_specific_profile_facts():
    profile = {"facts": {"skills": ["Python"]}, "application": {"us_work_authorized": True}}
    questions = [question(label) for label in (
        "Are you authorized to work in the U.S.?", "Will you now or in the future require sponsorship for employment visa status?",
        "Can you code in Python?", "Can you code in Perl?", "Can you code in Python for 5 years?",
        "Are you willing to relocate if required?", "Can you code in Python and Perl?",
    )]
    rows = prepare_answers(questions, profile)
    assert [r.get("answer") for r in rows] == ["Yes", None, "Yes", None, None, None, None]
    assert all(r["status"] == "needs_owner" for r in rows if "answer" not in r)
    profile["application"]["requires_sponsorship"] = False
    assert prepare_answers(questions, profile)[1]["answer"] == "No"


def test_answer_text_is_verbatim_with_minimal_model_input(monkeypatch):
    screener = Screeners()
    response = {"model": REASONING_MODEL, "status": "completed", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": '{"1":[0]}'},
    ]}]}
    post = Mock(return_value=("ok", response))
    monkeypatch.setattr(screener, "_post", post)
    settings = ScreeningConfig(openai_token="fake")
    profile = {"facts": {}, "application": {"email": "private@example.com", "statements": ["I built a compiler."]}}
    rows = prepare_answers([question("Email", "input_text"), question("Describe a project", "textarea")], profile,
                           draft=lambda qs, ss: screener.select_answer_evidence(qs, ss, settings))
    payload = post.call_args.args[2]
    assert "private@example.com" not in json.dumps(payload)
    assert payload["model"] == REASONING_MODEL and payload["store"] is False
    assert rows[0]["answer"] == "private@example.com"
    assert rows[1]["answer"] == "I built a compiler." and rows[1]["status"] == "draft_for_review"
    for result in ({"1": [True]}, {"1": [1]}, {"1": [0, 0]}, {"2": [0]}):
        with pytest.raises(ValueError):
            prepare_answers([question("Email", "input_text"), question("Describe a project", "textarea")],
                            profile, draft=lambda qs, ss: result)
    response["model"] = "another-model"
    with pytest.raises(ValueError):
        screener.select_answer_evidence({"1": "Describe a project"}, ["I built a compiler."], settings)


def test_profile_flags_are_not_inferred_from_strings():
    with pytest.raises(ValueError):
        validate_application_profile({"us_work_authorized": "no"})
