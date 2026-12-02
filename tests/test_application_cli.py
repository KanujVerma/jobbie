from types import SimpleNamespace

import pytest

from src.application_cli import annotate, matches_search, opportunities


def test_owner_feedback_survives_queue_cleanup_and_retries():
    state = {"review_queue": {"one": {"company": "Acme", "title": "Engineer", "raw_text": "omit"}}}
    assert annotate(state, "feedback", "one", "More customer contact")
    assert not annotate(state, "feedback", "one", "More customer contact")
    assert annotate(state, "skip", "one")
    state["review_queue"].clear()
    assert not annotate(state, "skip", "one")
    assert opportunities(state)["one"] == {"company": "Acme", "title": "Engineer"}
    assert state["owner_actions"]["one"]["feedback"] == ["More customer contact"]
    with pytest.raises(ValueError, match="Unknown job ID"):
        annotate(state, "feedback", "missing", "Ignored")


def test_posting_filter_does_not_treat_discovery_as_publication():
    from datetime import date
    args = SimpleNamespace(company=None, role=None, location=None, fit=None, posted_since=date(2026, 12, 1))
    row = {"url": "https://example.com/job", "last_seen": "2026-12-02"}
    assert not matches_search(row, args, {})
    row["source_posted_date"] = "2026-12-01"
    assert matches_search(row, args, {})
