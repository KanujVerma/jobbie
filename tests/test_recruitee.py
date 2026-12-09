import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from src.adapters import ADAPTER_REGISTRY
from src.adapters.public_board import PublicBoardError
from src.freshness import assess_freshness, observe_scan
from src.http import HTTPClient


CONFIG = {
    "board_slug": "example",
    "employer_careers_url": "https://example.org/careers",
}


def posting(**overrides):
    return {
        "id": 12,
        "slug": "software-engineer",
        "title": "Software Engineer",
        "status": "published",
        "careers_url": "https://example.recruitee.com/o/software-engineer",
        "employment_type_code": "fulltime_permanent",
        "published_at": "2026-12-08 12:20:02 UTC",
        "updated_at": "2026-12-08 14:04:00 UTC",
        "description": "<p>Build software.</p>",
        "requirements": "<p>Bachelor's degree.</p>",
        "locations": [{"city": "Austin", "state": "Texas", "country": "United States"}],
        **overrides,
    }


def scan(rows, **pagination):
    root = ET.Element("offers", pagination)
    for row in rows:
        offer = ET.SubElement(root, "offer")
        for key, value in row.items():
            field = ET.SubElement(offer, key)
            if key == "locations":
                for location in value:
                    element = ET.SubElement(field, "location")
                    for name, content in location.items():
                        ET.SubElement(element, name).text = content
            elif value is not None:
                field.text = str(value)
    adapter = ADAPTER_REGISTRY["recruitee"]("Example", CONFIG, Mock(spec=HTTPClient))
    response = adapter.http.get.return_value
    response.status_code = 200
    response.headers = {}
    response.iter_content.return_value = [ET.tostring(root, encoding="utf-8")]
    return adapter


def test_recruitee_uses_the_published_board_and_complete_requirements():
    adapter = scan([posting()])
    job, = list(adapter.fetch())

    assert adapter.complete_scan_evidence
    assert job.url == "https://example.recruitee.com/o/software-engineer"
    assert job.source_job_id == "12"
    assert job.location == "Austin, Texas, United States"
    assert job.employment_type == "full_time"
    assert job.description_complete
    assert "bachelor's degree" in job.raw_text.lower()
    assert job.posted_at.isoformat() == "2026-12-08T12:20:02+00:00"
    assert job.posted_at_kind == "last_published"
    adapter.http.get.assert_called_once_with(
        "https://example.recruitee.com/api/feeds/offers.xml", params={}, allow_redirects=False, stream=True,
    )


@pytest.mark.parametrize("row", [
    posting(status="draft"),
    posting(careers_url="https://other.recruitee.com/o/software-engineer"),
    posting(careers_url="https://example.recruitee.com/o/another-job"),
])
def test_invalid_offer_fails_the_scan(row):
    adapter = scan([posting(), row])
    with pytest.raises(PublicBoardError):
        list(adapter.fetch())
    assert not adapter.complete_scan_evidence


def test_duplicate_or_paginated_response_cannot_complete_a_baseline():
    for adapter in (scan([posting(), posting()]), scan([posting()], next="page-2")):
        with pytest.raises(PublicBoardError):
            list(adapter.fetch())
        assert not adapter.complete_scan_evidence


def test_missing_requirements_and_publication_time_stay_unknown():
    adapter = scan([posting(requirements=None, published_at=None)])
    job, = list(adapter.fetch())
    assert adapter.complete_scan_evidence
    assert not job.description_complete
    assert job.posted_at is None
    assert job.posted_at_kind == "unknown"


def test_config_cannot_change_the_api_endpoint():
    validate = ADAPTER_REGISTRY["recruitee"].validate_source_config
    validate(CONFIG)
    with pytest.raises(ValueError):
        validate({**CONFIG, "api_url": "https://example.org/jobs"})
    with pytest.raises(ValueError):
        validate({**CONFIG, "board_slug": "example.recruitee.com"})



def test_recruitee_accepts_the_exact_employer_host_in_the_offer_url():
    adapter = scan([posting(careers_url="https://example.org/o/software-engineer")])
    job, = list(adapter.fetch())
    assert job.url == "https://example.recruitee.com/o/software-engineer"
    assert adapter.complete_scan_evidence



def test_recruitee_rejects_xml_dtd_even_on_a_healthy_http_response():
    adapter = scan([])
    adapter.http.get.return_value.iter_content.return_value = [
        b'<!DOCTYPE offers [<!ENTITY supplied "unexpected">]><offers>&supplied;</offers>'
    ]
    with pytest.raises(PublicBoardError):
        list(adapter.fetch())
    assert not adapter.complete_scan_evidence



@pytest.mark.parametrize(("offset", "fresh"), [
    (timedelta(days=-2), False),
    (timedelta(minutes=5), False),
    (timedelta(minutes=-3), True),
])
def test_recruitee_publication_time_constrains_observed_freshness(offset, fresh):
    state = {}
    now = datetime(2026, 12, 8, 12, 30, tzinfo=timezone.utc)
    prior = now - timedelta(minutes=15)
    baseline = scan([])
    observe_scan(state, "Example", list(baseline.fetch()), prior, prior,
                 complete=baseline.complete_scan_evidence)

    adapter = scan([posting(published_at=(now + offset).isoformat())])
    jobs = list(adapter.fetch())
    observe_scan(state, "Example", jobs, now, now,
                 complete=adapter.complete_scan_evidence)
    decision = assess_freshness(state, jobs[0], now)
    assert decision.fresh is fresh
    if fresh:
        assert decision.basis == "observed"



@pytest.mark.parametrize("with_offer", [False, True])
def test_recruitee_rejects_error_text_in_an_offers_envelope(with_offer):
    adapter = scan([posting()] if with_offer else [])
    response = adapter.http.get.return_value
    xml, = response.iter_content.return_value
    response.iter_content.return_value = [
        xml.replace(b"</offers>", b"Listing service unavailable</offers>")
        if with_offer else b"<offers>Listing service unavailable</offers>"
    ]
    with pytest.raises(PublicBoardError):
        list(adapter.fetch())
    assert not adapter.complete_scan_evidence


def test_recruitee_slug_change_cannot_make_a_previous_offer_fresh():
    state = {}
    start = datetime(2026, 12, 8, 12, 30, tzinfo=timezone.utc)
    baseline = scan([])
    observe_scan(state, "Example", list(baseline.fetch()), start, start,
                 complete=baseline.complete_scan_evidence)

    original = scan([posting(title="Outside the search scope", published_at=None)])
    first_observed = start + timedelta(minutes=15)
    observe_scan(state, "Example", list(original.fetch()), first_observed, first_observed,
                 complete=original.complete_scan_evidence)

    previous = start + timedelta(days=2)
    observe_scan(state, "Example", list(original.fetch()), previous, previous,
                 complete=original.complete_scan_evidence)
    state = json.loads(json.dumps(state))

    edited = scan([
        posting(slug="software-engineer-updated", published_at=None,
                careers_url="https://example.recruitee.com/o/software-engineer-updated"),
        posting(id=13, slug="new-software-engineer", published_at=None,
                careers_url="https://example.recruitee.com/o/new-software-engineer"),
    ])
    current = previous + timedelta(minutes=15)
    jobs = list(edited.fetch())
    observe_scan(state, "Example", jobs, current, current, complete=edited.complete_scan_evidence)
    updated, new = jobs
    assert not assess_freshness(state, updated, current).fresh
    assert assess_freshness(state, new, current).basis == "observed"



def test_recruitee_reused_slug_cannot_inherit_another_offers_freshness():
    state = {}
    start = datetime(2026, 12, 8, 12, 30, tzinfo=timezone.utc)
    empty = scan([])
    observe_scan(state, "Example", list(empty.fetch()), start, start,
                 complete=empty.complete_scan_evidence)

    original = scan([
        posting(title="Talent pool", published_at=(start - timedelta(days=2)).isoformat()),
        posting(id=13, title="Talent pool", slug="reused", published_at=None,
                careers_url="https://example.recruitee.com/o/reused"),
    ])
    first = start + timedelta(minutes=15)
    observe_scan(state, "Example", list(original.fetch()), first, first,
                 complete=original.complete_scan_evidence)

    edited = scan([
        posting(slug="reused", published_at=None, careers_url="https://example.recruitee.com/o/reused"),
        posting(id=14, slug="new", published_at=None, careers_url="https://example.recruitee.com/o/new"),
    ])
    now = first + timedelta(minutes=15)
    jobs = list(edited.fetch())
    observe_scan(state, "Example", jobs, now, now, complete=edited.complete_scan_evidence)
    reused, new = jobs
    assert not assess_freshness(state, reused, now).fresh
    assert not assess_freshness(state, SimpleNamespace(url=reused.url), now).fresh
    assert assess_freshness(state, new, now).basis == "observed"
