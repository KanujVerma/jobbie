"""Tests for WorkdayAdapter."""
from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime, timezone

import pytest
import responses as resp_lib
from responses import matchers

from datetime import timedelta

from src.adapters.workday import WorkdayAdapter, _parse_posted_on
from src.http import HTTPClient

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "workday_micron.json"

_BASE_URL = "https://micron.wd1.myworkdayjobs.com"
_ENDPOINT = f"{_BASE_URL}/wday/cxs/micron/External/jobs"


def _make_adapter(base_url: str = _BASE_URL) -> WorkdayAdapter:
    config = {
        "base_url": base_url,
        "tenant": "micron",
        "site": "External",
    }
    http = HTTPClient(user_agent="job-alert-bot/0.1", timeout=15, max_retries=0)
    return WorkdayAdapter(company="Micron", config=config, http=http)


def _make_posting(i: int) -> dict:
    return {
        "title": f"Software Engineer {i}",
        "externalPath": f"/job/Boise-ID/Software-Engineer_{i}_JR{10000 + i}",
        "timeType": "Full time",
        "locationsText": "Boise, ID",
        "postedOn": "Posted Today",
        "bulletFields": [f"JR{10000 + i}"],
    }


def _page(postings: list[dict], total: int) -> dict:
    return {"total": total, "jobPostings": postings}


@pytest.mark.parametrize('status', [429, 503])
def test_real_workday_http_errors_do_not_log_urls(status, caplog, monkeypatch):
    import requests
    from unittest.mock import Mock
    import src.http as http_module
    monkeypatch.setattr(http_module.time, 'sleep', lambda _: None)
    response = requests.Response()
    response.status_code = status
    response.url = _BASE_URL + '/private-path?token=synthetic-secret'
    if status == 429:
        response.headers['Retry-After'] = '2'
    client = HTTPClient('test', max_retries=1)
    client.session.request = Mock(return_value=response)
    adapter = WorkdayAdapter('Micron', {'base_url': _BASE_URL, 'tenant': 'micron',
                                        'site': 'External'}, client)
    with caplog.at_level('DEBUG'):
        assert list(adapter.fetch()) == []
    assert adapter.fetch_errors == [f'HTTP {status}']
    assert 'private-path' not in caplog.text
    assert 'synthetic-secret' not in caplog.text
    assert '/wday/cxs/' not in caplog.text
    if status == 429:
        assert client.session.request.call_count == 1


def test_workday_detail_failure_does_not_log_path_or_exception(caplog):
    import requests
    from unittest.mock import Mock
    from src.adapters.workday import _fetch_workday_detail
    http = Mock()
    http.get.side_effect = requests.RequestException('synthetic-secret')
    with caplog.at_level('DEBUG'):
        assert _fetch_workday_detail(http, _BASE_URL, 'micron', 'External', '/private-path') is None
    assert 'private-path' not in caplog.text
    assert 'synthetic-secret' not in caplog.text


@pytest.mark.parametrize('failure_at', [1, 3])
def test_unknown_persistence_stops_workday_without_logging_details(failure_at, caplog):
    from unittest.mock import MagicMock
    from src.database_state import StateOutcomeUnknown
    adapter = _make_adapter(); calls = []
    response = MagicMock(status_code=200)
    response.json.return_value = _page([_make_posting(1), _make_posting(2)], 2)
    adapter.http.session.request = MagicMock(return_value=response)
    def persist():
        calls.append('persist')
        if len(calls) == failure_at:
            raise StateOutcomeUnknown('synthetic-private-marker')
    adapter.http.configure_rate_limit({}, persist)
    with caplog.at_level('DEBUG'):
        with pytest.raises(StateOutcomeUnknown): list(adapter.fetch())
    assert adapter.http.session.request.call_count == (0 if failure_at == 1 else 1)
    assert len(calls) == failure_at
    assert 'synthetic-private-marker' not in caplog.text


# ---------------------------------------------------------------------------
# Test: yields at least one Job from live fixture
# ---------------------------------------------------------------------------

@resp_lib.activate
def test_yields_at_least_one_job_from_fixture():
    """Adapter yields ≥1 Job when given the real Micron fixture (single page)."""
    data = json.loads(FIXTURE_PATH.read_text())
    # Return only first page; cap total to 20 so pagination stops after page 1
    page_data = {"total": len(data["jobPostings"]), "jobPostings": data["jobPostings"]}

    resp_lib.add(
        resp_lib.POST,
        _ENDPOINT,
        json=page_data,
        status=200,
    )

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert len(jobs) >= 1


# ---------------------------------------------------------------------------
# Test: field mapping is correct
# ---------------------------------------------------------------------------

@resp_lib.activate
def test_field_mapping():
    """Job fields are correctly mapped from posting JSON."""
    posting = {
        "title": "Software Engineering Intern",
        "externalPath": "/job/Boise-ID/Software-Engineering-Intern_JR12345",
        "timeType": "Full time",
        "locationsText": "Boise, ID",
        "postedOn": "Posting Date 01/06/2025",
        "bulletFields": ["JR12345"],
        "jobFamilyGroup": "Engineering",
        "jobFamily": "Software Engineering",
    }
    resp_lib.add(resp_lib.POST, _ENDPOINT, json={"total": 1, "jobPostings": [posting]}, status=200)

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert len(jobs) == 1
    job = jobs[0]

    assert job.title == "Software Engineering Intern"
    assert job.url == f"{_BASE_URL}/External/job/Boise-ID/Software-Engineering-Intern_JR12345"
    assert job.location == "Boise, ID"
    assert job.department == "Engineering"
    assert job.category == "Software Engineering"
    assert job.source_platform == "workday"
    assert job.company == "Micron"
    assert job.posted_at == datetime(2025, 1, 6, tzinfo=timezone.utc)
    assert job.source_posted_text == "Posting Date 01/06/2025"


# ---------------------------------------------------------------------------
# Test: make_job_id is called — id is non-empty string
# ---------------------------------------------------------------------------

@resp_lib.activate
def test_job_id_is_non_empty():
    """Each yielded job has a non-empty string id."""
    posting = _make_posting(1)
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([posting], 1), status=200)

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert len(jobs) == 1
    assert isinstance(jobs[0].id, str)
    assert len(jobs[0].id) > 0


# ---------------------------------------------------------------------------
# Test: all jobs have source_platform="workday"
# ---------------------------------------------------------------------------

@resp_lib.activate
def test_all_jobs_source_platform_workday():
    """Every yielded job has source_platform='workday'."""
    data = json.loads(FIXTURE_PATH.read_text())
    page_data = {"total": len(data["jobPostings"]), "jobPostings": data["jobPostings"]}

    resp_lib.add(resp_lib.POST, _ENDPOINT, json=page_data, status=200)

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert len(jobs) > 0
    assert all(j.source_platform == "workday" for j in jobs)


# ---------------------------------------------------------------------------
# Test: pagination — total=25, two pages (20+5)
# ---------------------------------------------------------------------------

@resp_lib.activate
def test_pagination_yields_all_25():
    """With total=25, adapter fetches two pages and yields all 25 jobs."""
    page1_postings = [_make_posting(i) for i in range(20)]
    page2_postings = [_make_posting(i) for i in range(20, 25)]

    # responses library matches calls in order
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page(page1_postings, 25), status=200)
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page(page2_postings, 25), status=200)

    adapter = _make_adapter()
    adapter.config['fetch_details'] = False
    jobs = list(adapter.fetch())
    assert len(jobs) == 25
    assert adapter.complete_scan_evidence is False


@resp_lib.activate
def test_missing_total_is_not_reported_as_complete():
    resp_lib.add(resp_lib.POST, _ENDPOINT, json={"jobPostings": []}, status=200)
    adapter = _make_adapter()
    adapter.config["fetch_details"] = False

    assert list(adapter.fetch()) == []
    assert adapter.fetch_errors


@resp_lib.activate
def test_single_page_workday_response_proves_absence_for_later_appearance():
    from datetime import timedelta
    from src.freshness import observe_scan, assess_freshness

    now = datetime.now(timezone.utc)
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([], 0), status=200)
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([_make_posting(1)], 1), status=200)
    first = _make_adapter()
    first.config['fetch_details'] = False
    baseline = list(first.fetch())
    state = {}
    observe_scan(state, 'workday', baseline, now, now, complete=first.complete_scan_evidence)
    second = _make_adapter()
    second.config['fetch_details'] = False
    rows = list(second.fetch())
    later = now + timedelta(minutes=15)
    observe_scan(state, 'workday', rows, later, later, complete=second.complete_scan_evidence)
    assert first.complete_scan_evidence is True
    assert second.complete_scan_evidence is True
    assert assess_freshness(state, rows[0], later).fresh
    assert not assess_freshness(state, rows[0], now + timedelta(hours=24)).fresh


@resp_lib.activate
def test_workday_incomplete_or_duplicate_single_page_never_proves_absence():
    posting = _make_posting(1)
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([posting, posting], 2), status=200)
    adapter = _make_adapter()
    adapter.config['fetch_details'] = False
    assert len(list(adapter.fetch())) == 1
    assert adapter.complete_scan_evidence is False


@resp_lib.activate
def test_workday_product_role_detail_is_loaded_for_screening_after_discovery():
    posting = _make_posting(1)
    posting['title'] = 'AI Product Manager'
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([posting], 1), status=200)
    detail_url = f"{_BASE_URL}/wday/cxs/micron/External{posting['externalPath']}"
    resp_lib.add(resp_lib.GET, detail_url, json={'jobPostingInfo': {
        'jobDescription': '<p>Build AI products. 0-1 years.</p>',
        'location': 'Boise, Idaho, United States'}}, status=200)
    adapter = _make_adapter()
    adapter.defer_screening_details = True
    job = list(adapter.fetch())[0]
    assert len(resp_lib.calls) == 1
    enriched = adapter.enrich_for_screening(job)
    assert 'build ai products' in enriched.raw_text
    assert enriched.url == job.url and enriched.id == job.id
    assert len(resp_lib.calls) == 2


@resp_lib.activate
def test_workday_screening_detail_failure_defers():
    posting = _make_posting(1)
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([posting], 1), status=200)
    resp_lib.add(resp_lib.GET, f"{_BASE_URL}/wday/cxs/micron/External{posting['externalPath']}", status=429)
    adapter = _make_adapter()
    adapter.defer_screening_details = True
    job = list(adapter.fetch())[0]
    assert adapter.enrich_for_screening(job) is None
    assert adapter.fetch_errors == ['HTTP 429']


def test_workday_screening_detail_rejects_encoded_path_traversal():
    from unittest.mock import MagicMock
    from src.models import Job
    adapter = _make_adapter()
    job = Job(id='a', company='Micron', title='Engineer', location='US', department=None,
              category=None, url=f'{_BASE_URL}/External/job/a/b', source_platform='workday',
              posted_at=None, detected_at=datetime.now(timezone.utc), raw_text='',
              role_type='unknown', priority='normal', matched_keywords=(),
              source_job_id='/job/a/%252e%252e/private')
    adapter.http.get = MagicMock()
    assert adapter.enrich_for_screening(job) is None
    adapter.http.get.assert_not_called()


@resp_lib.activate
def test_reused_workday_adapter_clears_prior_complete_evidence_on_failure():
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([], 0), status=200)
    resp_lib.add(resp_lib.POST, _ENDPOINT, status=429)
    adapter = _make_adapter()
    adapter.config['fetch_details'] = False
    assert list(adapter.fetch()) == []
    assert adapter.complete_scan_evidence is True
    assert list(adapter.fetch()) == []
    assert adapter.complete_scan_evidence is False


@resp_lib.activate
def test_old_absolute_workday_date_vetoes_new_observed_appearance():
    from datetime import timedelta
    from src.freshness import observe_scan, assess_freshness

    now = datetime.now(timezone.utc)
    posting = _make_posting(1)
    posting['postedOn'] = 'Posting Date 01/06/2025'
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([posting], 1), status=200)
    adapter = _make_adapter()
    adapter.config['fetch_details'] = False
    row = list(adapter.fetch())[0]
    state = {}
    before = now - timedelta(minutes=15)
    observe_scan(state, 'workday', [], before, before, complete=True)
    observe_scan(state, 'workday', [row], now, now, complete=adapter.complete_scan_evidence)
    assert row.source_posted_date == '2025-01-06'
    assert not assess_freshness(state, row, now).fresh


@resp_lib.activate
def test_truncated_page_keeps_rows_but_marks_scan_incomplete():
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([_make_posting(1)], 21), status=200)
    adapter = _make_adapter()
    adapter.config["fetch_details"] = False

    assert len(list(adapter.fetch())) == 1
    assert adapter.fetch_errors
    assert len(resp_lib.calls) == 1


@resp_lib.activate
def test_duplicate_posting_across_pages_marks_scan_incomplete():
    postings = [_make_posting(i) for i in range(20)]
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page(postings, 21), status=200)
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([postings[0]], 21), status=200)
    adapter = _make_adapter()
    adapter.config["fetch_details"] = False

    jobs = list(adapter.fetch())
    assert len(jobs) == 20
    assert adapter.fetch_errors


@resp_lib.activate
def test_changed_total_across_pages_marks_scan_incomplete():
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([_make_posting(i) for i in range(20)], 21), status=200)
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([_make_posting(20)], 20), status=200)
    adapter = _make_adapter()
    adapter.config["fetch_details"] = False

    assert len(list(adapter.fetch())) == 21
    assert adapter.fetch_errors


# ---------------------------------------------------------------------------
# Test: HTTP error on first page → yields nothing, no exception
# ---------------------------------------------------------------------------

@resp_lib.activate
def test_http_error_first_page_yields_nothing():
    """If first page returns 500, fetch() yields nothing and does not raise."""
    resp_lib.add(resp_lib.POST, _ENDPOINT, status=500)

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert jobs == []


# ---------------------------------------------------------------------------
# Test: HTTP error on second page → yields first 20, then stops
# ---------------------------------------------------------------------------

@resp_lib.activate
def test_http_error_second_page_yields_first_20():
    """If second page returns 500, adapter yields first 20 jobs and stops cleanly."""
    page1_postings = [_make_posting(i) for i in range(20)]

    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page(page1_postings, 25), status=200)
    resp_lib.add(resp_lib.POST, _ENDPOINT, status=500)

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert len(jobs) == 20


@resp_lib.activate
def test_missing_posting_path_keeps_valid_rows_and_marks_scan_incomplete():
    postings = [_make_posting(1), {}, _make_posting(2)]
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page(postings, 3), status=200)
    adapter = _make_adapter()
    adapter.config["fetch_details"] = False

    jobs = list(adapter.fetch())

    assert [job.id for job in jobs] == ["Micron::workday::JR10001", "Micron::workday::JR10002"]
    assert adapter.fetch_errors == ["Workday posting missing externalPath"]


@resp_lib.activate
def test_throttled_detail_keeps_current_page_without_more_workday_requests():
    postings = [_make_posting(i) for i in range(20)]
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page(postings, 21), status=200,
                 match=[matchers.json_params_matcher({"offset": 0}, strict_match=False)])
    detail_url = f"{_BASE_URL}/wday/cxs/micron/External{postings[0]['externalPath']}"
    resp_lib.add(resp_lib.GET, detail_url, status=429, headers={"Retry-After": "3600"})

    adapter = _make_adapter()
    jobs = list(adapter.fetch())

    assert len(jobs) == 20
    assert adapter.fetch_errors == ["HTTP 429"]
    assert len(resp_lib.calls) == 2


# ---------------------------------------------------------------------------
# _parse_posted_on — relative date parsing
# ---------------------------------------------------------------------------

_REF = datetime(2026, 5, 20, 14, 30, 0, tzinfo=timezone.utc)
_TODAY = _REF.replace(hour=0, minute=0, second=0, microsecond=0)


def test_parse_posted_on_absolute_date():
    """Absolute 'Posting Date MM/DD/YYYY' still works."""
    result = _parse_posted_on("Posting Date 01/06/2025")
    assert result == datetime(2025, 1, 6, tzinfo=timezone.utc)


def test_parse_posted_on_posted_today():
    result = _parse_posted_on("Posted Today", reference_dt=_REF)
    assert result == _TODAY


def test_parse_posted_on_posted_1_day_ago():
    result = _parse_posted_on("Posted 1 Day Ago", reference_dt=_REF)
    assert result == _TODAY - timedelta(days=1)


def test_parse_posted_on_posted_3_days_ago():
    result = _parse_posted_on("Posted 3 Days Ago", reference_dt=_REF)
    assert result == _TODAY - timedelta(days=3)


@resp_lib.activate
def test_detail_fetch_enriches_description_and_role_type():
    """Workday CXS detail fetch enriches raw_text, role_type, and location."""
    posting = {
        "title": "Software Engineer I",
        "externalPath": "/job/Boise-ID/Software-Engineer-I_JR9999",
        "locationsText": "1 Location",
        "postedOn": "Posted Today",
        "bulletFields": ["JR9999"],
        "jobFamilyGroup": "Engineering",
        "jobFamily": "Software Engineering",
    }
    resp_lib.add(resp_lib.POST, _ENDPOINT, json={"total": 1, "jobPostings": [posting]}, status=200)

    detail_url = f"{_BASE_URL}/wday/cxs/micron/External/job/Boise-ID/Software-Engineer-I_JR9999"
    resp_lib.add(
        resp_lib.GET,
        detail_url,
        json={
            "jobPostingInfo": {
                "jobDescription": "<p>Build high-scale distributed systems. <b>0-2 years</b> experience required.</p>",
                "timeType": "Full time",
                "location": "Boise - Idaho",
                "additionalLocations": ["San Jose - California"],
            }
        },
        status=200,
    )

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert len(jobs) == 1
    job = jobs[0]
    assert "0-2 years" in job.raw_text
    assert "full time" in job.raw_text
    assert "Boise - Idaho" in job.location
    assert "San Jose - California" in job.location


@resp_lib.activate
def test_detail_fetch_failure_falls_back_gracefully():
    """If CXS detail fetch fails (e.g. 500/404), adapter falls back to summary fields."""
    posting = {
        "title": "Software Engineer I",
        "externalPath": "/job/Boise-ID/Software-Engineer-I_JR9998",
        "locationsText": "Boise, ID",
        "postedOn": "Posted Today",
        "bulletFields": ["JR9998"],
        "jobFamilyGroup": "Engineering",
        "jobFamily": "Software Engineering",
    }
    resp_lib.add(resp_lib.POST, _ENDPOINT, json={"total": 1, "jobPostings": [posting]}, status=200)

    detail_url = f"{_BASE_URL}/wday/cxs/micron/External/job/Boise-ID/Software-Engineer-I_JR9998"
    resp_lib.add(resp_lib.GET, detail_url, status=500)

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Software Engineer I"
    assert job.role_type == "unknown"


@resp_lib.activate
def test_multi_location_with_non_us_primary_slug_retrieves_us_additional_location():
    """Multi-location posting with non-US primary slug fetches detail and preserves US location."""
    posting = {
        "title": "Software Engineer I",
        "externalPath": "/job/London---UK/Software-Engineer-I_JR7777",
        "locationsText": "2 Locations",
        "postedOn": "Posted Today",
        "bulletFields": ["JR7777"],
        "jobFamilyGroup": "Engineering",
        "jobFamily": "Software Engineering",
    }
    resp_lib.add(resp_lib.POST, _ENDPOINT, json={"total": 1, "jobPostings": [posting]}, status=200)

    detail_url = f"{_BASE_URL}/wday/cxs/micron/External/job/London---UK/Software-Engineer-I_JR7777"
    resp_lib.add(
        resp_lib.GET,
        detail_url,
        json={
            "jobPostingInfo": {
                "jobDescription": "<p>0-2 years experience. Open to multiple hubs.</p>",
                "timeType": "Full time",
                "location": "London - United Kingdom",
                "additionalLocations": ["New York - New York"],
            }
        },
        status=200,
    )

    adapter = _make_adapter()
    jobs = list(adapter.fetch())
    assert len(jobs) == 1
    job = jobs[0]
    assert "New York - New York" in job.location
    assert "London - United Kingdom" in job.location


def test_parse_posted_on_posted_30_plus_days_ago():
    """'Posted 30+ Days Ago' — the + is stripped, treated as exactly 30 days."""
    result = _parse_posted_on("Posted 30+ Days Ago", reference_dt=_REF)
    assert result == _TODAY - timedelta(days=30)


def test_parse_posted_on_no_reference_returns_none_for_relative():
    """Without reference_dt, relative strings return None."""
    assert _parse_posted_on("Posted Today") is None
    assert _parse_posted_on("Posted 3 Days Ago") is None


def test_parse_posted_on_empty_returns_none():
    assert _parse_posted_on("") is None
    assert _parse_posted_on(None) is None


def test_adapter_posted_today_sets_posted_at():
    """Adapter: 'Posted Today' in fixture → posted_at is set to start of today."""
    adapter = _make_adapter()
    posting = {
        "title": "Software Engineer Intern",
        "externalPath": "/job/Boise-ID/Software-Engineer-Intern_JR99999",
        "locationsText": "Boise, ID",
        "postedOn": "Posted Today",
        "bulletFields": ["JR99999"],
    }
    resp_lib.add(resp_lib.POST, _ENDPOINT, json=_page([posting], 1), status=200)

    # decorate manually since not using decorator
    with resp_lib.RequestsMock() as rsps:
        rsps.add(resp_lib.POST, _ENDPOINT, json=_page([posting], 1), status=200)
        jobs = list(adapter.fetch())

    assert len(jobs) == 1
    assert jobs[0].posted_at is not None
    # posted_at should be today (start of day UTC)
    today_utc = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    assert jobs[0].posted_at == today_utc


def test_adapter_posted_days_ago_sets_posted_at():
    """Adapter: 'Posted 2 Days Ago' → posted_at is 2 days before fetch start."""
    adapter = _make_adapter()
    posting = {
        "title": "Software Engineer Intern",
        "externalPath": "/job/Boise-ID/Software-Engineer-Intern_JR88888",
        "locationsText": "Boise, ID",
        "postedOn": "Posted 2 Days Ago",
        "bulletFields": ["JR88888"],
    }
    with resp_lib.RequestsMock() as rsps:
        rsps.add(resp_lib.POST, _ENDPOINT, json=_page([posting], 1), status=200)
        before = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        jobs = list(adapter.fetch())

    assert len(jobs) == 1
    assert jobs[0].posted_at is not None
    expected = before - timedelta(days=2)
    assert jobs[0].posted_at == expected


def test_workday_429_stops_without_retry_and_never_proves_absence(monkeypatch):
    import requests
    from unittest.mock import Mock
    import src.http as http_module
    sleeps = []
    monkeypatch.setattr(http_module.time, 'sleep', sleeps.append)
    def response(status, payload, headers=None):
        result = requests.Response()
        result.status_code = status
        result.url = _ENDPOINT
        result.headers.update(headers or {})
        result._content = json.dumps(payload).encode()
        return result
    client = HTTPClient(user_agent='job-alert-bot/0.1', timeout=15, max_retries=1)
    client.session.request = Mock(side_effect=[response(429, {}, {'Retry-After': '2'}),
                                               response(200, _page([_make_posting(1)], 1))])
    adapter = WorkdayAdapter('Micron', {'base_url': _BASE_URL, 'tenant': 'micron',
                                        'site': 'External', 'fetch_details': False}, client)
    assert list(adapter.fetch()) == []
    assert sleeps == []
    assert adapter.fetch_errors == ['HTTP 429']
    assert adapter.complete_scan_evidence is False
    assert client.session.request.call_count == 1


def test_workday_429_with_zero_delay_still_stops_current_scan(monkeypatch):
    import requests
    from unittest.mock import Mock
    import src.http as http_module
    monkeypatch.setattr(http_module.time, 'sleep', lambda _: None)
    result = requests.Response()
    result.status_code = 429
    result.url = _ENDPOINT
    result.headers['Retry-After'] = '0'
    client = HTTPClient(user_agent='job-alert-bot/0.1', timeout=15, max_retries=1)
    client.session.request = Mock(return_value=result)
    adapter = WorkdayAdapter('Micron', {'base_url': _BASE_URL, 'tenant': 'micron',
                                        'site': 'External', 'fetch_details': False}, client)
    assert list(adapter.fetch()) == []
    assert adapter.fetch_errors == ['HTTP 429']
    assert adapter.complete_scan_evidence is False
    assert client.session.request.call_count == 1
