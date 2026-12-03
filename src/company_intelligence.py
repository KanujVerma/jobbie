"""Dated research for a company or one exact opening, held in the private ledger."""
from datetime import date, datetime, timedelta, timezone

from src.adapters.public_board import public_https_url


TOPICS = {"product", "funding", "team_size", "investors", "compensation", "equity",
          "interview_format", "interview_difficulty", "candidate_experience", "interview_preparation"}
CONFIDENCE = {"employer_reported", "independently_reported", "anecdotal"}


def _recent(value, today):
    try:
        age = today - date.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return timedelta(0) <= age < timedelta(days=60)


def cached_research(state, company, job_id, *, today=None):
    today = today or datetime.now(timezone.utc).date()
    by_company = state.get("company_intelligence")
    entries = by_company.get(company) if isinstance(by_company, dict) else None
    if not isinstance(entries, list):
        return []
    return [row for row in entries if isinstance(row, dict)
            and row.get("job_id") in (None, job_id)
            and isinstance(row.get("summary"), str)
            and isinstance(row.get("topic"), str) and row["topic"] in TOPICS
            and _recent(row.get("checked_on"), today)]


def save_research(state, company, job_id, document, *, today=None):
    today = today or datetime.now(timezone.utc).date()
    if not isinstance(document, dict) or document.get("company") != company:
        raise ValueError("Research must identify the retained job's company.")
    rows = document.get("facts")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise ValueError("Supply between 1 and 32 sourced facts.")
    entries = state.get("company_intelligence", {}).get(company, [])
    merged = {(r.get("job_id"), r["topic"]): r for r in entries if _recent(r["checked_on"], today)}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Expected a research fact.")
        key = (row.get("job_id"), row.get("topic"))
        if key[0] not in (None, job_id) or key[1] not in TOPICS:
            raise ValueError("Unknown topic or mismatched job ID.")
        source = public_https_url(row.get("source_url"))
        confidence = row.get("confidence")
        allowed = {"inferred"} if key[1] == "interview_preparation" else CONFIDENCE
        if not source or not isinstance(confidence, str) or confidence not in allowed:
            raise ValueError("Each fact needs a public source and a confidence label.")
        summary = row.get("summary")
        if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 500:
            raise ValueError("Use a short factual summary.")
        if not _recent(row.get("checked_on"), today):
            raise ValueError("The research check must be within the past 60 days.")
        as_of = date.fromisoformat(row["as_of"]) if row.get("as_of") else None
        if as_of and as_of > date.fromisoformat(row["checked_on"]):
            raise ValueError("The source date is later than its verification date.")
        if key in merged and merged[key]["checked_on"] > row["checked_on"]:
            raise ValueError("Newer research already exists for this topic.")
        merged[key] = {"job_id": key[0], "topic": key[1], "summary": summary.strip(),
                       "source_url": source, "as_of": as_of.isoformat() if as_of else None,
                       "checked_on": row["checked_on"], "confidence": confidence}
    updated = list(merged.values())
    if entries == updated:
        return False
    state.setdefault("company_intelligence", {})[company] = updated
    return True
