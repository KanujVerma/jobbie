# tests/test_lever_adapter.py
"""Tests for LeverAdapter."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.adapters.lever import LeverAdapter
from src.http import HTTPClient
from src.models import Job

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "lever_plaid.json"


def _make_adapter(slug: str = "plaid") -> LeverAdapter:
    http = MagicMock(spec=HTTPClient)
    return LeverAdapter(company="plaid", config={"slug": slug}, http=http)


def _mock_response(data: list | str) -> MagicMock:
    resp = MagicMock()
    if isinstance(data, str):
        resp.json.return_value = json.loads(data)
    else:
        resp.json.return_value = data
    return resp


# ---------------------------------------------------------------------------
# Fixture loading
# ---------------------------------------------------------------------------

def test_fixture_file_exists():
    assert FIXTURE_PATH.exists(), f"Fixture missing: {FIXTURE_PATH}"


# ---------------------------------------------------------------------------
# Field mapping
# ---------------------------------------------------------------------------

def test_field_mapping():
    adapter = _make_adapter()
    postings = json.loads(FIXTURE_PATH.read_text())
    adapter.http.get.return_value = _mock_response(postings)

    jobs = list(adapter.fetch())

    assert len(jobs) == 2
    first: Job = jobs[0]

    assert first.source_platform == "lever"
    assert first.title == "Software Engineering Intern"
    assert first.location == "San Francisco, CA"
    assert first.department == "Engineering"
    assert first.category == "Backend"
    assert first.url == "https://jobs.lever.co/plaid/abc123def456"
    assert first.company == "plaid"


def test_official_id_used_in_job_id():
    adapter = _make_adapter()
    postings = json.loads(FIXTURE_PATH.read_text())
    adapter.http.get.return_value = _mock_response(postings)

    jobs = list(adapter.fetch())

    # id format: company::source_platform::official_id
    assert jobs[0].id == "plaid::lever::abc123def456"
    assert jobs[1].id == "plaid::lever::xyz789ghi012"


def test_source_platform_is_lever():
    adapter = _make_adapter()
    postings = json.loads(FIXTURE_PATH.read_text())
    adapter.http.get.return_value = _mock_response(postings)

    for job in adapter.fetch():
        assert job.source_platform == "lever"


# ---------------------------------------------------------------------------
# posted_at from createdAt milliseconds
# ---------------------------------------------------------------------------

def test_created_at_converted_to_datetime():
    adapter = _make_adapter()
    postings = json.loads(FIXTURE_PATH.read_text())
    adapter.http.get.return_value = _mock_response(postings)

    jobs = list(adapter.fetch())
    first = jobs[0]

    assert isinstance(first.posted_at, datetime)
    expected = datetime.fromtimestamp(1715000000000 / 1000, tz=timezone.utc)
    assert first.posted_at == expected


# ---------------------------------------------------------------------------
# HTML stripping in raw_text
# ---------------------------------------------------------------------------

def test_html_stripped_from_raw_text():
    adapter = _make_adapter()
    postings = [
        {
            "id": "test001",
            "text": "Intern",
            "categories": {
                "department": "Eng",
                "location": "SF",
                "team": "Backend",
            },
            "description": "<p>Hello <strong>World</strong> from <em>Plaid</em>.</p>",
            "hostedUrl": "https://jobs.lever.co/plaid/test001",
            "createdAt": 1715000000000,
        }
    ]
    adapter.http.get.return_value = _mock_response(postings)

    jobs = list(adapter.fetch())
    assert len(jobs) == 1
    # HTML tags must not appear in raw_text
    assert "<p>" not in jobs[0].raw_text
    assert "<strong>" not in jobs[0].raw_text
    # Plain text content must be present (lowercased)
    assert "hello" in jobs[0].raw_text
    assert "world" in jobs[0].raw_text


def test_raw_text_is_lowercased():
    adapter = _make_adapter()
    postings = json.loads(FIXTURE_PATH.read_text())
    adapter.http.get.return_value = _mock_response(postings)

    for job in adapter.fetch():
        assert job.raw_text == job.raw_text.lower()


def test_complete_description_and_requirements_are_not_truncated():
    adapter = _make_adapter()
    long_text = "A" * 1000
    postings = [
        {
            "id": "trunc001",
            "text": "Intern",
            "categories": {"department": "Eng", "location": "SF", "team": "T"},
            "description": f"<p>{long_text}</p>",
            "lists": [{"text": "Requirements", "content": "<li>Required: 4 years of Python experience</li>"}],
            "hostedUrl": "https://jobs.lever.co/plaid/trunc001",
            "createdAt": 1715000000000,
        }
    ]
    adapter.http.get.return_value = _mock_response(postings)
    jobs = list(adapter.fetch())
    raw = jobs[0].raw_text
    assert "a" * 1000 in raw
    assert "required: 4 years of python experience" in raw


def _posting(n):
    return {"id": f"job{n}", "text": f"Engineer {n}", "categories": {},
            "description": "<p>Full-time engineering work.</p>",
            "hostedUrl": f"https://jobs.lever.co/plaid/job{n}"}


@pytest.mark.parametrize('postings, complete', [
    ([], True),
    ([_posting(1), _posting(2)], True),
    ([_posting(1), _posting(1)], False),
    ([_posting(1), None], False),
])
def test_verified_board_establishes_absence_only_from_a_valid_single_response(postings, complete):
    adapter = _make_adapter()
    adapter.config.update(board_url='https://jobs.lever.co/plaid',
                          employer_careers_url='https://plaid.com/careers/')
    response = _mock_response(postings)
    response.status_code = 200
    response.headers = {}
    response.iter_content.return_value = [json.dumps(postings).encode()]
    adapter.http.get.side_effect = [response]

    jobs = list(adapter.fetch())

    assert len(jobs) == len({row['id'] for row in postings if row is not None})
    assert adapter.complete_scan_evidence is complete
    assert all(job.posted_at_kind == 'unknown' for job in jobs)
    adapter.http.get.assert_called_once_with('https://api.lever.co/v0/postings/plaid',
        params={'mode': 'json'}, allow_redirects=False, stream=True)


def test_verified_board_rejects_explicit_continuation_link():
    from src.adapters.public_board import PublicBoardError

    adapter = _make_adapter()
    adapter.config.update(board_url='https://jobs.lever.co/plaid',
                          employer_careers_url='https://plaid.com/careers/')
    response = _mock_response([])
    response.status_code = 200
    response.headers = {'Link': '<https://api.lever.co/v0/postings/plaid?skip=20>; rel=next'}
    adapter.http.get.return_value = response

    with pytest.raises(PublicBoardError):
        list(adapter.fetch())

    assert not adapter.complete_scan_evidence
    adapter.http.get.assert_called_once()


def test_pagination_continues_through_short_pages_until_empty():
    adapter = _make_adapter()
    adapter.http.get.side_effect = [_mock_response([_posting(1)]),
                                    _mock_response([_posting(2)]), _mock_response([])]
    jobs = list(adapter.fetch())
    assert [job.id for job in jobs] == ['plaid::lever::job1', 'plaid::lever::job2']
    # Offset pagination alone cannot prove a listing was absent while the
    # board changed between requests.
    assert adapter.complete_scan_evidence is False
    assert not adapter.fetch_errors
    assert [c.kwargs['params']['skip'] for c in adapter.http.get.call_args_list] == [0, 1, 2]


def test_repeated_page_keeps_first_observation_but_marks_scan_incomplete():
    adapter = _make_adapter()
    adapter.http.get.side_effect = [_mock_response([_posting(1)]), _mock_response([_posting(1)])]
    jobs = list(adapter.fetch())
    assert len(jobs) == 1
    assert adapter.fetch_errors


@pytest.mark.parametrize('bad', [{}, {'error': 'not authorized'}, [None],
                                  [{'id': '1', 'text': 'Engineer'}]])
def test_invalid_response_or_missing_identity_cannot_establish_absence(bad):
    adapter = _make_adapter()
    adapter.http.get.side_effect = [_mock_response(bad), _mock_response([])]
    assert list(adapter.fetch()) == []
    assert adapter.fetch_errors


def test_invalid_creation_time_does_not_drop_posting_or_fabricate_date():
    adapter = _make_adapter()
    item = _posting(1)
    item['createdAt'] = 'not a timestamp'
    adapter.http.get.side_effect = [_mock_response([item]), _mock_response([])]
    jobs = list(adapter.fetch())
    assert len(jobs) == 1 and jobs[0].posted_at is None


def test_unsafe_or_other_board_hosted_url_is_not_an_official_posting():
    adapter = _make_adapter()
    item = _posting(1)
    item['hostedUrl'] = 'https://jobs.lever.co/other/job1'
    adapter.http.get.side_effect = [_mock_response([item]), _mock_response([])]
    assert list(adapter.fetch()) == []
    assert adapter.fetch_errors


# ---------------------------------------------------------------------------
# HTTP error → raises exception so caller classifies failure correctly
# ---------------------------------------------------------------------------

def test_http_error_raises_exception():
    adapter = _make_adapter()
    adapter.http.get.side_effect = requests.RequestException("connection refused")

    with pytest.raises(requests.RequestException):
        list(adapter.fetch())


def test_http_404_raises_http_error():
    adapter = _make_adapter()
    adapter.http.get.side_effect = requests.HTTPError("404 Client Error: Not Found")

    with pytest.raises(requests.HTTPError):
        list(adapter.fetch())


# ---------------------------------------------------------------------------
# Empty response yields nothing
# ---------------------------------------------------------------------------

def test_empty_postings_list():
    adapter = _make_adapter()
    adapter.http.get.return_value = _mock_response([])

    jobs = list(adapter.fetch())
    assert jobs == []
