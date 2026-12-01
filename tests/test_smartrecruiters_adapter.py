# tests/test_smartrecruiters_adapter.py
"""Tests for SmartRecruitersAdapter."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, call

import pytest
import requests

from src.adapters.smartrecruiters import SmartRecruitersAdapter
from src.http import HTTPClient
from src.models import Job

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "smartrecruiters_western_digital.json"


def _make_adapter(slug: str = "WesternDigital") -> SmartRecruitersAdapter:
    http = MagicMock(spec=HTTPClient)
    return SmartRecruitersAdapter(
        company="western_digital", config={"slug": slug}, http=http
    )


def _mock_response(data: dict) -> MagicMock:
    resp = MagicMock()
    resp.json.return_value = data
    return resp


def test_screening_detail_uses_matching_official_posting_and_preserves_requirements():
    adapter = _make_adapter()
    job = adapter._parse({'id': '123', 'name': 'AI Product Manager'}, datetime.now(timezone.utc))
    adapter.http.get.return_value = _mock_response({
        'id': '123', 'active': True, 'company': {'identifier': 'WesternDigital'},
        'jobAd': {'sections': {'jobDescription': {'text': '<p>Build AI products</p>'},
                               'qualifications': {'text': '<p>0-1 years</p>'}}}})
    enriched = adapter.enrich_for_screening(job)
    assert 'build ai products' in enriched.raw_text
    assert '0-1 years' in enriched.raw_text
    assert enriched.id == job.id and enriched.url == job.url
    assert enriched.description_complete is True
    adapter.http.get.assert_called_once_with(
        'https://api.smartrecruiters.com/v1/companies/WesternDigital/postings/123')


@pytest.mark.parametrize('qualifications', [None, {'text': ''}])
def test_missing_qualifications_do_not_establish_complete_screening_evidence(qualifications):
    from cryptography.fernet import Fernet
    from src.screening_gate import ScreeningGate
    from src.screening_providers import QUESTIONS, ScreeningConfig, ScreeningResult
    adapter = _make_adapter()
    job = adapter._parse({'id': '123', 'name': 'AI Product Manager'}, datetime.now(timezone.utc))
    sections = {'jobDescription': {'text': '<p>Build AI products</p>'}}
    if qualifications is not None:
        sections['qualifications'] = qualifications
    adapter.http.get.return_value = _mock_response({
        'id': '123', 'active': True, 'jobAd': {'sections': sections}})
    enriched = adapter.enrich_for_screening(job)
    assert enriched is not None
    assert enriched.description_complete is False
    choices = {q.name: next(iter(q.options)) for q in QUESTIONS}
    choices['required_experience'] = 'not_stated'
    screener = MagicMock()
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'synthetic', choices)
    gate = ScreeningGate(screener, ScreeningConfig(jev_validated=True, jev_min_confidence=0.5),
                         {}, 'synthetic', Fernet.generate_key())
    assert gate.evaluate(enriched, {}, lambda: None).route == 'defer'
    assert screener.screen.call_count == 1


@pytest.mark.parametrize('payload', [
    {'id': 'wrong', 'active': True, 'jobAd': {'sections': {'jobDescription': {'text': 'Role'}}}},
    {'id': '123', 'active': False, 'jobAd': {'sections': {'jobDescription': {'text': 'Role'}}}},
    {'id': '123', 'active': True, 'jobAd': {'sections': {}}},
])
def test_screening_detail_rejects_wrong_inactive_or_missing_posting(payload):
    adapter = _make_adapter()
    job = adapter._parse({'id': '123', 'name': 'AI Product Manager'}, datetime.now(timezone.utc))
    adapter.http.get.return_value = _mock_response(payload)
    assert adapter.enrich_for_screening(job) is None


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------

def test_fixture_file_exists():
    assert FIXTURE_PATH.exists(), f"Fixture missing: {FIXTURE_PATH}"


# ---------------------------------------------------------------------------
# Field mapping
# ---------------------------------------------------------------------------

def test_field_mapping():
    adapter = _make_adapter()
    fixture = json.loads(FIXTURE_PATH.read_text())
    # Fixture has totalFound=150 but only 2 items in content; make it self-contained.
    fixture_single_page = dict(fixture, totalFound=2)
    adapter.http.get.return_value = _mock_response(fixture_single_page)

    jobs = list(adapter.fetch())

    assert len(jobs) == 2
    first: Job = jobs[0]

    assert first.source_platform == "smartrecruiters"
    assert first.title == "Intern - Environmental Specialist"
    assert first.company == "western_digital"
    assert first.url == "https://jobs.smartrecruiters.com/WesternDigital/744000125027538"


def test_url_is_job_posting_not_api():
    """URL must point to the apply page, not the internal API endpoint."""
    adapter = _make_adapter()
    fixture = json.loads(FIXTURE_PATH.read_text())
    fixture_single_page = dict(fixture, totalFound=2)
    adapter.http.get.return_value = _mock_response(fixture_single_page)

    jobs = list(adapter.fetch())
    assert jobs[0].url == "https://jobs.smartrecruiters.com/WesternDigital/744000125027538"


def test_source_platform_is_smartrecruiters():
    adapter = _make_adapter()
    fixture = json.loads(FIXTURE_PATH.read_text())
    fixture_single_page = dict(fixture, totalFound=2)
    adapter.http.get.return_value = _mock_response(fixture_single_page)

    for job in adapter.fetch():
        assert job.source_platform == "smartrecruiters"


def test_official_id_in_job_id():
    adapter = _make_adapter()
    fixture = json.loads(FIXTURE_PATH.read_text())
    fixture_single_page = dict(fixture, totalFound=2)
    adapter.http.get.return_value = _mock_response(fixture_single_page)

    jobs = list(adapter.fetch())
    assert jobs[0].id == "western_digital::smartrecruiters::744000125027538"


# ---------------------------------------------------------------------------
# Location assembly
# ---------------------------------------------------------------------------

def test_location_assembled_from_city_region_country():
    adapter = _make_adapter()
    fixture = json.loads(FIXTURE_PATH.read_text())
    fixture_single_page = dict(fixture, totalFound=2)
    adapter.http.get.return_value = _mock_response(fixture_single_page)

    jobs = list(adapter.fetch())
    assert jobs[0].location == "San Jose, California, US"


def test_location_skips_none_parts():
    adapter = _make_adapter()
    item = {
        "id": "loc001",
        "name": "Test Job",
        "location": {"city": "Austin", "region": None, "country": "US"},
        "department": {"label": "Engineering"},
        "typeOfEmployment": {"label": "Intern"},
        "releasedDate": "2025-01-15T00:00:00Z",
        "ref": "https://example.com/job/loc001",
    }
    page = {"totalFound": 1, "offset": 0, "limit": 100, "content": [item]}
    adapter.http.get.return_value = _mock_response(page)

    jobs = list(adapter.fetch())
    assert jobs[0].location == "Austin, US"


def test_empty_department_returns_none():
    """department: {} (empty dict) should map to None."""
    adapter = _make_adapter()
    fixture = json.loads(FIXTURE_PATH.read_text())
    fixture_single_page = dict(fixture, totalFound=2)
    adapter.http.get.return_value = _mock_response(fixture_single_page)

    jobs = list(adapter.fetch())
    # Second item has department: {}
    assert jobs[1].department is None


# ---------------------------------------------------------------------------
# posted_at from releasedDate
# ---------------------------------------------------------------------------

def test_released_date_parsed():
    adapter = _make_adapter()
    fixture = json.loads(FIXTURE_PATH.read_text())
    fixture_single_page = dict(fixture, totalFound=2)
    adapter.http.get.return_value = _mock_response(fixture_single_page)

    jobs = list(adapter.fetch())
    expected = datetime(2025, 1, 15, 0, 0, 0, tzinfo=timezone.utc)
    assert jobs[0].posted_at == expected
    assert jobs[0].posted_at_kind == 'last_published'


@pytest.mark.parametrize('value', ['2026-11-20', '2026-11-20T00:00:00', 'invalid'])
def test_date_without_explicit_timezone_is_not_an_instant(value):
    adapter = _make_adapter()
    page = _make_page(1, 0, 1)
    page['content'][0]['releasedDate'] = value
    adapter.http.get.return_value = _mock_response(page)
    item = next(adapter.fetch())
    assert item.posted_at is None
    assert item.posted_at_kind == 'unknown'
    if value == '2026-11-20':
        assert item.source_posted_date == value


# ---------------------------------------------------------------------------
# raw_text lowercased
# ---------------------------------------------------------------------------

def test_raw_text_lowercased():
    adapter = _make_adapter()
    fixture = json.loads(FIXTURE_PATH.read_text())
    fixture_single_page = dict(fixture, totalFound=2)
    adapter.http.get.return_value = _mock_response(fixture_single_page)

    for job in adapter.fetch():
        assert job.raw_text == job.raw_text.lower()


# ---------------------------------------------------------------------------
# Pagination: totalFound=150 → 2 pages fetched, all jobs yielded
# ---------------------------------------------------------------------------

def _make_page(total: int, offset: int, count: int, start_id: int = 1) -> dict:
    """Build a synthetic page with `count` items."""
    content = [
        {
            "id": str(start_id + i),
            "name": f"Job {start_id + i}",
            "location": {"city": "San Jose", "region": "CA", "country": "US"},
            "department": {"label": "Engineering"},
            "typeOfEmployment": {"label": "Intern"},
            "releasedDate": "2025-06-01T00:00:00Z",
            "ref": f"https://example.com/job/{start_id + i}",
        }
        for i in range(count)
    ]
    return {"totalFound": total, "offset": offset, "limit": 100, "content": content}


def test_pagination_two_pages():
    """totalFound=150 → page1 (100 items) + page2 (50 items) = 150 jobs yielded."""
    adapter = _make_adapter()

    page1 = _make_page(total=150, offset=0, count=100, start_id=1)
    page2 = _make_page(total=150, offset=100, count=50, start_id=101)

    adapter.http.get.side_effect = [
        _mock_response(page1),
        _mock_response(page2),
    ]

    jobs = list(adapter.fetch())
    assert len(jobs) == 150
    assert adapter.http.get.call_count == 2
    assert adapter.complete_scan_evidence is False
    assert not adapter.fetch_errors


@pytest.mark.parametrize('bad', [{}, {'totalFound': 0}, {'totalFound': -1, 'content': []},
                                  {'totalFound': True, 'content': []}, {'totalFound': 1, 'content': {}}])
def test_malformed_response_is_not_a_complete_empty_scan(bad):
    adapter = _make_adapter()
    adapter.http.get.return_value = _mock_response(bad)
    assert list(adapter.fetch()) == []
    assert adapter.fetch_errors


def test_early_empty_page_does_not_establish_complete_scan():
    adapter = _make_adapter()
    adapter.http.get.side_effect = [_mock_response(_make_page(2, 0, 1)),
                                    _mock_response(_make_page(2, 1, 0))]
    assert len(list(adapter.fetch())) == 1
    assert adapter.fetch_errors


def test_duplicate_and_changed_total_keep_valid_rows_but_mark_incomplete():
    adapter = _make_adapter()
    adapter.http.get.side_effect = [_mock_response(_make_page(2, 0, 1)),
                                    _mock_response(_make_page(3, 1, 1))]
    assert len(list(adapter.fetch())) == 1
    assert adapter.fetch_errors


def test_invalid_row_does_not_hide_valid_rows_or_certify_scan():
    adapter = _make_adapter()
    page = _make_page(2, 0, 1)
    page['content'].append({'name': 'No ID'})
    adapter.http.get.return_value = _mock_response(page)
    assert len(list(adapter.fetch())) == 1
    assert adapter.fetch_errors


def test_pagination_page1_params():
    """Verify first GET is called with offset=0, limit=100."""
    adapter = _make_adapter()
    page1 = _make_page(total=50, offset=0, count=50, start_id=1)
    adapter.http.get.return_value = _mock_response(page1)

    list(adapter.fetch())

    adapter.http.get.assert_called_once_with(
        "https://api.smartrecruiters.com/v1/companies/WesternDigital/postings",
        params={"limit": 100, "offset": 0},
    )


# ---------------------------------------------------------------------------
# HTTP error on page 2 → yields first 100, stops cleanly
# ---------------------------------------------------------------------------

def test_http_error_page2_yields_first_page():
    adapter = _make_adapter()

    page1 = _make_page(total=150, offset=0, count=100, start_id=1)
    adapter.http.get.side_effect = [
        _mock_response(page1),
        requests.RequestException("timeout"),
    ]

    jobs = list(adapter.fetch())  # must not raise
    assert len(jobs) == 100


# ---------------------------------------------------------------------------
# HTTP error on page 1 → yields nothing
# ---------------------------------------------------------------------------

def test_http_error_page1_yields_nothing():
    adapter = _make_adapter()
    adapter.http.get.side_effect = requests.RequestException("dns failure")

    jobs = list(adapter.fetch())
    assert jobs == []


def test_complete_single_page_and_empty_response_establish_absence():
    for page in (_make_page(total=0, offset=0, count=0), _make_page(total=2, offset=0, count=2)):
        adapter = _make_adapter()
        adapter.http.get.return_value = _mock_response(page)
        assert adapter.complete_scan_evidence is False
        assert len(list(adapter.fetch())) == page['totalFound']
        assert adapter.complete_scan_evidence is True
        assert not adapter.fetch_errors


def test_single_page_with_invalid_or_duplicate_postings_is_not_complete():
    for invalid in ('missing', 'duplicate'):
        adapter = _make_adapter()
        page = _make_page(total=2, offset=0, count=2)
        if invalid == 'missing':
            page['content'][0]['name'] = ''
        else:
            page['content'][1]['id'] = page['content'][0]['id']
        adapter.http.get.return_value = _mock_response(page)
        list(adapter.fetch())
        assert adapter.fetch_errors
        assert adapter.complete_scan_evidence is False


def test_partial_iteration_and_later_failed_fetch_never_keep_stale_complete_flag():
    adapter = _make_adapter()
    adapter.http.get.return_value = _mock_response(_make_page(total=2, offset=0, count=2))
    list(adapter.fetch())
    assert adapter.complete_scan_evidence is True
    generator = adapter.fetch()
    next(generator)
    assert adapter.complete_scan_evidence is False
    generator.close()
    adapter.http.get.side_effect = requests.Timeout('synthetic')
    assert list(adapter.fetch()) == []
    assert adapter.complete_scan_evidence is False


@pytest.mark.parametrize('overrides', [
    {'offset': None}, {'offset': False}, {'limit': None}, {'limit': 0},
    {'limit': True}, {'limit': 101}, {'limit': 1},
])
def test_unreliable_single_page_metadata_never_proves_absence(overrides):
    adapter = _make_adapter()
    page = _make_page(total=2, offset=0, count=2)
    page.update(overrides)
    adapter.http.get.return_value = _mock_response(page)
    list(adapter.fetch())
    assert adapter.complete_scan_evidence is False
