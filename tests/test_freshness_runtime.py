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


def test_workday_shifted_page_never_alerts_omitted_old_job(tmp_path, monkeypatch):
    """Equal counts and unique IDs cannot make changing offset pages a snapshot."""
    import main
    from src.adapters.workday import WorkdayAdapter
    now = datetime.now(timezone.utc)
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = now.isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    path.write_text(json.dumps(state))
    legacy_ack = {'alerted_at': now.isoformat(), 'company': 'Acme', 'job_id': 'legacy-id'}
    state['alerted_urls'] = {'https://example.com/job/acknowledged': legacy_ack}
    path.write_text(json.dumps(state))
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': 'Acme', 'adapter': 'workday', 'config': {
                     'base_url': 'https://example.myworkdayjobs.com', 'tenant': 'example',
                     'site': 'External', 'fetch_details': False}}])
    def posting(number):
        return {'title': f'Software Engineer {number}', 'externalPath': f'/job/US/Engineer_JR{10000 + number}',
                'locationsText': 'United States', 'postedOn': 'Posted Today',
                'bulletFields': [f'JR{10000 + number}']}
    def page(ids):
        response = MagicMock(status_code=200)
        response.json.return_value = {'total': 40, 'jobPostings': [posting(i) for i in ids]}
        return response
    http = MagicMock()
    http.post.side_effect = [page(range(1, 21)), page(list(range(22, 41)) + [41]),
                             page(range(1, 21)), page(range(21, 41))]
    sender = MagicMock()
    sender.send_job_alert.return_value = True
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'workday': WorkdayAdapter})
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: http)
    monkeypatch.setattr(main, 'Notifier', lambda _: sender)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda j, *args: (j, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/secret')
    args = SimpleNamespace(config='unused', dry_run=False)
    assert main.do_run(args) == 0
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_not_called()
    saved = json.loads(path.read_text())
    assert any('JR10021' in entry['url'] for entry in saved['review_queue'].values())
    assert saved['alerted_urls']['https://example.com/job/acknowledged'] == legacy_ack
    assert saved['last_heartbeat']['per_adapter_breakdown']['Acme']['freshness_scan_complete'] is False


def test_partial_failed_scan_cannot_send_or_mint_absence(tmp_path, monkeypatch):
    import main
    from src.freshness import observe_scan, source_key, assess_freshness
    now = datetime.now(timezone.utc)
    item = Job(id='new', company='Acme', title='Engineer', location='US', department=None,
               category=None, url='https://example.com/job/new', source_platform='unknown',
               posted_at=None, detected_at=now, raw_text='', role_type='unknown',
               priority='normal', matched_keywords=())
    class Adapter:
        complete_scan_evidence = True
        def __init__(self, *args, **kwargs): self.fetch_errors = []
        def fetch(self):
            yield item
            self.fetch_errors.append('invalid row')
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = now.isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    observe_scan(state, source_key(cfg.companies[0]), [], now, now, complete=True)
    path.write_text(json.dumps(state))
    sender = MagicMock()
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', MagicMock())
    monkeypatch.setattr(main, 'Notifier', lambda _: sender)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda j, *args: (j, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/secret')
    args = SimpleNamespace(config='unused', dry_run=False)
    main.do_run(args)
    sender.send_job_alert.assert_not_called()
    saved = json.loads(path.read_text())
    assert not assess_freshness(saved, item, datetime.now(timezone.utc)).fresh


def test_failed_scan_cannot_send_previously_fresh_retry(tmp_path, monkeypatch):
    import main
    from src.freshness import observe_scan, source_key
    now = datetime.now(timezone.utc)
    item = Job(id='new', company='Acme', title='Engineer', location='US', department=None,
               category=None, url='https://example.com/job/new', source_platform='unknown',
               posted_at=None, detected_at=now, raw_text='', role_type='unknown',
               priority='normal', matched_keywords=())
    class Adapter:
        complete_scan_evidence = True
        def __init__(self, *args, **kwargs): self.fetch_errors = []
        def fetch(self):
            yield item
            self.fetch_errors.append('invalid row')
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = now.isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    from datetime import timedelta
    source = source_key(cfg.companies[0])
    before = now - timedelta(minutes=2)
    observe_scan(state, source, [], before, before, complete=True)
    observe_scan(state, source, [item], now - timedelta(minutes=1), now, complete=True)
    path.write_text(json.dumps(state))
    sender = MagicMock()
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', MagicMock())
    monkeypatch.setattr(main, 'Notifier', lambda _: sender)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda j, *args: (j, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/secret')
    main.do_run(SimpleNamespace(config='unused', dry_run=False))
    sender.send_job_alert.assert_not_called()


def test_dry_run_persists_only_provider_safety_state(tmp_path, monkeypatch):
    import requests
    import main
    from src.http import HTTPClient
    path = tmp_path / 'state.json'
    path.write_text(json.dumps(_empty_state()))
    original = path.read_bytes()
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    response = requests.Response()
    response.status_code = 429
    response.url = 'https://example.test/jobs'
    response.headers['Retry-After'] = '3600'
    client = HTTPClient('test', max_retries=0)
    client.session.request = MagicMock(return_value=response)
    class Adapter:
        def __init__(self, name, config, http, **kwargs): self.http = http
        def fetch(self):
            self.http.get('https://example.test/jobs')
            return []
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: client)
    monkeypatch.delenv('DISCORD_WEBHOOK_URL', raising=False)
    main.do_run(SimpleNamespace(config='unused', dry_run=True))
    before = json.loads(original)
    after = json.loads(path.read_text())
    assert after.pop('provider_rate_limit_until')['example.test'] > 0
    assert after == before
    main.do_run(SimpleNamespace(config='unused', dry_run=True))
    client.session.request.assert_called_once()


def test_dry_run_interruption_persists_provider_blocker(tmp_path, monkeypatch):
    import pytest
    import main
    from src.http import HTTPClient
    path = tmp_path / 'state.json'
    path.write_text(json.dumps(_empty_state()))
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    client = HTTPClient('test', max_retries=0)
    client.session.request = MagicMock(side_effect=SystemExit('simulated interruption'))
    class Adapter:
        def __init__(self, name, config, http, **kwargs): self.http = http
        def fetch(self):
            self.http.get('https://example.test/jobs')
            return []
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: client)
    monkeypatch.delenv('DISCORD_WEBHOOK_URL', raising=False)
    with pytest.raises(SystemExit):
        main.do_run(SimpleNamespace(config='unused', dry_run=True))
    assert json.loads(path.read_text())['provider_requests_pending'] == {'example.test': True}
    assert main.do_run(SimpleNamespace(config='unused', dry_run=True)) == 1
    client.session.request.assert_called_once()


def test_smartrecruiters_single_page_baseline_enables_new_posting_without_backfill(tmp_path, monkeypatch):
    import main
    from src.adapters.smartrecruiters import SmartRecruitersAdapter
    from tests.test_smartrecruiters_adapter import _make_page, _mock_response

    now = datetime.now(timezone.utc)
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = now.isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    path.write_text(json.dumps(state))
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': 'Acme', 'adapter': 'smart', 'config': {'slug': 'Example'}}])
    http = MagicMock()
    first = _make_page(total=0, offset=0, count=0)
    second = _make_page(total=1, offset=0, count=1)
    second['content'][0]['releasedDate'] = None
    http.get.side_effect = [_mock_response(first), _mock_response(second)]
    sender = MagicMock()
    sender.send_job_alert.return_value = True
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'smart': SmartRecruitersAdapter})
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: http)
    monkeypatch.setattr(main, 'Notifier', lambda _: sender)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda j, *args: (j, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/secret')
    args = SimpleNamespace(config='unused', dry_run=False)
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_not_called()
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_called_once()
    assert sender.send_job_alert.call_args.kwargs['freshness'].basis == 'observed'
    assert sender.send_job_alert.call_args.kwargs['guard']()


def test_smartrecruiters_prior_posting_stays_silent_when_new_posting_appears(tmp_path, monkeypatch):
    import main
    from src.adapters.smartrecruiters import SmartRecruitersAdapter
    from tests.test_smartrecruiters_adapter import _make_page, _mock_response

    now = datetime.now(timezone.utc)
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = now.isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    path.write_text(json.dumps(state))
    cfg = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': 'Acme', 'adapter': 'smart', 'config': {'slug': 'Example'}}])
    first, second = _make_page(1, 0, 1), _make_page(2, 0, 2)
    for row in first['content'] + second['content']:
        row['releasedDate'] = None
    http = MagicMock()
    http.get.side_effect = [_mock_response(first), _mock_response(second)]
    sender = MagicMock()
    sender.send_job_alert.return_value = True
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'smart': SmartRecruitersAdapter})
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: http)
    monkeypatch.setattr(main, 'Notifier', lambda _: sender)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda j, *args: (j, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.com/secret')
    args = SimpleNamespace(config='unused', dry_run=False)
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_not_called()
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_called_once()
    assert sender.send_job_alert.call_args.args[0].url.endswith('/2')
