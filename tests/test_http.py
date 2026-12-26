"""Tests for HTTPClient retry behaviour in src/http.py."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import pytest
import requests
import responses

from src.database_state import StateConflict, StateOutcomeUnknown
from src.http import HTTPClient, ProviderHold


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
    session.auth = None
    session.request.side_effect = responses
    client.session = session
    return client, session


def test_workday_429_without_deadline_waits_one_hour_before_one_new_probe():
    state = {}
    client, session = make_client([make_resp(429), make_resp(200)])
    client.configure_rate_limit(state, lambda: None)
    url = 'https://sample.wd1.myworkdayjobs.com/jobs'
    with patch('src.http.time.time', return_value=1000), pytest.raises(requests.HTTPError):
        client.get(url)
    assert state['provider_rate_limit_until']['sample.wd1.myworkdayjobs.com'] == 4600
    assert session.request.call_count == 1
    restarted, later = make_client([make_resp(200)])
    restarted.configure_rate_limit(state, lambda: None)
    with patch('src.http.time.time', return_value=4599), pytest.raises(requests.RequestException):
        restarted.get(url)
    later.request.assert_not_called()
    with patch('src.http.time.time', return_value=4601):
        assert restarted.get(url).status_code == 200


def test_workday_probe_restarts_cooldown_and_honors_longer_provider_deadline():
    host = 'sample.wd1.myworkdayjobs.com'
    url = 'https://' + host + '/jobs'
    state = {}
    client, _ = make_client([make_resp(429)])
    client.configure_rate_limit(state, lambda: None)
    with patch('src.http.time.time', return_value=1000), pytest.raises(requests.HTTPError):
        client.get(url)
    later, session = make_client([make_resp(429, {'Retry-After': '7200'})])
    later.configure_rate_limit(state, lambda: None)
    with patch('src.http.time.time', return_value=4601), pytest.raises(requests.HTTPError):
        later.get(url)
    assert session.request.call_count == 1
    assert state['provider_rate_limit_until'][host] == 11801


def test_only_known_previous_workday_429s_receive_recovery_probe_deadlines():
    from src.http import recover_workday_probe_deadlines
    now = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
    earlier = (now - timedelta(minutes=10)).isoformat()
    host = 'sample.wd1.myworkdayjobs.com'
    pending = 'pending.wd1.myworkdayjobs.com'
    blocked = 'blocked.wd1.myworkdayjobs.com'
    state = {'provider_rate_limit_until': {host: 'unknown', pending: 'unknown', blocked: 'unknown', 'other.test': 'unknown'},
             'provider_requests_pending': {pending: True},
             'companies': {'A': {'last_error': 'HTTP 429', 'last_error_at': earlier},
                           'B': {'last_error': 'HTTP 429', 'last_error_at': earlier},
                           'C': {'last_error': 'RequestException', 'last_error_at': earlier}}}
    companies = [{'name': 'A', 'adapter': 'workday', 'config': {'base_url': 'https://' + host}},
                 {'name': 'B', 'adapter': 'workday', 'config': {'base_url': 'https://' + pending}},
                 {'name': 'C', 'adapter': 'workday', 'config': {'base_url': 'https://' + blocked}}]
    assert recover_workday_probe_deadlines(state, companies, now) == 2
    assert state['provider_rate_limit_until'][host] == (now + timedelta(minutes=50)).timestamp()
    assert state['provider_rate_limit_until'][pending] == 'unknown'
    assert state['provider_rate_limit_until'][blocked] == (now + timedelta(minutes=50)).timestamp()
    assert state['provider_rate_limit_until']['other.test'] == 'unknown'
    assert recover_workday_probe_deadlines(state, companies, now) == 0


def test_not_modified_is_allowed_only_for_explicit_conditional_get():
    client,session=make_client([make_resp(304)])
    assert client.get('https://example.com/feed',allow_not_modified=True).status_code==304
    assert 'allow_not_modified' not in session.request.call_args.kwargs
    client,_=make_client([make_resp(304)])
    with pytest.raises(requests.HTTPError):client.get('https://example.com/feed')
    client,_=make_client([make_resp(302)])
    with pytest.raises(requests.HTTPError):client.get('https://example.com/feed',allow_not_modified=True)


def test_workday_reports_pending_request_without_another_attempt():
    from src.adapters.workday import WorkdayAdapter

    host = 'sample.wd1.myworkdayjobs.com'
    client, session = make_client([])
    client.configure_rate_limit({'provider_requests_pending': {host: True}}, lambda: None)
    board = WorkdayAdapter('Sample', {'base_url': 'https://' + host, 'tenant': 'sample', 'site': 'External'}, client)

    assert list(board.fetch()) == []
    assert board.fetch_errors == ['Provider request outcome is unknown']
    session.request.assert_not_called()


@pytest.mark.parametrize(('headers', 'classification'), [
    ({}, 'missing'),
    ({'Retry-After': 'secret-invalid-value'}, 'invalid'),
    ({'Retry-After': '2'}, 'seconds=2.0'),
])
def test_workday_observation_stops_after_first_429_without_leaking_content(headers, classification, caplog):
    client, session = make_client([make_resp(200), make_resp(429, headers), make_resp(200)])
    state = {}
    client.configure_rate_limit(state, lambda: None)
    url = 'https://sample.wd1.myworkdayjobs.com/wday/cxs/private-path?token=synthetic-secret'
    with caplog.at_level('INFO'), patch('src.http.time.sleep') as sleep:
        client.post(url)
        with pytest.raises(requests.HTTPError):
            client.post(url)
    assert session.request.call_count == 2
    sleep.assert_not_called()
    assert 'request=1 status=200' in caplog.text
    assert 'request=2' in caplog.text and 'status=429' in caplog.text
    assert classification in caplog.text
    assert 'private-path' not in caplog.text
    assert 'synthetic-secret' not in caplog.text
    assert 'secret-invalid-value' not in caplog.text
    assert state['provider_rate_limit_until']['sample.wd1.myworkdayjobs.com'] is not None


def test_workday_zero_delay_does_not_reopen_host_during_same_run():
    client, session = make_client([make_resp(429, {'Retry-After': '0'}), make_resp(200)])
    with pytest.raises(requests.HTTPError):
        client.post('https://sample.wd1.myworkdayjobs.com/jobs')
    with pytest.raises(requests.RequestException):
        client.get('https://sample.wd1.myworkdayjobs.com/another')
    assert session.request.call_count == 1


def test_workday_real_transport_verbose_logging_omits_url(caplog, monkeypatch):
    import logging
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import urllib3.util.connection

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(429)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    worker.start()
    pool_logger = logging.getLogger('urllib3.connectionpool')
    monkeypatch.setattr(pool_logger, 'level', logging.DEBUG)
    connect = urllib3.util.connection.create_connection
    monkeypatch.setattr(urllib3.util.connection, 'create_connection',
                        lambda addr, *a, **kw: connect(('127.0.0.1', server.server_port), *a, **kw))
    try:
        with caplog.at_level(logging.DEBUG):
            client = HTTPClient('synthetic')
            client.session.trust_env = False
            try:
                with pytest.raises(requests.HTTPError):
                    client.get(f'http://sample.wd1.myworkdayjobs.com:{server.server_port}/private-path?token=synthetic-secret')
            finally:
                client.session.close()
        assert 'status=429' in caplog.text
        assert 'private-path' not in caplog.text
        assert 'synthetic-secret' not in caplog.text
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def test_http_client_keeps_a_stricter_transport_log_level(monkeypatch):
    import logging
    pool_logger = logging.getLogger('urllib3.connectionpool')
    monkeypatch.setattr(pool_logger, 'level', logging.ERROR)
    client = HTTPClient('synthetic')
    try:
        assert pool_logger.getEffectiveLevel() == logging.ERROR
    finally:
        client.session.close()


class TestRateLimitRetry:
    def test_workday_stops_after_429_and_blocks_further_requests_to_same_host(self):
        throttled = make_resp(429, {'Retry-After': '2'})
        client, session = make_client([throttled, make_resp(200)])
        with patch('src.http.time.sleep') as sleep:
            with pytest.raises(requests.HTTPError):
                client.post('https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/jobs')
            with pytest.raises(requests.RequestException):
                client.get('https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/detail')
        assert session.request.call_count == 1
        sleep.assert_not_called()

    def test_workday_throttle_does_not_block_other_hosts(self):
        client, session = make_client([make_resp(429), make_resp(200)])
        with pytest.raises(requests.HTTPError):
            client.post('https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/jobs')
        assert client.get('https://example.com/jobs').status_code == 200
        assert session.request.call_count == 2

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


@pytest.mark.parametrize("error", [OSError, StateConflict, SystemExit, KeyboardInterrupt])
def test_presend_write_abort_does_not_persist_a_false_hold(tmp_path, error):
    from src.storage import load_state, save_state

    path = str(tmp_path / "state.json")
    old_hold = {"other.test": True}
    initial = {
        "provider_requests_pending": old_hold.copy(),
        "provider_rate_limit_until": {"other.test": "unknown"},
    }
    save_state(initial, path)
    state = load_state(path, raise_on_corrupt=True, persist_migration=False)
    client, session = make_client([])

    def rejected_write():
        raise error("provider intent write rejected before dispatch")

    client.configure_rate_limit(state, rejected_write)
    with pytest.raises(error):
        client.get("https://example.test/jobs")
    session.request.assert_not_called()

    state["heartbeat_note"] = "scan continued"
    save_state(state, path)
    restarted_state = load_state(path, raise_on_corrupt=True, persist_migration=False)
    assert restarted_state["provider_requests_pending"] == old_hold
    assert restarted_state["provider_rate_limit_until"] == {"other.test": "unknown"}
    restarted, later = make_client([make_resp(200)])
    restarted.configure_rate_limit(restarted_state, lambda: None)
    assert restarted.get("https://example.test/jobs").status_code == 200
    later.request.assert_called_once()



def test_presend_unknown_commit_keeps_the_durable_marker(tmp_path):
    from src.storage import load_state, save_state

    path = str(tmp_path / "state.json")
    state = {}
    client, session = make_client([])

    def uncertain_write():
        save_state(state, path)
        raise StateOutcomeUnknown("intent write did not return a confirmed result")

    client.configure_rate_limit(state, uncertain_write)
    with pytest.raises(StateOutcomeUnknown):
        client.get("https://example.test/jobs")
    session.request.assert_not_called()

    restarted, later = make_client([])
    restarted.configure_rate_limit(load_state(path, raise_on_corrupt=True), lambda: None)
    with pytest.raises(requests.RequestException):
        restarted.get("https://example.test/jobs")
    later.request.assert_not_called()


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
def test_public_listing_reads_restart_after_timeout_without_an_indefinite_hold(monkeypatch):
    url = "https://aikidosecurity.recruitee.com/api/feeds/offers.xml"
    now = 2000000000
    monkeypatch.setattr("src.http.time.time", lambda: now)
    state = {}
    writes = []
    client, transport = make_client([requests.ReadTimeout("no response")])
    client.configure_rate_limit(state, lambda: writes.append(dict(state)), public_listing_reads=True)

    with pytest.raises(requests.ReadTimeout):
        client.get(url)
    assert transport.request.call_count == 1
    assert "provider_requests_pending" not in state
    assert state["provider_rate_limit_until"]["aikidosecurity.recruitee.com"] == now + 3600
    assert len(writes) == 1

    restarted, transport = make_client([make_resp(200)])
    restarted.configure_rate_limit(state, lambda: writes.append(dict(state)), public_listing_reads=True)
    with pytest.raises(ProviderHold):
        restarted.get(url)
    assert transport.request.call_count == 0
    now += 3600
    assert restarted.get(url).status_code == 200
    assert len(writes) == 1


@pytest.mark.parametrize("error", [requests.ConnectionError, requests.exceptions.ChunkedEncodingError])
def test_public_listing_stream_interruption_stops_same_host(monkeypatch, error):
    from src.adapters.public_board import PublicBoardError, read_public_body

    url = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
    now = 2000000000
    monkeypatch.setattr("src.http.time.time", lambda: now)
    state = {}
    writes = []
    response = make_resp(200)
    response.__enter__.return_value = response
    response.iter_content.side_effect = error("body interrupted")
    client, transport = make_client([response, make_resp(200)])
    client.configure_rate_limit(state, lambda: writes.append(1), public_listing_reads=True)

    with pytest.raises(PublicBoardError):
        read_public_body(client, url)
    assert state["provider_rate_limit_until"] == {"boards-api.greenhouse.io": now + 3600}
    assert writes == [1]
    with pytest.raises(ProviderHold):
        client.get(url.replace("/example/", "/other/"))
    assert transport.request.call_count == 1


@pytest.mark.parametrize("error", [requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError])
def test_buffered_listing_interruption_stops_same_host(monkeypatch, error):
    host = "api.smartrecruiters.com"
    url = f"https://{host}/v1/companies/WesternDigital/postings"
    now = 2000000000
    monkeypatch.setattr("src.http.time.time", lambda: now)
    client, transport = make_client([error("body interrupted"), make_resp(200)])
    state = {}
    writes = []
    client.configure_rate_limit(state, lambda: writes.append(1), public_listing_reads=True)

    with pytest.raises(error):
        client.get(url)
    assert state["provider_rate_limit_until"] == {host: now + 3600}
    assert writes == [1]
    with pytest.raises(ProviderHold):
        client.get(url.replace("WesternDigital", "sandisk"))
    assert transport.request.call_count == 1


def test_buffered_listing_keeps_retry_header_without_reading_a_broken_error_body(monkeypatch):
    host = "api.smartrecruiters.com"
    url = f"https://{host}/v1/companies/WesternDigital/postings"
    now = 2000000000
    monkeypatch.setattr("src.http.time.time", lambda: now)
    client, transport = make_client([])
    state = {}
    client.configure_rate_limit(state, lambda: None, public_listing_reads=True)
    response = make_resp(429, {"Retry-After": "7200"})
    response.iter_content.side_effect = requests.exceptions.ChunkedEncodingError("body interrupted")

    def read_listing(*args, stream=False, **kwargs):
        if not stream:
            response.iter_content()
        return response

    transport.request.side_effect = read_listing
    with pytest.raises(requests.HTTPError):
        client.get(url)
    assert state["provider_rate_limit_until"] == {host: now + 7200}
    response.iter_content.assert_not_called()


def test_public_listing_reads_do_not_write_for_success_or_definitive_server_retry(monkeypatch):
    monkeypatch.setattr("src.http.time.sleep", lambda seconds: None)
    url = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
    client, transport = make_client([make_resp(503), make_resp(200), make_resp(304)])
    writes = []
    client.configure_rate_limit({}, lambda: writes.append(1), public_listing_reads=True)

    assert client.get(url).status_code == 200
    assert client.get(url, allow_not_modified=True).status_code == 304
    assert transport.request.call_count == 3
    assert writes == []


def test_public_listing_429_stops_this_scan_and_keeps_longer_provider_deadline(monkeypatch):
    now = 2000000000
    monkeypatch.setattr("src.http.time.time", lambda: now)
    url = "https://api.ashbyhq.com/posting-api/job-board/example"
    client, transport = make_client([make_resp(429, {"Retry-After": "7200"})])
    state = {}
    writes = []
    client.configure_rate_limit(state, lambda: writes.append(1), public_listing_reads=True)

    with pytest.raises(requests.HTTPError):
        client.get(url)
    assert state["provider_rate_limit_until"]["api.ashbyhq.com"] == now + 7200
    assert len(writes) == transport.request.call_count == 1
    now += 7200
    with pytest.raises(ProviderHold):
        client.get(url)


def test_public_listing_refusal_is_durable_and_keeps_unrelated_boards_available():
    failed = "https://boards-api.greenhouse.io/v1/boards/denied/jobs"
    allowed = "https://boards-api.greenhouse.io/v1/boards/other/jobs"
    client, transport = make_client([make_resp(403)])
    state = {}
    client.configure_rate_limit(state, lambda: None, public_listing_reads=True)
    with pytest.raises(requests.HTTPError):
        client.get(failed)
    assert transport.request.call_count == 1

    restarted, transport = make_client([make_resp(200)])
    restarted.configure_rate_limit(state, lambda: None)
    with pytest.raises(ProviderHold):
        restarted.get(failed)
    assert restarted.get(allowed).status_code == 200
    assert transport.request.call_count == 1


def test_public_listing_mode_keeps_legacy_host_markers_and_unrelated_routes():
    host = "api.ashbyhq.com"
    url = "https://api.ashbyhq.com/posting-api/job-board/example"
    state = {"provider_requests_pending": {host: False}}
    client, transport = make_client([make_resp(200)])
    writes = []
    client.configure_rate_limit(state, lambda: writes.append(1), public_listing_reads=True)
    with pytest.raises(ProviderHold):
        client.get(url)
    assert state["provider_requests_pending"] == {host: False}
    assert transport.request.call_count == 0
    assert client.post("https://other.example/private").status_code == 200
    assert len(writes) == 2


def test_inter_company_pacing_skips_distinct_hosts_and_last_company(tmp_path, monkeypatch):
    import main
    from src.config import Config
    from tests.test_delivery_uncertainty import setup_run

    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    client, _ = make_client([make_resp(200), make_resp(200), make_resp(200)])
    monkeypatch.setattr(main, "HTTPClient", lambda **_: client)
    sleeps = []
    monkeypatch.setattr(client, "polite_delay", lambda lo, hi: sleeps.append((lo, hi)))

    class FakeAdapter:
        complete_scan_evidence = True

        def __init__(self, name, config, http, **kwargs):
            self.name = name
            self.http = http

        def fetch(self):
            self.http.requests_started += 1
            if self.name == "A":
                self.http._request_hosts.add("a.example")
            elif self.name in ("B", "C"):
                self.http._request_hosts.add("api.ashbyhq.com")
            return iter(())

    cfg = Config(
        defaults={"state_path": str(source), "request_delay_seconds": [2, 4]},
        filters={},
        companies=[
            {"name": "A", "adapter": "greenhouse", "config": {"board_token": "a"}},
            {"name": "B", "adapter": "ashby", "config": {"board_name": "b"}},
            {"name": "C", "adapter": "ashby", "config": {"board_name": "c"}},
        ],
    )
    monkeypatch.setattr(main, "load_config", lambda _: cfg)
    monkeypatch.setattr(
        main,
        "ADAPTER_REGISTRY",
        {"greenhouse": FakeAdapter, "ashby": FakeAdapter},
    )
    assert main.do_run(args) == 0
    assert len(sleeps) == 1


def test_known_alerted_url_short_circuits_database_identity_lookup(tmp_path, monkeypatch):
    from dataclasses import replace
    from tests.test_database_screening_integration import prepare

    main, source, _, item, sender, args, _, legacy_store, _, gate = prepare(tmp_path, monkeypatch)
    legacy_store.db.close()
    from src.atomic_state_prototype import AtomicState
    import sqlite3

    db = sqlite3.connect(tmp_path / "atomic.db", isolation_level=None)
    AtomicState.initialize_from_legacy(db, source)
    store = AtomicState(db)
    sender.send_job_alert.return_value = True
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert sender.send_job_alert.call_count == 1

    duplicate_id_item = replace(item, id="b")

    class DuplicateUrlAdapter:
        complete_scan_evidence = True

        def __init__(self, *a, **kw):
            pass

        def fetch(self):
            return iter([duplicate_id_item])

    monkeypatch.setitem(main.ADAPTER_REGISTRY, "stub", DuplicateUrlAdapter)
    candidate_counts = []
    real_classify = main.classify_jobs

    def spy_classify(*a, **kw):
        result = real_classify(*a, **kw)
        candidate_counts.append(len(result))
        return result

    monkeypatch.setattr(main, "classify_jobs", spy_classify)
    calls = []
    real_identity = store.identity

    def spy(url):
        calls.append(url)
        return real_identity(url)

    monkeypatch.setattr(store, "identity", spy)
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert candidate_counts == [1]
    assert calls == []
    assert sender.send_job_alert.call_count == 1
    db.close()


def test_host_pacing_tracks_elapsed_time_and_resets():
    client, _ = make_client([make_resp(200)])
    with patch("src.http.time.monotonic", return_value=10.0):
        client.get("https://api.ashbyhq.com/posting-api/job-board/acme")
    assert client.drain_request_hosts() == {"api.ashbyhq.com"}
    assert client.drain_request_hosts() == set()
    with patch("src.http.time.monotonic", return_value=11.0), patch("src.http.random.uniform", return_value=3.0):
        assert client.delay_needed_for_host("api.ashbyhq.com", 2.0, 4.0) == pytest.approx(2.0)
        assert client.delay_needed_for_host("boards-api.greenhouse.io", 2.0, 4.0) == 0.0
    client.reset_host_pacing()
    assert client.delay_needed_for_host("api.ashbyhq.com", 2.0, 4.0) == 0.0
