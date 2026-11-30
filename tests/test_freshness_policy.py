from dataclasses import replace
from datetime import datetime, timedelta, timezone

from src.freshness import observe_scan, assess_freshness
from src.models import Job

T = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


def job(name='a', **changes):
    base = Job(id=name, company='Acme', title='Engineer', location='US', department=None,
               category=None, url=f'https://boards.greenhouse.io/acme/jobs/{1 if name == "a" else 2}',
               source_platform='greenhouse', posted_at=None, detected_at=T, raw_text='',
               role_type='unknown', priority='normal', matched_keywords=())
    return replace(base, **changes)


def scan(state, rows, start, *, complete=True, source='s'):
    observe_scan(state, source, rows, start, start + timedelta(minutes=1), complete=complete)


def test_initial_baseline_is_silent_even_with_recent_publication():
    state = {}
    item = job(posted_at=T, posted_at_kind='first_published')
    scan(state, [item], T)
    assert not assess_freshness(state, item, T + timedelta(minutes=2)).fresh


def test_complete_absence_establishes_observed_appearance_but_expires_at_24h():
    state = {}
    scan(state, [], T)
    scan(state, [job()], T + timedelta(minutes=15))
    result = assess_freshness(state, job(), T + timedelta(hours=1))
    assert result.fresh and result.basis == 'observed'
    assert not assess_freshness(state, job(), T + timedelta(hours=24)).fresh


def test_failed_scan_never_establishes_absence():
    state = {}
    scan(state, [], T, complete=False)
    scan(state, [job()], T + timedelta(minutes=15))
    assert not assess_freshness(state, job(), T + timedelta(minutes=20)).fresh


def test_scan_incomplete_after_valid_absence_can_show_appearance_without_advancing_baseline():
    state = {}
    scan(state, [], T)
    scan(state, [job()], T + timedelta(minutes=15), complete=False)
    assert assess_freshness(state, job(), T + timedelta(minutes=20)).fresh
    scan(state, [job('b')], T + timedelta(hours=25))
    assert not assess_freshness(state, job('b'), T + timedelta(hours=25, minutes=2)).fresh


def test_exact_old_publication_overrides_recent_appearance_and_updates_do_not_reset_it():
    state = {}
    scan(state, [], T)
    old = job(posted_at=T - timedelta(days=2), posted_at_kind='first_published')
    scan(state, [old], T + timedelta(minutes=15))
    newer = replace(old, posted_at=T + timedelta(minutes=20))
    scan(state, [newer], T + timedelta(minutes=30))
    assert not assess_freshness(state, newer, T + timedelta(minutes=31)).fresh


def test_last_published_and_relative_dates_are_not_trusted_as_publication_times():
    state = {}
    scan(state, [], T)
    item = job(posted_at=T + timedelta(minutes=15), posted_at_kind='last_published', source_platform='ashby')
    scan(state, [item], T + timedelta(minutes=15))
    assert assess_freshness(state, item, T + timedelta(minutes=20)).basis == 'observed'
    assert not assess_freshness(state, item, T + timedelta(hours=24)).fresh


def test_old_ashby_last_publication_vetoes_recent_observed_appearance():
    state = {}
    scan(state, [], T)
    old = job(posted_at=T - timedelta(days=2), posted_at_kind='last_published', source_platform='ashby')
    scan(state, [old], T + timedelta(minutes=15))
    assert not assess_freshness(state, old, T + timedelta(minutes=16)).fresh
    changed = replace(old, posted_at=T + timedelta(minutes=20))
    scan(state, [changed], T + timedelta(minutes=30))
    assert not assess_freshness(state, changed, T + timedelta(minutes=31)).fresh


def test_old_smartrecruiters_release_vetoes_recent_observed_appearance():
    state = {}
    scan(state, [], T)
    old = job(posted_at=T - timedelta(days=2), posted_at_kind='last_published', source_platform='smartrecruiters')
    scan(state, [old], T + timedelta(minutes=15))
    assert not assess_freshness(state, old, T + timedelta(minutes=16)).fresh


def test_workday_explicit_old_relative_age_vetoes_observed_appearance():
    state = {}
    scan(state, [], T)
    old = job(source_platform='workday', source_posted_text='Posted 30+ Days Ago')
    scan(state, [old], T + timedelta(minutes=15))
    assert not assess_freshness(state, old, T + timedelta(minutes=16)).fresh


def test_old_calendar_date_vetoes_new_appearance_without_assuming_a_timezone():
    state = {}
    scan(state, [], T)
    old = job(source_platform='oracle_careers', source_posted_date='2026-11-20')
    scan(state, [old], T + timedelta(minutes=15))
    assert not assess_freshness(state, old, T + timedelta(minutes=16)).fresh


def test_recent_calendar_date_is_not_promoted_to_exact_publication():
    state = {}
    scan(state, [], T)
    recent = job(source_platform='oracle_careers', source_posted_date='2026-11-29')
    scan(state, [recent], T + timedelta(minutes=15))
    result = assess_freshness(state, recent, T + timedelta(minutes=16))
    assert result.fresh and result.basis == 'observed'


def test_existing_listing_cannot_be_made_new_through_another_source():
    state = {}
    scan(state, [job()], T, source='a')
    scan(state, [], T, source='b')
    scan(state, [job()], T + timedelta(minutes=15), source='b')
    assert not assess_freshness(state, job(), T + timedelta(minutes=20)).fresh


def test_invalid_or_future_times_never_create_freshness():
    state = {}
    scan(state, [], T)
    item = job(posted_at=T + timedelta(days=2), posted_at_kind='first_published')
    scan(state, [item], T + timedelta(minutes=15))
    assert not assess_freshness(state, item, T + timedelta(minutes=16)).fresh


def test_overlapping_scans_do_not_prove_prior_absence():
    state = {}
    scan(state, [], T)
    observe_scan(state, 's', [job()], T + timedelta(seconds=30), T + timedelta(minutes=2), complete=True)
    assert not assess_freshness(state, job(), T + timedelta(minutes=3)).fresh


def test_first_observation_records_when_row_arrived_not_scan_completion():
    from src.job_identity import canonical_job_url
    state = {}
    scan(state, [], T)
    item = job()
    start = T + timedelta(minutes=15)
    seen = start + timedelta(seconds=3)
    observe_scan(state, 's', [item], start, start + timedelta(minutes=2), complete=True,
                 observation_times={canonical_job_url(item.url): seen})
    assert assess_freshness(state, item, start + timedelta(minutes=3)).observed_at == seen


def test_delivery_rechecks_after_throttle_wait_and_before_retry(monkeypatch):
    from unittest.mock import MagicMock
    from src.notifier import Notifier
    import src.notifier as module

    limited = MagicMock(status_code=429, ok=False, headers={'retry-after': '0'})
    send = MagicMock(return_value=limited)
    monkeypatch.setattr(module.requests, 'post', send)
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    check = MagicMock(side_effect=[True, False])
    assert not Notifier('https://example.com/webhook').send_job_alert(job(), guard=check)
    assert send.call_count == 1
    assert check.call_count == 2


def test_discord_long_retry_after_is_deferred_without_early_retry(monkeypatch):
    from unittest.mock import MagicMock
    from src.notifier import Notifier
    import src.notifier as module
    limited = MagicMock(status_code=429, ok=False, headers={'retry-after': '3600'})
    send = MagicMock(return_value=limited)
    sleep = MagicMock()
    monkeypatch.setattr(module.requests, 'post', send)
    monkeypatch.setattr(module.time, 'sleep', sleep)
    assert not Notifier('https://example.com/webhook').send_job_alert(job(), guard=lambda: True)
    send.assert_called_once()
    sleep.assert_not_called()
