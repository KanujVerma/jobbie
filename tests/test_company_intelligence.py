from datetime import date, timedelta

import pytest

from src.company_intelligence import cached_research, save_research

DAY = date(2026, 12, 2)


def fact(topic, **kwargs):
    return {"topic": topic, "summary": "Verified example", "source_url": "https://example.com/careers",
            "checked_on": DAY.isoformat(), "confidence": "employer_reported", **kwargs}


def test_scope_expiry_refresh_and_duplicate_import():
    state = {}
    document = {"company": "Acme", "facts": [fact("product"), fact("interview_format", job_id="A")]}
    assert save_research(state, "Acme", "A", document, today=DAY)
    assert not save_research(state, "Acme", "A", document, today=DAY)
    assert len(cached_research(state, "Acme", "B", today=DAY)) == 1
    assert len(cached_research(state, "Acme", "A", today=DAY + timedelta(days=59))) == 2
    assert not cached_research(state, "Acme", "A", today=DAY + timedelta(days=60))
    document["facts"][0]["summary"] = "New product"
    assert save_research(state, "Acme", "A", document, today=DAY)
    assert cached_research(state, "Acme", "B", today=DAY)[0]["summary"] == "New product"


def test_mismatched_or_stale_evidence_cannot_partially_update_cache():
    state = {}
    for bad in (fact("team_size", job_id="another"), fact("funding", checked_on="2025-01-01")):
        with pytest.raises(ValueError):
            save_research(state, "Acme", "A", {"company": "Acme", "facts": [fact("product"), bad]}, today=DAY)
    assert state == {}


def test_alert_distinguishes_role_specific_interview_from_anecdote(monkeypatch):
    from src.notifier import Notifier
    from tests.test_notifier_throttle import make_job
    job = make_job()
    notifier = Notifier("https://example.com/hook")
    captured = []
    monkeypatch.setattr(notifier, "_send_embed", lambda embed, **kw: captured.append(embed) or True)
    notes = [fact("interview_format", summary="General process"),
             fact("interview_format", job_id=job.id, summary="Pair programming"),
             fact("candidate_experience", confidence="anecdotal", summary="Unverified account")]
    assert notifier.send_job_alert(job, research=notes)
    assert {"name": "Interview format for this role", "value": "Pair programming",
            "inline": False} in captured[0]["fields"]
    assert "Unverified account" not in str(captured[0])
