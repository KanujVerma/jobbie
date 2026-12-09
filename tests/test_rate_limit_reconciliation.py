from datetime import datetime, timedelta, timezone
import json
import subprocess
import sys

from src.storage import _empty_state


def invoke(path, *args):
    return subprocess.run([sys.executable, '-m', 'src.rate_limit_reconciliation', '--state', str(path), *args],
                          capture_output=True, text=True)


def test_discord_reconciliation_preserves_uncertain_delivery_and_legacy_ack(tmp_path):
    state = _empty_state()
    state['discord_request_pending'] = True
    state['discord_rate_limit_until'] = 'unknown'
    state['delivery_attempts'] = {'https://example.test/job': {'status': 'uncertain', 'created_at': '2026-11-30T00:00:00+00:00'}}
    state['alerted_urls'] = {'https://example.test/old': {'company': 'Acme'}}
    path = tmp_path / 'state.json'
    path.write_text(json.dumps(state))
    deadline = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    args = ('--kind', 'discord', '--not-before', deadline, '--verified-deadline', '--no-active-writer')
    result = invoke(path, *args)
    assert result.returncode == 0, result.stderr
    recovered = json.loads(path.read_text())
    assert 'discord_request_pending' not in recovered
    assert recovered['discord_rate_limit_until'] == datetime.fromisoformat(deadline).timestamp()
    assert recovered['delivery_attempts'] == state['delivery_attempts']
    assert recovered['alerted_urls'] == state['alerted_urls']


def test_reconciliation_refuses_unverified_or_past_deadlines_without_writes(tmp_path):
    path = tmp_path / 'state.json'
    state = _empty_state()
    state['provider_requests_pending'] = {'example.test': True}
    path.write_text(json.dumps(state))
    original = path.read_bytes()
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    result = invoke(path, '--kind', 'provider', '--host', 'example.test', '--not-before', past,
                    '--verified-deadline', '--no-active-writer')
    assert result.returncode != 0
    assert path.read_bytes() == original
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    result = invoke(path, '--kind', 'provider', '--host', 'example.test', '--not-before', future)
    assert result.returncode != 0
    assert path.read_bytes() == original


def test_provider_reconciliation_never_shortens_existing_cooldown(tmp_path):
    state = _empty_state()
    state['provider_requests_pending'] = {'example.test': True, 'other.test': True}
    later = (datetime.now(timezone.utc) + timedelta(hours=3)).timestamp()
    state['provider_rate_limit_until'] = {'example.test': later}
    path = tmp_path / 'state.json'
    path.write_text(json.dumps(state))
    earlier = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    result = invoke(path, '--kind', 'provider', '--host', 'example.test', '--not-before', earlier,
                    '--verified-deadline', '--no-active-writer')
    assert result.returncode == 0, result.stderr
    recovered = json.loads(path.read_text())
    assert recovered['provider_rate_limit_until']['example.test'] == later
    assert recovered['provider_requests_pending'] == {'other.test': True}


def test_only_the_audited_public_listing_hold_can_use_a_local_recovery_window(tmp_path):
    path = tmp_path / 'state.json'
    state = _empty_state()
    target = 'boards-api.greenhouse.io'
    state['provider_requests_pending'] = {
        target: True, 'api.ashbyhq.com': True, 'jobs.apple.com': True,
    }
    state['provider_rate_limit_until'] = {'api.ashbyhq.com': 'unknown'}
    state['alerted_urls'] = {'https://example.test/old': {'company': 'Example'}}
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    args = ('--kind', 'provider', '--bounded-listing-recovery', '--no-active-writer')
    for host in ('jobs.apple.com', 'api.ashbyhq.com'):
        assert invoke(path, *args, '--host', host).returncode != 0
        assert path.read_bytes() == before

    now = datetime.now(timezone.utc)
    result = invoke(path, *args, '--host', target)
    assert result.returncode == 0, result.stderr
    recovered = json.loads(path.read_text())
    expected = json.loads(before)
    deadline = recovered['provider_rate_limit_until'][target]
    assert now.timestamp() + 3600 <= deadline <= datetime.now(timezone.utc).timestamp() + 3600
    expected['provider_rate_limit_until'][target] = deadline
    expected['provider_requests_pending'].pop(target)
    assert recovered == expected
    assert invoke(path, *args, '--host', target).returncode != 0
