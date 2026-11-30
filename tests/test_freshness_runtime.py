from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
import json

from src.models import Job
from src.config import Config
from src.storage import _empty_state, POLICY_VERSION


def test_only_new_appearance_after_complete_scan_reaches_guarded_delivery(tmp_path, monkeypatch):
    import main
    now = datetime.now(timezone.utc)
    job = Job(id='new', company='Acme', title='Engineer', location='US', department=None,
              category=None, url='https://example.com/job/new', source_platform='workday',
              posted_at=None, detected_at=now, raw_text='', role_type='unknown',
              priority='normal', matched_keywords=())
    rows = []
    class Adapter:
        complete_scan_evidence = True
        def __init__(self, *args, **kwargs): self.fetch_errors = []
        def fetch(self): yield from rows
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = now.isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    path.write_text(json.dumps(state))
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]},
                 filters={}, companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    sender = MagicMock()
    sender.send_job_alert.return_value = True
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', MagicMock())
    monkeypatch.setattr(main, 'Notifier', lambda _: sender)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda j, *args: (j, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/secret')
    args = SimpleNamespace(config='unused', dry_run=False)
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_not_called()
    rows.append(job)
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_called_once()
    call = sender.send_job_alert.call_args
    assert call.args == (job,)
    assert call.kwargs['freshness'].basis == 'observed'
    assert call.kwargs['guard']()
    saved = json.loads(path.read_text())
    assert saved['companies']['Acme']['seen_jobs']['new']['alerted'] is True
    assert saved['last_heartbeat']['complete_source_scans'] == 1


def test_unverified_adapter_success_does_not_establish_absence(tmp_path, monkeypatch):
    import main
    now = datetime.now(timezone.utc)
    item = Job(id='new', company='Acme', title='Engineer', location='US', department=None,
               category=None, url='https://example.com/job/new', source_platform='unknown',
               posted_at=None, detected_at=now, raw_text='', role_type='unknown',
               priority='normal', matched_keywords=())
    rows = []
    class Adapter:
        def __init__(self, *args, **kwargs): self.fetch_errors = []
        def fetch(self): yield from rows
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = now.isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    path.write_text(json.dumps(state))
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]},
                 filters={}, companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    sender = MagicMock()
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', MagicMock())
    monkeypatch.setattr(main, 'Notifier', lambda _: sender)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda j, *args: (j, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/secret')
    args = SimpleNamespace(config='unused', dry_run=False)
    assert main.do_run(args) == 0
    rows.append(item)
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_not_called()
    saved = json.loads(path.read_text())
    assert saved['last_heartbeat']['per_adapter_breakdown']['Acme']['freshness_scan_complete'] is False
    assert saved['last_heartbeat']['complete_source_scans'] == 0
