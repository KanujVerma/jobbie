from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from src.freshness import assess_freshness, observe_scan
from src.notifier import Notifier
from tests.test_notifier_throttle import make_job


def test_freshness_module_imports_first_in_fresh_process():
    import subprocess
    import sys
    result = subprocess.run([sys.executable, '-c', 'import src.freshness'], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_alert_evidence_expires_at_24_hours_and_rejects_future_publication():
    start = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
    job = make_job(source_platform='greenhouse', posted_at_kind='first_published',
                   posted_at=start + timedelta(minutes=1))
    state = {}
    observe_scan(state, 'source', [], start, start, complete=True)
    observe_scan(state, 'source', [job], start + timedelta(minutes=2),
                 start + timedelta(minutes=2), complete=True)
    assert assess_freshness(state, job, start + timedelta(hours=1)).fresh
    assert not assess_freshness(state, job, start + timedelta(hours=24)).fresh
    future = replace(job, url='https://example.com/other', posted_at=start + timedelta(days=2))
    observe_scan(state, 'source', [future], start + timedelta(minutes=3),
                 start + timedelta(minutes=3), complete=True)
    assert not assess_freshness(state, future, start + timedelta(minutes=4)).fresh


def test_notifier_checks_freshness_after_rate_limit_wait():
    notifier = Notifier('https://example.test/hook')
    with patch('src.notifier.requests.post') as post:
        assert notifier.send_job_alert(make_job(), guard=lambda: False) is False
    post.assert_not_called()


def test_notifier_rechecks_freshness_before_retry():
    limited = MagicMock(status_code=429, headers={'retry-after': '0'})
    guard = MagicMock(side_effect=[True, True, False])
    with patch('src.notifier.requests.post', return_value=limited) as post, patch('src.notifier.time.sleep'):
        assert Notifier('https://example.test/hook').send_job_alert(make_job(), guard=guard) is False
    post.assert_called_once()
    assert guard.call_count == 3
