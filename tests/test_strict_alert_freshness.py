from dataclasses import replace
from datetime import datetime, timedelta, timezone

from main import _strict_alert_freshness
from tests.test_notifier_throttle import make_job
import json
from unittest.mock import MagicMock, patch
import pytest


def test_freshness_module_imports_first_in_fresh_process():
    import subprocess
    import sys
    result = subprocess.run([sys.executable, '-c', 'import src.freshness'], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_alert_freshness_requires_precise_first_publication_within_24_hours():
    now = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
    job = make_job(source_platform='greenhouse', posted_at_kind='first_published',
                   posted_at=now - timedelta(hours=23, minutes=59))
    assert _strict_alert_freshness(job, now)
    assert not _strict_alert_freshness(replace(job, posted_at=now - timedelta(hours=24)), now)
    assert not _strict_alert_freshness(replace(job, posted_at=now + timedelta(seconds=1)), now)
    assert not _strict_alert_freshness(replace(job, posted_at=None), now)
    assert not _strict_alert_freshness(replace(job, posted_at=now.replace(tzinfo=None)), now)
    assert not _strict_alert_freshness(replace(job, source_platform='ashby', posted_at_kind='last_published'), now)
    assert not _strict_alert_freshness(replace(job, source_posted_date='2026-12-01'), now)


def test_notifier_checks_freshness_after_rate_limit_wait():
    from src.notifier import Notifier
    from unittest.mock import patch
    notifier = Notifier('https://example.test/hook')
    with patch('src.notifier.requests.post') as post:
        assert notifier.send_job_alert(make_job(), guard=lambda: False) is False
    post.assert_not_called()


def test_notifier_rechecks_freshness_before_retry():
    from src.notifier import Notifier
    limited = MagicMock(status_code=429, headers={'retry-after': '0'})
    guard = MagicMock(side_effect=[True, False])
    with patch('src.notifier.requests.post', return_value=limited) as post, patch('src.notifier.time.sleep'):
        assert Notifier('https://example.test/hook').send_job_alert(make_job(), guard=guard) is False
    post.assert_called_once()
    assert guard.call_count == 2


@pytest.mark.parametrize('verified', [False, True])
def test_live_scanner_only_sends_freshness_verified_jobs(tmp_path, verified):
    from main import do_run
    from src.storage import _empty_state
    from tests.test_p1_d2_state_delivery import _make_dummy_job
    state_path = tmp_path / 'state.json'
    config = tmp_path / 'companies.yaml'
    state = _empty_state()
    state['first_run_completed_at'] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    config.write_text(f'''defaults:
  state_path: {state_path}
  request_delay_seconds: [0, 0]
filters:
  mode: new_grad_full_time
  freshness_hours: 24
companies:
  - name: Salesforce
    adapter: workday
    enabled: true
    config:
      domain: salesforce.wd12.myworkdayjobs.com
      path: External_Career_Site
''')
    if verified:
        from src.config import load_config
        from src.freshness import observe_scan, source_key
        base = datetime.now(timezone.utc)
        company = load_config(str(config)).companies[0]
        observe_scan(state, source_key(company), [], base - timedelta(minutes=2),
                     base - timedelta(minutes=1), complete=True, successful=True)
    state_path.write_text(json.dumps(state))
    job = _make_dummy_job('j', 0.1, company='Salesforce')
    if verified:
        job = replace(job, source_platform='greenhouse', posted_at_kind='first_published')
    notifier = MagicMock()
    notifier.send_job_alert.return_value = True
    args = MagicMock(config=str(config), dry_run=False, verbose=False, company='Salesforce',
                     firehose_first_run=False, summary_first_run=False, rerun_backfill=False)
    with patch.dict('os.environ', {'DISCORD_WEBHOOK_URL': 'https://example.test/hook'}), \
         patch('src.adapters.workday.WorkdayAdapter.fetch', return_value=[job]), \
         patch('main.Notifier', return_value=notifier):
        assert do_run(args) == 0
    assert notifier.send_job_alert.call_count == int(verified)
    after = json.loads(state_path.read_text())
    assert after['companies']['Salesforce']['seen_jobs'][job.id]['alerted'] is verified
    if not verified:
        assert job.id in after['review_queue']
