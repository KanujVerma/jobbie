from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest
import requests

import main
from src.http import HTTPClient


def _make_args(config_path, *, workers=4, dry_run=True):
    return SimpleNamespace(
        config=str(config_path),
        company=None,
        dry_run=dry_run,
        verbose=False,
        firehose_first_run=False,
        summary_first_run=False,
        rerun_backfill=False,
        workers=workers,
    )


def _write_config(tmp_path, companies, *, delay=(0.0, 0.0)):
    import yaml

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"version": 2, "companies": {}, "alerted_urls": {}, "review_queue": {}}))
    cfg_path = tmp_path / "companies.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "defaults": {
            "state_path": str(state_path),
            "request_delay_seconds": list(delay),
            "public_feeds_manifest": None,
        },
        "filters": {},
        "companies": companies,
    }))
    return cfg_path, state_path


def test_distinct_hosts_fetch_concurrently_and_preserve_order(tmp_path, monkeypatch):
    companies = [
        {"name": f"Co{i}", "adapter": "generic_html", "enabled": True, "config": {"url": f"https://host{i}.example.test/jobs"}}
        for i in range(6)
    ]
    cfg_path, _ = _write_config(tmp_path, companies)
    lock = threading.Lock()
    active = 0
    max_active = 0
    completed = []

    class SlowAdapter:
        def __init__(self, company, config, http, browser=None):
            self.company = company
            self.config = config
            self.http = http
            self.complete_scan_evidence = True

        def fetch(self):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.2)
            with lock:
                active -= 1
                completed.append(self.company)
            return []

    monkeypatch.setattr(main, "ADAPTER_REGISTRY", {"generic_html": SlowAdapter})
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    start = time.monotonic()
    rc = main.do_run(_make_args(cfg_path, workers=4))
    elapsed = time.monotonic() - start
    assert rc == 0
    assert max_active >= 2
    assert elapsed < 0.9
    assert sorted(completed) == [f"Co{i}" for i in range(6)]


def test_same_host_companies_serialize_and_respect_polite_delay(tmp_path, monkeypatch):
    companies = [
        {"name": "Alpha", "adapter": "greenhouse", "enabled": True, "config": {"board_token": "alpha"}},
        {"name": "Beta", "adapter": "greenhouse", "enabled": True, "config": {"board_token": "beta"}},
        {"name": "Gamma", "adapter": "ashby", "enabled": True, "config": {"job_board_name": "gamma"}},
    ]
    cfg_path, _ = _write_config(tmp_path, companies, delay=(0.15, 0.15))
    lock = threading.Lock()
    events = []
    delays = []

    class StubResponse:
        status_code = 200
        headers = {}
        content = b"[]"

        def close(self):
            return None

    class RecordingHTTP(HTTPClient):
        def _send(self, method, url, kwargs):
            with self._state_lock:
                self.requests_started += 1
            self._session_local.requests_started = getattr(self._session_local, "requests_started", 0) + 1
            self._session_local.last_request_at = time.monotonic()
            return StubResponse()

        def polite_delay_for_host(self, host, min_s=2.0, max_s=4.0):
            with lock:
                delays.append((host, min_s, max_s))
            time.sleep(min_s)

    class SharedHostAdapter:
        def __init__(self, company, config, http, browser=None):
            self.company = company
            self.config = config
            self.http = http
            self.complete_scan_evidence = True

        def fetch(self):
            with lock:
                events.append(("start", self.company, time.monotonic()))
            self.http._send("GET", f"https://example.test/{self.company}", {})
            time.sleep(0.05)
            with lock:
                events.append(("end", self.company, time.monotonic()))
            return []

    monkeypatch.setattr(main, "ADAPTER_REGISTRY", {"greenhouse": SharedHostAdapter, "ashby": SharedHostAdapter})
    monkeypatch.setattr(main, "HTTPClient", RecordingHTTP)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    assert main.do_run(_make_args(cfg_path, workers=4)) == 0
    gh_events = [e[:2] for e in events if e[1] in ("Alpha", "Beta")]
    assert gh_events == [
        ("start", "Alpha"),
        ("end", "Alpha"),
        ("start", "Beta"),
        ("end", "Beta"),
    ]
    assert delays == [("boards-api.greenhouse.io", 0.15, 0.15)]


def test_concurrent_host_429_stops_same_host_without_racing_rate_state(tmp_path, monkeypatch):
    companies = [
        {"name": "A1", "adapter": "greenhouse", "enabled": True, "config": {"board_token": "a1"}},
        {"name": "A2", "adapter": "greenhouse", "enabled": True, "config": {"board_token": "a2"}},
        {"name": "B1", "adapter": "ashby", "enabled": True, "config": {"job_board_name": "b1"}},
    ]
    cfg_path, state_path = _write_config(tmp_path, companies)
    hits = []
    lock = threading.Lock()

    class StubResponse:
        def __init__(self, status_code, headers=None):
            self.status_code = status_code
            self.headers = headers or {}
            self.content = b"[]"

        def close(self):
            return None

        def iter_content(self, chunk_size=1024):
            yield self.content

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    class CooldownHTTP(HTTPClient):
        def _send(self, method, url, kwargs):
            with self._state_lock:
                self.requests_started += 1
            with lock:
                hits.append(url)
            if "boards-api.greenhouse.io" in url:
                return StubResponse(429, {"Retry-After": "120"})
            return StubResponse(200)

    class UrlAdapter:
        def __init__(self, company, config, http, browser=None):
            self.company = company
            self.config = config
            self.http = http
            self.complete_scan_evidence = True

        def fetch(self):
            if "board_token" in self.config:
                self.http.get(f"https://boards-api.greenhouse.io/v1/boards/{self.config['board_token']}/jobs")
            else:
                self.http.get(f"https://api.ashbyhq.com/posting-api/job-board/{self.config['job_board_name']}")
            return []

    monkeypatch.setattr(main, "ADAPTER_REGISTRY", {"greenhouse": UrlAdapter, "ashby": UrlAdapter})
    monkeypatch.setattr(main, "HTTPClient", CooldownHTTP)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    rc = main.do_run(_make_args(cfg_path, workers=4))
    assert rc == 0
    saved = json.loads(state_path.read_text())
    assert "boards-api.greenhouse.io" in saved.get("provider_rate_limit_until", {})
    gh_hits = [u for u in hits if "boards-api.greenhouse.io" in u]
    assert gh_hits == ["https://boards-api.greenhouse.io/v1/boards/a1/jobs"]
    assert "https://api.ashbyhq.com/posting-api/job-board/b1" in hits


def test_http_client_sessions_are_thread_local():
    client = HTTPClient(user_agent="test-agent")
    main_session = client.session
    worker_sessions = []

    def capture():
        worker_sessions.append(client.session)

    thread = threading.Thread(target=capture)
    thread.start()
    thread.join()
    assert len(worker_sessions) == 1
    assert worker_sessions[0] is not main_session
    assert len(client._worker_sessions) == 1
    client.close_worker_sessions()
    assert client._worker_sessions == []
    main_session.close()


@pytest.mark.parametrize("bad_workers", [0, -1, False, "bad"])
def test_workers_validation_rejects_invalid_values(tmp_path, bad_workers):
    cfg_path, _ = _write_config(tmp_path, [])
    with pytest.raises(ValueError, match="workers must be a positive integer"):
        main.do_run(_make_args(cfg_path, workers=bad_workers))


def test_company_host_key_matches_adapter_backends():
    assert main._company_host_key({"name": "R", "adapter": "recruitee", "config": {"board_slug": "Acme"}}) == "acme.recruitee.com"
    assert main._company_host_key({"name": "O1", "adapter": "oracle_careers", "config": {"careers_url": "https://careers.oracle.com/en/sites/CX_1"}}) == "eeho.fa.us2.oraclecloud.com"
    assert main._company_host_key({"name": "O2", "adapter": "oracle_careers", "config": {"base_url": "https://custom.fa.us6.oraclecloud.com"}}) == "custom.fa.us6.oraclecloud.com"
    assert main._company_host_key({"name": "Amz", "adapter": "amazon_jobs", "config": {"base_url": "https://alt.amazon.jobs"}}) == "alt.amazon.jobs"
    assert main._company_host_key({"name": "Apl", "adapter": "apple_jobs", "config": {"search_url": "https://alt.apple.com/search"}}) == "alt.apple.com"
    assert main._company_host_key({"name": "Bad", "adapter": "generic_html", "config": {"url": "https://[invalid"}}) == "generic_html:Bad"


def test_polite_delay_for_host_direct_and_failed_send(monkeypatch):
    client = HTTPClient(user_agent="test-agent")
    slept = []
    fallback = []
    monkeypatch.setattr("src.http.time.sleep", slept.append)
    monkeypatch.setattr(client, "polite_delay", lambda a, b: fallback.append((a, b)))

    client.polite_delay_for_host("missing.example.test", 0.5, 0.5)
    assert fallback == [(0.5, 0.5)]

    def fail_request(method, url, **kwargs):
        raise requests.ConnectionError("boom")

    monkeypatch.setattr(client.session, "request", fail_request)
    with pytest.raises(requests.ConnectionError):
        client._send("GET", "https://failing.example.test/jobs", {})
    assert "failing.example.test" in client._host_last_request
    client.polite_delay_for_host("failing.example.test", 0.5, 0.5)
    assert len(slept) == 1 and 0.0 < slept[0] <= 0.5
    client.close()


def test_concurrent_host_skips_delay_when_provider_is_held(tmp_path, monkeypatch):
    companies = [
        {"name": "Held1", "adapter": "greenhouse", "enabled": True, "config": {"board_token": "held1"}},
        {"name": "Held2", "adapter": "greenhouse", "enabled": True, "config": {"board_token": "held2"}},
        {"name": "Other", "adapter": "ashby", "enabled": True, "config": {"job_board_name": "other"}},
    ]
    cfg_path, state_path = _write_config(tmp_path, companies, delay=(0.15, 0.15))
    state = json.loads(state_path.read_text())
    state["provider_requests_pending"] = {"boards-api.greenhouse.io": True}
    state_path.write_text(json.dumps(state))
    delays = []
    lock = threading.Lock()

    class StubResponse:
        status_code = 200
        headers = {}
        content = b"[]"

        def close(self):
            return None

    class RecordingHTTP(HTTPClient):
        def _send(self, method, url, kwargs):
            with self._state_lock:
                self.requests_started += 1
            self._session_local.requests_started = getattr(self._session_local, "requests_started", 0) + 1
            self._session_local.last_request_at = time.monotonic()
            return StubResponse()

        def polite_delay_for_host(self, host, min_s=2.0, max_s=4.0):
            with lock:
                delays.append(host)

    class UrlAdapter:
        def __init__(self, company, config, http, browser=None):
            self.company = company
            self.config = config
            self.http = http
            self.complete_scan_evidence = True

        def fetch(self):
            if "board_token" in self.config:
                self.http.get(f"https://boards-api.greenhouse.io/v1/boards/{self.config['board_token']}/jobs")
            else:
                self.http._send("GET", "https://api.ashbyhq.com/posting-api/job-board/other", {})
            return []

    monkeypatch.setattr(main, "ADAPTER_REGISTRY", {"greenhouse": UrlAdapter, "ashby": UrlAdapter})
    monkeypatch.setattr(main, "HTTPClient", RecordingHTTP)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    assert main.do_run(_make_args(cfg_path, workers=4)) == 0
    assert "boards-api.greenhouse.io" not in delays


def test_omitted_workers_defaults_to_sequential(tmp_path, monkeypatch):
    companies = [
        {"name": f"Co{i}", "adapter": "generic_html", "enabled": True, "config": {"url": f"https://host{i}.example.test/jobs"}}
        for i in range(3)
    ]
    cfg_path, _ = _write_config(tmp_path, companies)
    lock = threading.Lock()
    active = 0
    max_active = 0

    class SequentialAdapter:
        def __init__(self, company, config, http, browser=None):
            self.company = company
            self.complete_scan_evidence = True

        def fetch(self):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return []

    args = SimpleNamespace(
        config=str(cfg_path),
        company=None,
        dry_run=True,
        verbose=False,
        firehose_first_run=False,
        summary_first_run=False,
        rerun_backfill=False,
    )
    monkeypatch.setattr(main, "ADAPTER_REGISTRY", {"generic_html": SequentialAdapter})
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    assert main.do_run(args) == 0
    assert max_active == 1


def test_cmd_daemon_rejects_invalid_workers_before_loop(tmp_path, monkeypatch):
    cfg_path, _ = _write_config(tmp_path, [])
    entered_loop = []
    monkeypatch.setattr(main, "run_loop", lambda *a, **kw: entered_loop.append(True))
    with pytest.raises(ValueError, match="workers must be a positive integer"):
        main.cmd_daemon(_make_args(cfg_path, workers=0))
    assert entered_loop == []
