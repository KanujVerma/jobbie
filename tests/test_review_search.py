import json
import subprocess
import sys

import yaml

from src.storage import _empty_state


def test_review_search_reads_existing_queue_without_writing_or_exposing_descriptions(tmp_path):
    state = _empty_state()
    state['review_queue'] = {
        'a': {'company': 'Acme', 'title': 'AI Engineer', 'location': 'Chicago',
              'url': 'https://example.test/a', 'reasons': ['freshness: unverified'],
              'raw_text': 'private synthetic marker', 'last_seen': '2026-12-01T12:00:00+00:00'},
        'b': {'company': 'Other', 'title': 'Product Manager', 'location': 'New York',
              'url': 'https://example.test/b', 'reasons': ['needs review']},
    }
    path = tmp_path / 'state.json'; path.write_text(json.dumps(state)); before = path.read_bytes()
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump({'defaults': {'state_path': str(path)}, 'filters': {}, 'companies': []}))
    run = subprocess.run([sys.executable, 'main.py', '--config', str(config),
                          'review-search', '--text', 'engineer'], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    rows = json.loads(run.stdout)
    assert len(rows) == 1 and rows[0]['id'] == 'a'
    assert rows[0]['reasons'] == ['freshness: unverified']
    assert 'private synthetic marker' not in run.stdout
    assert path.read_bytes() == before


def test_review_search_rejects_invalid_limit(tmp_path):
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump({'defaults': {}, 'filters': {}, 'companies': []}))
    run = subprocess.run([sys.executable, 'main.py', '--config', str(config),
                          'review-search', '--limit', '0'], capture_output=True, text=True)
    assert run.returncode == 1
    assert 'cannot search review queue' in run.stderr


def test_review_search_can_select_only_verified_fresh_opportunities(tmp_path):
    from datetime import datetime, timedelta, timezone
    from src.freshness import EVIDENCE_POLICY
    now = datetime.now(timezone.utc)
    state = _empty_state()
    state['review_queue'] = {
        'fresh': {'company': 'Acme', 'title': 'AI Engineer', 'url': 'https://example.test/fresh'},
        'unknown': {'company': 'Other', 'title': 'Engineer', 'url': 'https://example.test/unknown'},
    }
    state['freshness_evidence'] = {'jobs': {'https://example.test/fresh': {
        'first_observed_at': now.isoformat(),
        'absence_at': (now - timedelta(minutes=10)).isoformat(),
        'absence_policy': EVIDENCE_POLICY,
    }}}
    path = tmp_path / 'state.json'; path.write_text(json.dumps(state)); before = path.read_bytes()
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump({'defaults': {'state_path': str(path)}, 'filters': {}, 'companies': []}))
    run = subprocess.run([sys.executable, 'main.py', '--config', str(config),
                          'review-search', '--fresh-only'], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    rows = json.loads(run.stdout)
    assert len(rows) == 1 and rows[0]['id'] == 'fresh'
    assert rows[0]['freshness_verified'] is True and rows[0]['freshness_basis'] == 'observed'
    assert path.read_bytes() == before
