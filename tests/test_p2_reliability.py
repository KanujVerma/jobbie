"""Original-source outages must not masquerade as successful empty scans."""
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
import requests

from src.adapters import ADAPTER_REGISTRY
from src.adapters.public_board import PublicBoardError
from src.config import load_config
from src.health import update_health
from src.storage import load_state


@pytest.mark.parametrize('name', ['Micron', 'Western Digital', 'SanDisk', 'Oracle', 'Microsoft Research', 'Microsoft', 'Amazon', 'Apple', 'Plaid'])
@pytest.mark.parametrize('status', [403, 404, 429])
def test_original_adapter_exposes_http_outage(name, status):
    company = next(c for c in load_config().companies if c['name'] == name)
    http = MagicMock()
    response = requests.Response()
    response.status_code = status
    response.raw = MagicMock()
    error = requests.HTTPError(f'HTTP {status}', response=response)
    http.get.side_effect = error
    http.post.side_effect = error
    adapter = ADAPTER_REGISTRY[company['adapter']](name, company['config'], http)
    try:
        list(adapter.fetch())
    except (requests.HTTPError, PublicBoardError):
        return  # propagated errors are also visible to the orchestrator
    assert adapter.fetch_errors == [f"HTTP {status}"]


def test_dry_read_does_not_persist_v1_migration(tmp_path):
    path = tmp_path / 'state.json'
    path.write_text(json.dumps({'version': 1, 'companies': {'Acme': {'seen_ids': ['a']}}}))
    before = path.read_bytes()
    state = load_state(str(path), raise_on_corrupt=True, persist_migration=False)
    assert state['version'] == 2
    assert state['companies']['Acme']['seen_jobs']['a']['alerted']
    assert path.read_bytes() == before


def test_failed_fetch_does_not_recover_nonempty_partial_scan():
    now = datetime(2026, 11, 11, tzinfo=timezone.utc)
    state = {'health': {'first_tracked_at': now.isoformat(), 'last_nonempty_at': None, 'alerted': True}}
    assert update_health(state, 3, now, 24, fetch_succeeded=False) is None
    assert state['health']['alerted'] is True
    assert state['health']['last_fetch_status'] == 'failed'
    assert state['health']['consecutive_failures'] == 1
    update_health(state, 0, now, 24, fetch_succeeded=True)
    assert state['health']['last_fetch_status'] == 'empty'
    assert state['health']['consecutive_failures'] == 0


@pytest.mark.parametrize('change', [
    {'companies': {'Acme': []}},
    {'companies': {'Acme': {'seen_jobs': []}}},
    {'companies': {'Acme': {'seen_jobs': {'a': {'first_seen': 'bad'}}}}},
    {'companies': {'Acme': {'seen_jobs': {'a': {'first_seen': '2026-11-11'}}}}},
    {'review_queue': []}, {'alerted_urls': []}, {'migrations': []},
    {'heartbeat_history': {}}, {'last_heartbeat': []}, {'version': 99},
])
def test_corrupt_state_schema_fails_closed_without_mutation(tmp_path, change):
    from src.storage import StateCorruptionError
    path = tmp_path / 'state.json'
    path.write_text(json.dumps({'version': 2, 'companies': {}, **change}))
    before = path.read_bytes()
    with pytest.raises(StateCorruptionError):
        load_state(str(path), raise_on_corrupt=True, persist_migration=False)
    assert path.read_bytes() == before


def test_health_snapshot_has_unknowns_and_omits_raw_errors():
    from src.health import health_report, render_health_markdown
    now = datetime(2026, 11, 11, tzinfo=timezone.utc)
    state = {'last_heartbeat': {'finished_at': now.isoformat(), 'per_adapter_breakdown': {
        '<script>|Acme': {'status': 'failed', 'error': 'https://secret.example/token', 'fetched': 0}}}}
    report = health_report(state, now)
    assert report['sources']['<script>|Acme']['has_error'] is True
    assert report['sources']['<script>|Acme']['candidates'] is None
    assert report['snapshot_stale'] is False
    markdown = render_health_markdown(report)
    assert 'secret' not in markdown
    assert '<script>' not in markdown
    assert '&lt;script&gt;&#124;Acme' in markdown
    assert health_report({}, now)['snapshot_stale'] is True


def test_health_summary_exposes_partial_source_coverage_independently_of_run_status():
    from src.health import health_report, render_health_markdown
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    state = {'last_heartbeat': {'finished_at': now.isoformat(), 'adapters_attempted': 13,
                                'adapters_succeeded': 8, 'adapters_failed': 5,
                                'complete_source_scans': 3, 'per_adapter_breakdown': {}}}
    report = health_report(state, now)
    assert report['source_fetch_status'] == 'degraded'
    assert (report['sources_attempted'], report['sources_succeeded'], report['sources_failed']) == (13, 8, 5)
    markdown = render_health_markdown(report)
    assert '8 of 13' in markdown and '5 failed' in markdown and 'complete scans: 3' in markdown


def test_health_summary_does_not_infer_success_from_missing_or_inconsistent_counts():
    from src.health import health_report
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    assert health_report({}, now)['source_fetch_status'] == 'unknown'
    for heartbeat in ({'adapters_attempted': 2, 'adapters_succeeded': 1, 'adapters_failed': 0},
                      {'adapters_attempted': 0, 'adapters_succeeded': 0, 'adapters_failed': 0},
                      {'adapters_attempted': True, 'adapters_succeeded': 1, 'adapters_failed': 0}):
        assert health_report({'last_heartbeat': heartbeat}, now)['source_fetch_status'] == 'unknown'


def test_successful_fetch_counts_do_not_claim_every_scan_was_complete():
    from src.health import health_report, render_health_markdown
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    heartbeat = {'adapters_attempted': 2, 'adapters_succeeded': 2, 'adapters_failed': 0,
                 'complete_source_scans': 1}
    report = health_report({'last_heartbeat': heartbeat}, now)
    assert report['source_fetch_status'] == 'all_reported_successful'
    assert report['complete_source_scans'] == 1
    assert 'complete scans: 1' in render_health_markdown(report)


@pytest.mark.parametrize('rows', [
    {'a': {'status': 'ok'}, 'b': {'status': 'failed'}},
    {'a': {'status': 'ok'}},
    {'a': {'status': 'ok'}, 'b': {'status': 'unknown'}},
])
def test_health_summary_does_not_contradict_source_breakdown(rows):
    from src.health import health_report, render_health_markdown
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    heartbeat = {'adapters_attempted': 2, 'adapters_succeeded': 2, 'adapters_failed': 0,
                 'per_adapter_breakdown': rows}
    report = health_report({'last_heartbeat': heartbeat}, now)
    assert report['source_fetch_status'] == 'unknown'
    assert report['sources_succeeded'] is None
    assert 'unknown of unknown succeeded' in render_health_markdown(report)


def test_health_summary_accepts_consistent_populated_source_breakdown():
    from src.health import health_report
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    heartbeat = {'adapters_attempted': 2, 'adapters_succeeded': 1, 'adapters_failed': 1,
                 'per_adapter_breakdown': {'a': {'status': 'zero'}, 'b': {'status': 'failed'}}}
    report = health_report({'last_heartbeat': heartbeat}, now)
    assert report['source_fetch_status'] == 'degraded'
    assert (report['sources_succeeded'], report['sources_failed']) == (1, 1)


def test_failed_send_logs_neither_secret_url_nor_response_body(caplog):
    from unittest.mock import patch
    from src.notifier import Notifier
    sender = Notifier('https://discord.com/api/webhooks/private/token')
    with patch('src.notifier.requests.post', side_effect=requests.ConnectionError('private/token')):
        assert sender.send_summary('test', 'synthetic') is False
    assert 'private/token' not in caplog.text
    caplog.clear()
    response = MagicMock(ok=False, status_code=403, text='PRIVATE BODY')
    with patch('src.notifier.requests.post', return_value=response):
        assert sender.send_summary('test', 'synthetic') is False
    assert 'PRIVATE BODY' not in caplog.text


def test_partial_scan_keeps_observations_but_is_not_healthy(monkeypatch):
    import main
    from src.config import Config
    from src.storage import _empty_state
    from tests.test_main_exit_code import _make_job, EmptyAdapter
    from types import SimpleNamespace

    class Partial:
        def __init__(self, *args, **kwargs):
            pass
        def fetch(self):
            yield _make_job()
            raise requests.ConnectionError('page 2 failed')

    config = Config(defaults={'request_delay_seconds': [0, 0]}, filters={}, companies=[
        {'name': 'Acme', 'adapter': 'partial', 'config': {}},
        {'name': 'Other', 'adapter': 'empty', 'config': {}},
    ])
    state = _empty_state()
    monkeypatch.setattr(main, 'load_config', lambda _: config)
    monkeypatch.setattr(main, 'load_state', lambda *args, **kwargs: state)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'partial': Partial, 'empty': EmptyAdapter})
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', '')
    assert main.do_run(SimpleNamespace(config='unused', dry_run=True)) == 0
    row = state['last_heartbeat']['per_adapter_breakdown']['Acme']
    assert row['fetched'] == 1
    assert row['status'] == 'failed'
    assert state['companies']['Acme']['health']['last_fetch_status'] == 'failed'
    assert state['last_heartbeat']['adapters_succeeded'] == 1


def test_all_legacy_query_failures_fail_the_run(monkeypatch):
    import main
    from src.adapters.base import BaseAdapter
    from src.config import Config
    from src.storage import _empty_state
    from types import SimpleNamespace

    class FailedQueries(BaseAdapter):
        def fetch(self):
            self.record_fetch_error('SOURCE_ERROR')
            return iter(())

    config = Config(defaults={'request_delay_seconds': [0, 0]}, filters={}, companies=[
        {'name': 'Acme', 'adapter': 'failed', 'config': {}}])
    state = _empty_state()
    monkeypatch.setattr(main, 'load_config', lambda _: config)
    monkeypatch.setattr(main, 'load_state', lambda *args, **kwargs: state)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'failed': FailedQueries})
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', '')
    assert main.do_run(SimpleNamespace(config='unused', dry_run=True)) == 1
    assert state['last_heartbeat']['adapters_failed'] == 1
    assert state['first_run_completed_at'] is None


@pytest.mark.parametrize('bad_health', [
    {'first_tracked_at': 'not-a-date'},
    {'first_tracked_at': None},
    {'last_nonempty_at': 'not-a-date'},
    {'last_nonempty_at': '2026-11-11T00:00:00'},
    {'consecutive_failures': 'one'},
    {'consecutive_failures': -1},
])
def test_corrupt_later_source_health_aborts_before_any_sender(tmp_path, monkeypatch, bad_health):
    """Reject the whole ledger before an earlier source can send and lose its ACK."""
    import dataclasses
    import main
    from src.config import Config
    from src.storage import _empty_state, POLICY_VERSION
    from tests.test_main_exit_code import _make_job
    from types import SimpleNamespace

    class Stub:
        def __init__(self, name, *args, **kwargs):
            self.name = name
        def fetch(self):
            if self.name == 'Later':
                raise requests.ConnectionError('outage')
            return iter([dataclasses.replace(_make_job(), company=self.name)])

    path = tmp_path / 'state.json'
    state = _empty_state()
    state['first_run_completed_at'] = datetime.now(timezone.utc).isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    state['companies']['Later'] = {'seen_jobs': {}, 'health': bad_health}
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    config = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]},
                    filters={'freshness_hours': 48}, companies=[
                        {'name': name, 'adapter': 'stub', 'config': {}} for name in ('Earlier', 'Later')])
    sender = MagicMock()
    factory = MagicMock(return_value=sender)
    monkeypatch.setattr(main, 'load_config', lambda _: config)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Stub})
    monkeypatch.setattr(main, 'HTTPClient', MagicMock())
    monkeypatch.setattr(main, 'Notifier', factory)
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda job, *args: (job, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/synthetic')
    assert main.do_run(SimpleNamespace(config='unused', dry_run=False)) == 1
    factory.assert_not_called()
    sender.send_job_alert.assert_not_called()
    assert path.read_bytes() == before


def test_failed_partial_run_keeps_existing_ack_without_sending_and_workflow_commits_it(tmp_path, monkeypatch):
    """A failed scan retains previous acknowledgements without sending new alerts."""
    import dataclasses
    import main
    import yaml
    from pathlib import Path
    from src.adapters.base import BaseAdapter
    from src.config import Config
    from src.storage import _empty_state, POLICY_VERSION
    from tests.test_main_exit_code import _make_job
    from types import SimpleNamespace

    class Partial(BaseAdapter):
        def fetch(self):
            self.record_fetch_error('HTTP 429')
            yield dataclasses.replace(_make_job(), company='Acme')

    state = _empty_state()
    state['first_run_completed_at'] = datetime.now(timezone.utc).isoformat()
    state['policy_version'] = POLICY_VERSION
    state['migrations'] = {POLICY_VERSION: {'backfill_completed': True}}
    ack_at = datetime.now(timezone.utc).isoformat()
    state['companies']['Acme'] = {'seen_jobs': {'earlier-id': {
        'first_seen': ack_at, 'last_seen': ack_at, 'alerted': True}}}
    ack = {'alerted_at': ack_at, 'company': 'Acme', 'job_id': 'earlier-id'}
    state['alerted_urls']['https://example.com/job/earlier'] = ack
    path = tmp_path / 'state.json'
    path.write_text(json.dumps(state))
    config = Config(defaults={'state_path': str(path), 'request_delay_seconds': [0, 0]}, filters={},
                    companies=[{'name': 'Acme', 'adapter': 'partial', 'config': {}}])
    from src.freshness import observe_scan, source_key
    from datetime import timedelta
    baseline = datetime.now(timezone.utc) - timedelta(minutes=2)
    observe_scan(state, source_key(config.companies[0]), [], baseline, baseline, complete=True)
    path.write_text(json.dumps(state))
    sender = MagicMock()
    sender.send_job_alert.return_value = True
    monkeypatch.setattr(main, 'load_config', lambda _: config)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'partial': Partial})
    monkeypatch.setattr(main, 'HTTPClient', MagicMock())
    monkeypatch.setattr(main, 'Notifier', MagicMock(return_value=sender))
    monkeypatch.setattr(main, 'apply_filter_pipeline', lambda job, *args: (job, []))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://discord.com/api/webhooks/synthetic')
    assert main.do_run(SimpleNamespace(config='unused', dry_run=False)) == 1
    sender.send_job_alert.assert_not_called()
    saved = json.loads(path.read_text())
    assert saved['companies']['Acme']['seen_jobs']['earlier-id']['alerted'] is True
    assert saved['alerted_urls']['https://example.com/job/earlier'] == ack
    assert saved['last_heartbeat']['adapters_failed'] == 1
    assert saved['last_heartbeat']['alert_success_count'] == 0

    steps = yaml.safe_load(Path('.github/workflows/job-alerts.yml').read_text())['jobs']['check']['steps']
    scan = next(step for step in steps if step.get('name') == 'Run job alerts')
    commit = next(step for step in steps if step.get('name') == 'Commit state')
    condition = commit.get('if', '')
    # An explicit status function overrides Actions' default success() gate.
    assert any(token in condition for token in ('always()', 'failure()', '!cancelled()'))
    assert scan.get('id') and f"steps.{scan['id']}.outcome" in condition
    assert "'failure'" in condition and "'success'" in condition
    assert not scan.get('continue-on-error', False)


def test_health_snapshot_with_future_finish_is_not_reported_fresh():
    from src.health import health_report, render_health_markdown
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    heartbeat = {'finished_at': '2026-12-01T00:00:01+00:00'}
    report = health_report({'last_heartbeat': heartbeat}, now)
    assert report['snapshot_age_seconds'] is None
    assert report['snapshot_stale'] is True
    assert 'Stale: True' in render_health_markdown(report)
