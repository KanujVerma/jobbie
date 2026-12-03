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


def test_prepare_requires_current_matching_employer_id_and_official_link():
    from src.application_cli import ApplicationUnavailable, prepare_application
    from src.config import Config
    from src.models import Job
    from datetime import datetime, timezone
    from dataclasses import replace

    url = "https://jobs.ashbyhq.com/Acme/abc/application"
    job = Job(id="abc", company="Acme", title="Engineer", url=url, location="Chicago",
              department=None, category=None, source_platform="ashby", posted_at=None,
              detected_at=datetime.now(timezone.utc), raw_text="Open opportunity",
              role_type="unknown", priority="normal", matched_keywords=())
    source = {"name": "Acme", "adapter": "ashby", "config": {
        "board_name": "Acme", "board_url": "https://jobs.ashbyhq.com/Acme",
        "employer_careers_url": "https://example.com/careers"}}
    config = Config({}, {}, [source])
    state = {"review_queue": {"abc": {"company": "Acme", "url": url.removesuffix("/application")}}}
    latest = [job]

    class Board:
        requires_browser = False

        def __init__(self, *args):
            pass

        def fetch(self):
            yield from latest

    def prepare():
        return prepare_application(state, "abc", config, None, {"ashby": Board})

    assert prepare()["application_url"] == url
    assert "Autofill from resume" in prepare()["autofill"]
    assert "owner_actions" not in state
    from unittest.mock import Mock
    details = replace(job, raw_text="Full employer requirements", description_complete=True)
    Board.enrich_for_screening = Mock(return_value=details)
    assert prepare()["description"] == details.raw_text
    Board.enrich_for_screening.assert_called_once_with(job)
    Board.enrich_for_screening.return_value = None
    assert "listing summary" in prepare()["description_status"]
    Board.enrich_for_screening.return_value = replace(details, id="other")
    with pytest.raises(ApplicationUnavailable, match="detail does not match"):
        prepare()
    Board.enrich_for_screening.reset_mock()
    for mismatch in [[], [replace(job, id="other")], [replace(job, url="https://example.org/elsewhere")]]:
        latest[:] = mismatch
        with pytest.raises(ApplicationUnavailable):
            prepare()


def test_submission_is_owner_recorded_and_idempotent():
    state = {"review_queue": {"one": {"title": "Engineer", "url": "https://example.org/job/one"}}}
    assert annotate(state, "apply", "one")
    first = state["owner_actions"]["one"]["submission_recorded_at"]
    assert not annotate(state, "apply", "one")
    assert state["owner_actions"]["one"]["submission_recorded_at"] == first


def test_rank_feedback_changes_similar_jobs_and_can_be_reversed():
    from src.application_cli import preference_matches
    state = {"review_queue": {"one": {"company": "Acme", "title": "Engineer"}}}
    new_job = {"company": "ACME", "title": "Senior Engineer"}
    assert annotate(state, "feedback", "one", "Love their work", preference=("prefer", "company"))
    assert preference_matches(state, new_job) == {"company": "prefer"}
    assert not annotate(state, "feedback", "one", "Love their work", preference=("prefer", "company"))
    assert annotate(state, "feedback", "one", "Changed my mind", preference=("avoid", "company"))
    assert preference_matches(state, new_job) == {"company": "avoid"}
    assert annotate(state, "feedback", "one", "No preference now", preference=("clear", "company"))
    assert preference_matches(state, new_job) == {}
    assert not state["owner_actions"]["one"].get("skipped")
