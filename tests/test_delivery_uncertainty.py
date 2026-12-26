import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from src.config import Config
from src.freshness import observe_scan, source_key
from src.models import Job
from src.notifier import DeliveryUncertain, Notifier
from src.storage import POLICY_VERSION, _empty_state


def test_http_timeout_or_server_error_is_an_uncertain_job_delivery(monkeypatch):
    import src.notifier as module
    job = Job(id='a', company='Acme', title='Engineer', location='US', department=None,
              category=None, url='https://example.com/job/a', source_platform='workday',
              posted_at=None, detected_at=datetime.now(timezone.utc), raw_text='',
              role_type='unknown', priority='normal', matched_keywords=())
    monkeypatch.setattr(module.requests, 'post', MagicMock(side_effect=requests.Timeout('secret')))
    with pytest.raises(DeliveryUncertain):
        Notifier('https://example.com/hook').send_job_alert(job)
    monkeypatch.setattr(module.requests, 'post', MagicMock(return_value=MagicMock(status_code=503, ok=False)))
    with pytest.raises(DeliveryUncertain):
        Notifier('https://example.com/hook').send_job_alert(job)


def setup_run(tmp_path, monkeypatch):
    import main
    now = datetime.now(timezone.utc)
    item = Job(id='a', company='Acme', title='Engineer', location='US', department=None,
               category=None, url='https://example.com/job/a', source_platform='workday',
               posted_at=None, detected_at=now, raw_text='', role_type='unknown',
               priority='normal', matched_keywords=())
    class Adapter:
        complete_scan_evidence = True
        def __init__(self, *args, **kwargs): self.fetch_errors = []
        def fetch(self): yield item
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = now.isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]},
                 filters={}, companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    baseline = now - timedelta(minutes=2)
    observe_scan(state, source_key(cfg.companies[0]), [], baseline, baseline, complete=True)
    path.write_text(json.dumps(state))
    sender = MagicMock()
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', MagicMock())
    monkeypatch.setattr(main, 'Notifier', lambda _: sender)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda j, *args: (j, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/secret')
    return main, path, item, sender, SimpleNamespace(config='unused', dry_run=False)


def test_uncertain_delivery_is_persisted_before_send_and_not_retried(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    def ambiguous(*args, **kwargs):
        persisted = json.loads(path.read_text())
        assert persisted['delivery_attempts'][item.url]['status'] == 'uncertain'
        raise DeliveryUncertain('delivery outcome unknown')
    sender.send_job_alert.side_effect = ambiguous
    assert main.do_run(args) == 0
    assert sender.send_job_alert.call_count == 1
    assert json.loads(path.read_text())['delivery_attempts'][item.url]['status'] == 'uncertain'
    assert main.do_run(args) == 0
    assert sender.send_job_alert.call_count == 1


def test_no_send_if_attempt_cannot_be_persisted(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    monkeypatch.setattr(main, 'save_state', MagicMock(side_effect=OSError('disk failed')))
    assert main.do_run(args) == 1
    sender.send_job_alert.assert_not_called()


def test_confirmed_send_with_ack_save_failure_remains_uncertain(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    real_save = main.save_state
    def fail_ack(state, target):
        if state.get('companies', {}).get('Acme', {}).get('seen_jobs', {}).get('a', {}).get('alerted'):
            raise OSError('ack save failed')
        real_save(state, target)
    sender.send_job_alert.return_value = True
    monkeypatch.setattr(main, 'save_state', fail_ack)
    assert main.do_run(args) == 1
    assert json.loads(path.read_text())['delivery_attempts'][item.url]['status'] == 'uncertain'
    monkeypatch.setattr(main, 'save_state', real_save)
    assert main.do_run(args) == 0
    assert sender.send_job_alert.call_count == 1


def test_explicit_rejection_can_retry_when_still_fresh(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    sender.send_job_alert.side_effect = [False, True]
    assert main.do_run(args) == 0
    assert item.url not in json.loads(path.read_text())['delivery_attempts']
    assert main.do_run(args) == 0
    assert sender.send_job_alert.call_count == 2
    assert json.loads(path.read_text())['companies']['Acme']['seen_jobs']['a']['alerted'] is True


def test_long_discord_limit_survives_scanner_restart(tmp_path, monkeypatch):
    import src.notifier as notifier_module
    main, path, item, _sender, args = setup_run(tmp_path, monkeypatch)
    monkeypatch.setattr(main, 'Notifier', notifier_module.Notifier)
    response = MagicMock(status_code=429, ok=False, headers={'retry-after': '3600'})
    post = MagicMock(return_value=response)
    monkeypatch.setattr(notifier_module.requests, 'post', post)
    assert main.do_run(args) == 0
    saved = json.loads(path.read_text())
    assert saved['discord_rate_limit_until'] > notifier_module.time.time() + 3500
    assert not saved['companies']['Acme']['seen_jobs']['a']['alerted']
    assert main.do_run(args) == 0
    post.assert_called_once()


@pytest.mark.parametrize('status', [304, 307])
def test_redirect_does_not_forward_alert_or_acknowledge_it(tmp_path, monkeypatch, status):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    requests_seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            requests_seen.append(self.path)
            if self.path == '/webhook?wait=true':
                self.send_response(status)
                if status == 307:
                    self.send_header('Location', '/redirected')
            else:
                self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    try:
        main, path, item, _, args = setup_run(tmp_path, monkeypatch)
        monkeypatch.setattr(main, 'Notifier', Notifier)
        monkeypatch.setenv('DISCORD_WEBHOOK_URL', f'http://127.0.0.1:{server.server_port}/webhook')
        assert main.do_run(args) == 0
        saved = json.loads(path.read_text())
        assert requests_seen == ['/webhook?wait=true']
        assert saved['delivery_attempts'][item.url]['status'] == 'uncertain'
        assert not saved['companies']['Acme']['seen_jobs']['a']['alerted']
        assert main.do_run(args) == 0
        assert requests_seen == ['/webhook?wait=true']
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
