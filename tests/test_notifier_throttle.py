"""Tests for TokenBucket and Notifier in src/notifier.py."""
from __future__ import annotations
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.notifier import TokenBucket, Notifier, DeliveryUncertain
from src.models import Job

_NOW = datetime(2026, 5, 6, 12, 0, 0, tzinfo=timezone.utc)


def make_job(**kwargs) -> Job:
    defaults = dict(
        id="test-job-1",
        company="Acme",
        title="Software Engineering Intern",
        location="San Francisco, CA",
        department="Engineering",
        category="Software",
        url="https://example.com/job/1",
        source_platform="workday",
        posted_at=None,
        detected_at=_NOW,
        raw_text="software engineering intern san francisco ca",
        role_type="internship",
        priority="preferred",
        matched_keywords=("intern", "software"),
    )
    defaults.update(kwargs)
    return Job(**defaults)


# ---------------------------------------------------------------------------
# TokenBucket tests
# ---------------------------------------------------------------------------

class TestTokenBucket:
    def test_bucket_starts_full_can_consume_immediately(self):
        bucket = TokenBucket(rate=4.0, capacity=8.0)
        start = time.monotonic()
        # Should be able to consume 8 tokens immediately (bucket starts full)
        for _ in range(8):
            bucket.consume(1.0)
        elapsed = time.monotonic() - start
        assert elapsed < 1.0, f"Consuming 8 tokens from full bucket took too long: {elapsed:.2f}s"

    def test_consuming_faster_than_rate_blocks(self, monkeypatch):
        """Consuming 12 tokens at 4/sec should take ~1 second (4 immediate, 8 after refill)."""
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        monkeypatch.setattr("src.notifier.time.monotonic", fake_monotonic)
        monkeypatch.setattr("src.notifier.time.sleep", fake_sleep)
        bucket = TokenBucket(rate=4.0, capacity=8.0)
        start = clock[0]
        for _ in range(12):  # 8 from full capacity + 4 more = ~1s wait
            bucket.consume(1.0)
        elapsed = clock[0] - start
        # Should have blocked for at least ~0.8s (some slack for CI)
        assert elapsed >= 0.8, f"Expected blocking but elapsed only {elapsed:.2f}s"

    def test_tokens_refill_over_time(self, monkeypatch):
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        monkeypatch.setattr("src.notifier.time.monotonic", fake_monotonic)
        monkeypatch.setattr("src.notifier.time.sleep", fake_sleep)
        bucket = TokenBucket(rate=4.0, capacity=8.0)
        # Drain the bucket
        for _ in range(8):
            bucket.consume(1.0)
        # Wait enough for 2 tokens to refill
        clock[0] += 0.6
        # Should be able to consume 2 quickly
        start = clock[0]
        bucket.consume(1.0)
        bucket.consume(1.0)
        elapsed = clock[0] - start
        assert elapsed == 0.0

    def test_custom_capacity(self):
        bucket = TokenBucket(rate=10.0, capacity=3.0)
        start = time.monotonic()
        for _ in range(3):
            bucket.consume(1.0)
        elapsed = time.monotonic() - start
        assert elapsed < 0.5


# ---------------------------------------------------------------------------
# Notifier tests (mocked HTTP)
# ---------------------------------------------------------------------------

class TestNotifierSendJobAlert:
    def test_redirect_is_neither_followed_nor_acknowledged(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                paths.append(self.path)
                self.send_response(307 if self.path == '/webhook?wait=true' else 204)
                if self.path == '/webhook?wait=true':
                    self.send_header('Location', '/other')
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        try:
            notifier = Notifier(f'http://127.0.0.1:{server.server_port}/webhook')
            with pytest.raises(DeliveryUncertain):
                notifier.send_job_alert(make_job())
            assert paths == ['/webhook?wait=true']
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_redirect_after_rate_limit_is_not_acknowledged(self):
        limited = MagicMock(status_code=429, headers={'retry-after': '0'})
        redirect = MagicMock(status_code=307, ok=True)
        with patch('src.notifier.requests.post', side_effect=[limited, redirect]) as post:
            with patch('src.notifier.time.sleep'):
                assert Notifier('https://example.test/webhook').send_summary('t', 'd') is False
        assert all(call.kwargs['allow_redirects'] is False for call in post.call_args_list)

    def test_success_returns_true(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": "12345"}
        mock_resp.ok = True

        with patch("src.notifier.requests.post", return_value=mock_resp) as mock_post:
            notifier = Notifier("https://discord.com/api/webhooks/test/token")
            job = make_job()
            result = notifier.send_job_alert(job)

        assert result is True
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["headers"]["User-Agent"].startswith("DiscordBot (")
        assert mock_post.call_args.args[0].endswith("?wait=true")

    @pytest.mark.parametrize("status,body", [(204, None), (200, {}), (200, {"id": "invalid"})])
    def test_missing_receipt_leaves_delivery_uncertain(self, status, body):
        response = MagicMock(status_code=status)
        response.json.return_value = body
        with patch("src.notifier.requests.post", return_value=response) as post:
            notifier = Notifier("https://example.test/hook?thread_id=321&wait=false")
            with pytest.raises(DeliveryUncertain):
                notifier.send_job_alert(make_job())
        assert post.call_args.args[0].endswith("?thread_id=321&wait=true")

    def test_embed_title_contains_company(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": "12345"}
        mock_resp.ok = True

        captured = {}
        def capture_post(url, json=None, **kwargs):
            captured["payload"] = json
            return mock_resp

        with patch("src.notifier.requests.post", side_effect=capture_post):
            notifier = Notifier("https://discord.com/api/webhooks/test/token")
            job = make_job(company="Acme Corp", priority="normal")
            notifier.send_job_alert(job)

        embed = captured["payload"]["embeds"][0]
        assert "Acme Corp" in embed["title"]

    def test_embed_description_is_job_title(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": "12345"}
        mock_resp.ok = True

        captured = {}
        def capture_post(url, json=None, **kwargs):
            captured["payload"] = json
            return mock_resp

        with patch("src.notifier.requests.post", side_effect=capture_post):
            notifier = Notifier("https://discord.com/api/webhooks/test/token")
            job = make_job(title="Data Engineering Intern")
            notifier.send_job_alert(job)

        embed = captured["payload"]["embeds"][0]
        assert embed["title"].startswith("Data Engineering Intern")

    def test_preferred_priority_appended_to_title(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": "12345"}
        mock_resp.ok = True

        captured = {}
        def capture_post(url, json=None, **kwargs):
            captured["payload"] = json
            return mock_resp

        with patch("src.notifier.requests.post", side_effect=capture_post):
            notifier = Notifier("https://discord.com/api/webhooks/test/token")
            job = make_job(priority="preferred", location="San Francisco, CA")
            notifier.send_job_alert(job)

        embed = captured["payload"]["embeds"][0]
        assert "San Francisco, CA" in embed["description"]

    def test_http_500_is_delivery_uncertain(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.ok = False
        mock_resp.text = "Internal Server Error"

        with patch("src.notifier.requests.post", return_value=mock_resp):
            notifier = Notifier("https://discord.com/api/webhooks/test/token")
            job = make_job()
            with pytest.raises(DeliveryUncertain):
                notifier.send_job_alert(job)

    def test_429_retries_once(self):
        """On 429, should sleep retry-after and retry once."""
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.ok = False
        resp_429.headers = {"retry-after": "0.01"}

        resp_200 = MagicMock()
        resp_200.json.return_value = {"id": "12345"}
        resp_200.status_code = 200
        resp_200.ok = True

        call_count = {"n": 0}

        def side_effect(url, json=None, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return resp_429
            return resp_200

        with patch("src.notifier.requests.post", side_effect=side_effect):
            with patch("src.notifier.time.sleep"):  # don't actually sleep
                notifier = Notifier("https://discord.com/api/webhooks/test/token")
                job = make_job()
                result = notifier.send_job_alert(job)

        assert result is True
        assert call_count["n"] == 2

    def test_request_exception_is_delivery_uncertain(self):
        import requests as req_lib

        with patch("src.notifier.requests.post", side_effect=req_lib.RequestException("conn failed")):
            notifier = Notifier("https://discord.com/api/webhooks/test/token")
            job = make_job()
            with pytest.raises(DeliveryUncertain):
                notifier.send_job_alert(job)


class TestNotifierSendSummary:
    def test_success_returns_true(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": "12345"}
        mock_resp.ok = True

        with patch("src.notifier.requests.post", return_value=mock_resp):
            notifier = Notifier("https://discord.com/api/webhooks/test/token")
            result = notifier.send_summary("Test Title", "Test body")

        assert result is True

    def test_embed_has_correct_title_and_description(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": "12345"}
        mock_resp.ok = True

        captured = {}
        def capture_post(url, json=None, **kwargs):
            captured["payload"] = json
            return mock_resp

        with patch("src.notifier.requests.post", side_effect=capture_post):
            notifier = Notifier("https://discord.com/api/webhooks/test/token")
            notifier.send_summary("My Title", "My Description")

        embed = captured["payload"]["embeds"][0]
        assert embed["title"] == "My Title"
        assert embed["description"] == "My Description"


# ---------------------------------------------------------------------------
# Timestamp formatting — 12-hour clock (requested 2026-08-20)
# ---------------------------------------------------------------------------

class TestTwelveHourTimestamps:
    def test_observation_has_twelve_hour_clock(self):
        from src.notifier import build_job_embed
        fields = {f["name"]: f["value"] for f in build_job_embed(make_job())["fields"]}
        assert fields["Observed by Jobbie"] == "2026-05-06 7:00 AM CDT"

    def test_utc_fallback(self):
        from src.notifier import build_job_embed
        with patch.dict("sys.modules", {"zoneinfo": None}):
            fields = {f["name"]: f["value"] for f in build_job_embed(make_job())["fields"]}
        assert fields["Observed by Jobbie"] == "2026-05-06 12:00 PM UTC"


class TestEmbedTitleLength:
    """Discord rejects an embed title over 256 characters with HTTP 400.

    The title appends the full location for preferred-priority jobs, and the
    Microsoft PCSX adapter joins up to 8 sites with "; " — measured max 290
    chars on the live corpus, with 9 of 207 postings producing a title over the
    limit. A 400 means the send fails, mark_alerted never runs, and the job
    re-fires every 15 minutes for the whole 48h freshness window (~192 failed
    sends). Same failure mode the adapter already guards for an empty URL.
    """

    DISCORD_TITLE_MAX = 256

    @staticmethod
    def _title_for(job) -> str:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"id": "12345"}
        mock_resp.ok = True
        captured = {}

        def capture_post(url, json=None, **kwargs):
            captured["payload"] = json
            return mock_resp

        with patch("src.notifier.requests.post", side_effect=capture_post):
            Notifier("https://discord.com/api/webhooks/test/token").send_job_alert(job)
        return captured["payload"]["embeds"][0]["title"]

    def test_long_location_does_not_overflow_the_title(self):
        """A real 8-site Microsoft posting shape."""
        location = "; ".join(
            f"United States, {state}, {city}" for state, city in [
                ("Washington", "Redmond"), ("California", "Mountain View"),
                ("New York", "New York City"), ("Georgia", "Atlanta"),
                ("Texas", "Austin"), ("Massachusetts", "Cambridge"),
                ("Illinois", "Chicago"), ("North Carolina", "Charlotte"),
            ]
        )
        assert len(location) > 256, "test fixture must actually be long"
        title = self._title_for(make_job(location=location, priority="preferred"))
        assert len(title) <= self.DISCORD_TITLE_MAX, f"{len(title)} chars: {title!r}"

    def test_truncated_title_still_names_the_company(self):
        """Truncation must not eat the information the reader needs first."""
        location = "; ".join(["United States, Washington, Redmond"] * 12)
        title = self._title_for(
            make_job(company="Microsoft", location=location, priority="preferred")
        )
        assert "Microsoft" in title
        assert len(title) <= self.DISCORD_TITLE_MAX

    def test_long_title_is_visibly_truncated(self):
        title = self._title_for(make_job(title="Engineer " * 80, company="Acme"))
        assert "…" in title
        assert "Acme" in title
        assert len(title) <= self.DISCORD_TITLE_MAX

    def test_location_is_in_description(self):
        from src.notifier import build_job_embed
        embed = build_job_embed(make_job(location="Redmond, WA"))
        assert "Redmond, WA" in embed["description"]


def test_discord_429_blocks_all_messages_across_runs_until_deadline(monkeypatch):
    import copy
    import src.notifier as module
    now = [1_000_000.0]
    monkeypatch.setattr(module.time, 'time', lambda: now[0])
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    limited = MagicMock(status_code=429, ok=False, headers={'retry-after': '3600'})
    post = MagicMock(return_value=limited)
    monkeypatch.setattr(module.requests, 'post', post)
    state = {}
    snapshots = []
    first = Notifier('https://example.com/hook')
    first.configure_rate_limit(state, lambda: snapshots.append(copy.deepcopy(state)))
    assert not first.send_summary('one', 'one')
    assert snapshots
    assert not first.send_summary('two', 'two')
    later = Notifier('https://example.com/hook')
    later.configure_rate_limit(copy.deepcopy(snapshots[-1]), lambda: None)
    now[0] += 3599
    assert not later.send_summary('three', 'three')
    assert post.call_count == 1
    now[0] += 1
    post.return_value = MagicMock(status_code=200, ok=True)
    post.return_value.json.return_value = {"id": "12345"}
    assert later.send_summary('four', 'four')
    assert post.call_count == 2


def test_second_429_persists_new_deadline(monkeypatch):
    import copy
    import src.notifier as module
    now = [1_000_000.0]
    monkeypatch.setattr(module.time, 'time', lambda: now[0])
    monkeypatch.setattr(module.time, 'sleep', lambda delay: now.__setitem__(0, now[0] + delay))
    first = MagicMock(status_code=429, ok=False, headers={'retry-after': '1'})
    second = MagicMock(status_code=429, ok=False, headers={'retry-after': '3600'})
    post = MagicMock(side_effect=[first, second])
    monkeypatch.setattr(module.requests, 'post', post)
    saved = []
    state = {}
    notifier = Notifier('https://example.com/hook')
    notifier.configure_rate_limit(state, lambda: saved.append(copy.deepcopy(state)))
    assert not notifier.send_summary('test', 'test')
    assert post.call_count == 2
    assert saved[-1]['discord_rate_limit_until'] == now[0] + 3600
    assert not notifier.send_summary('again', 'again')
    assert post.call_count == 2


def test_discord_429_without_valid_delay_fails_closed(monkeypatch):
    import src.notifier as module
    response = MagicMock(status_code=429, ok=False, headers={})
    response.json.return_value = {'retry_after': 'invalid'}
    post = MagicMock(return_value=response)
    monkeypatch.setattr(module.requests, 'post', post)
    state = {}
    notifier = Notifier('https://example.com/hook')
    notifier.configure_rate_limit(state, lambda: None)
    assert not notifier.send_summary('test', 'test')
    assert state['discord_rate_limit_until'] == 'unknown'
    assert not notifier.send_summary('again', 'again')
    post.assert_called_once()


def test_discord_429_body_deadline_and_persistence_failure_stop_send(monkeypatch):
    import pytest
    import src.notifier as module
    monkeypatch.setattr(module.time, 'time', lambda: 1000.0)
    response = MagicMock(status_code=429, ok=False, headers={})
    response.json.return_value = {'retry_after': 45.5}
    post = MagicMock(return_value=response)
    monkeypatch.setattr(module.requests, 'post', post)
    state = {}
    saves = []
    def fail_save():
        saves.append(dict(state))
        if len(saves) == 2:
            raise OSError('save failed')
    notifier = Notifier('https://example.com/hook')
    notifier.configure_rate_limit(state, fail_save)
    with pytest.raises(OSError):
        notifier.send_summary('test', 'test')
    assert state['discord_rate_limit_until'] == 1045.5
    assert saves[0]['discord_request_pending'] is True
    assert not notifier.send_summary('again', 'again')
    post.assert_called_once()


def test_discord_crash_after_post_blocks_other_messages_after_restart(monkeypatch):
    import copy
    import pytest
    import src.notifier as module
    snapshots = []
    state = {}
    notifier = Notifier('https://example.com/hook')
    notifier.configure_rate_limit(state, lambda: snapshots.append(copy.deepcopy(state)))
    post = MagicMock(side_effect=SystemExit('crash'))
    monkeypatch.setattr(module.requests, 'post', post)
    with pytest.raises(SystemExit):
        notifier.send_summary('test', 'test')
    assert snapshots
    restored = Notifier('https://example.com/hook')
    restored.configure_rate_limit(copy.deepcopy(snapshots[-1]), lambda: None)
    assert not restored.send_summary('different', 'different')
    assert post.call_count == 1


def test_discord_failed_presend_persistence_blocks_post(monkeypatch):
    import pytest
    import src.notifier as module
    post = MagicMock()
    monkeypatch.setattr(module.requests, 'post', post)
    notifier = Notifier('https://example.com/hook')
    def fail_save(): raise OSError('save failed')
    notifier.configure_rate_limit({}, fail_save)
    with pytest.raises(OSError):
        notifier.send_summary('test', 'test')
    post.assert_not_called()


def test_discord_test_command_obeys_existing_scanner_cooldown(tmp_path, monkeypatch):
    import json
    import time
    from types import SimpleNamespace
    import main
    from src.config import Config
    from src.storage import _empty_state
    import src.notifier as module
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['discord_rate_limit_until'] = time.time() + 3600
    path.write_text(json.dumps(state))
    monkeypatch.setattr(main, 'load_dotenv', lambda: None)
    monkeypatch.setattr(main, 'load_config', lambda _: Config(defaults={'state_path': str(path)}, filters={}, companies=[]))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/hook')
    post = MagicMock()
    monkeypatch.setattr(module.requests, 'post', post)
    assert main.cmd_test_discord(SimpleNamespace(config='unused')) == 1
    post.assert_not_called()
