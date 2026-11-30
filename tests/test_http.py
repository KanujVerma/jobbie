"""Tests for HTTPClient retry behaviour in src/http.py."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import pytest
import requests
import responses

from src.http import HTTPClient


def make_resp(status: int, headers: dict | None = None) -> MagicMock:
    """A response stub that raises HTTPError from raise_for_status like requests does."""
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status
    resp.headers = headers or {}
    resp.ok = status < 400

    def raise_for_status():
        if status >= 400:
            raise requests.HTTPError(f"{status} Client Error", response=resp)

    resp.raise_for_status.side_effect = raise_for_status
    return resp


def make_client(responses: list) -> tuple[HTTPClient, MagicMock]:
    client = HTTPClient(user_agent="test-agent", timeout=15, max_retries=3)
    session = MagicMock()
    session.request.side_effect = responses
    client.session = session
    return client, session


class TestRateLimitRetry:
    def test_retries_429_then_returns_success(self):
        """A 429 is transient; the client must retry rather than give up on the company."""
        client, session = make_client([make_resp(429, {'Retry-After': '0'}), make_resp(200)])

        with patch("src.http.time.sleep"):
            resp = client.get("https://example.com/jobs")

        assert resp.status_code == 200
        assert session.request.call_count == 2

    def test_429_honors_retry_after_header(self):
        """Ignoring Retry-After is how you get escalated from throttled to banned."""
        client, _ = make_client([make_resp(429, {"Retry-After": "7"}), make_resp(200)])

        with patch("src.http.time.sleep") as sleep:
            client.get("https://example.com/jobs")

        assert sleep.call_args_list[0].args[0] == 7.0

    def test_429_retry_after_beyond_scan_budget_raises_without_retrying(self):
        throttled = make_resp(429, {"Retry-After": "3600"})
        client, session = make_client([throttled, make_resp(200)])

        with patch("src.http.time.sleep") as sleep:
            with pytest.raises(requests.HTTPError) as error:
                client.post("https://example.com/jobs")

        assert error.value.response is throttled
        assert session.request.call_count == 1
        sleep.assert_not_called()

    def test_429_honors_http_date_retry_after(self):
        now = datetime(2026, 11, 17, 20, 0, tzinfo=timezone.utc)
        retry_at = format_datetime(now + timedelta(seconds=12), usegmt=True)
        client, _ = make_client([make_resp(429, {"Retry-After": retry_at}), make_resp(200)])

        with patch("src.http.time.time", return_value=now.timestamp()), patch("src.http.time.sleep") as sleep:
            assert client.post("https://example.com/jobs").status_code == 200

        sleep.assert_called_once_with(12.0)

    def test_429_on_every_attempt_finally_raises(self):
        """Exhausted retries must surface, not silently return a throttled response."""
        client, session = make_client([make_resp(429, {'Retry-After': '0'}) for _ in range(4)])

        with patch("src.http.time.sleep"):
            with pytest.raises(requests.HTTPError):
                client.get("https://example.com/jobs")

        assert session.request.call_count == 4


class TestExistingRetryBehaviourUnchanged:
    def test_still_retries_5xx(self):
        client, session = make_client([make_resp(503), make_resp(200)])

        with patch("src.http.time.sleep"):
            resp = client.get("https://example.com/jobs")

        assert resp.status_code == 200
        assert session.request.call_count == 2

    def test_404_raises_immediately_without_retry(self):
        """Client errors other than 429 are not transient; retrying wastes the budget."""
        client, session = make_client([make_resp(404)])

        with patch("src.http.time.sleep"):
            with pytest.raises(requests.HTTPError):
                client.get("https://example.com/jobs")

        assert session.request.call_count == 1


def test_provider_429_cooldown_survives_new_client_and_blocks_same_host(monkeypatch):
    import copy
    import src.http as module
    now = [1000.0]
    monkeypatch.setattr(module.time, 'time', lambda: now[0])
    limited = make_resp(429, {'Retry-After': '3600'})
    first, session = make_client([limited])
    first.max_retries = 0
    state = {}
    saved = []
    first.configure_rate_limit(state, lambda: saved.append(copy.deepcopy(state)))
    with pytest.raises(requests.HTTPError):
        first.get('https://example.test/jobs')
    assert saved
    second, later_session = make_client([make_resp(200)])
    second.configure_rate_limit(copy.deepcopy(saved[-1]), lambda: None)
    now[0] += 3599
    with pytest.raises(requests.RequestException):
        second.get('https://example.test/other')
    later_session.request.assert_not_called()
    now[0] += 1
    assert second.get('https://example.test/other').status_code == 200


def test_provider_interruption_leaves_persisted_host_blocker():
    import copy
    state, snapshots = {}, []
    client, session = make_client([])
    client.configure_rate_limit(state, lambda: snapshots.append(copy.deepcopy(state)))
    session.request.side_effect = SystemExit('interrupted')
    with pytest.raises(SystemExit):
        client.get('https://example.test/jobs')
    restarted, later = make_client([make_resp(200)])
    restarted.configure_rate_limit(snapshots[-1], lambda: None)
    with pytest.raises(requests.RequestException):
        restarted.get('https://example.test/jobs')
    later.request.assert_not_called()


def test_provider_persist_failure_never_sends():
    client, session = make_client([make_resp(200)])
    def fail():
        raise OSError('disk unavailable')
    client.configure_rate_limit({}, fail)
    with pytest.raises(OSError):
        client.get('https://example.test/jobs')
    session.request.assert_not_called()


def test_crash_after_429_before_recording_deadline_remains_blocked(monkeypatch):
    import copy
    state, snapshots = {}, []
    client, _ = make_client([make_resp(429, {'Retry-After': '3600'})])
    client.configure_rate_limit(state, lambda: snapshots.append(copy.deepcopy(state)))
    monkeypatch.setattr(client, '_retry_after_delay', lambda *_: (_ for _ in ()).throw(SystemExit('crash')))
    with pytest.raises(SystemExit):
        client.get('https://example.test/jobs')
    restarted, later = make_client([make_resp(200)])
    restarted.configure_rate_limit(snapshots[-1], lambda: None)
    with pytest.raises(requests.RequestException):
        restarted.get('https://example.test/jobs')
    later.request.assert_not_called()


@responses.activate
@pytest.mark.parametrize('explicit_redirects', [False, True])
def test_redirect_never_reaches_blocked_destination(explicit_redirects):
    responses.add(responses.GET, 'https://a.example/jobs', status=302,
                  headers={'Location': 'https://b.example/jobs'})
    responses.add(responses.GET, 'https://b.example/jobs', status=200)
    client = HTTPClient('test')
    client.configure_rate_limit({'provider_requests_pending': {'b.example': True}}, lambda: None)
    kwargs = {'allow_redirects': True} if explicit_redirects else {}
    with pytest.raises(requests.HTTPError):
        client.get('https://a.example/jobs', **kwargs)
    assert [call.request.url for call in responses.calls] == ['https://a.example/jobs']


@pytest.mark.parametrize('headers', [{}, {'Retry-After': 'invalid'}, {'Retry-After': '-1'}])
def test_unknown_429_deadline_blocks_restart_without_retry(headers):
    import copy
    state, saved = {}, []
    client, session = make_client([make_resp(429, headers), make_resp(200)])
    client.configure_rate_limit(state, lambda: saved.append(copy.deepcopy(state)))
    with patch('src.http.time.sleep') as sleep, pytest.raises(requests.HTTPError):
        client.get('https://example.test/jobs')
    assert session.request.call_count == 1
    sleep.assert_not_called()
    assert saved[-1]['provider_rate_limit_until']['example.test'] == 'unknown'
    restarted, later = make_client([make_resp(200)])
    restarted.configure_rate_limit(saved[-1], lambda: None)
    with pytest.raises(requests.RequestException):
        restarted.get('https://example.test/jobs')
    later.request.assert_not_called()
