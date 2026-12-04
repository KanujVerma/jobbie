"""Combined local SQLite and injected screening checks; no external calls."""
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet
from src.database_state import DatabaseState
from src.screening_gate import ScreeningGate
from src.screening_providers import Screeners, ScreeningConfig
from src.turso_migration import migrate
from tests.test_delivery_uncertainty import setup_run
from tests.test_screening_providers import Response, jev_payload


def prepare(tmp_path, monkeypatch, *, response=None):
    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    object.__setattr__(item, 'raw_text', 'Full-time software engineer, 0-1 years')
    original = source.read_bytes()
    path = tmp_path / 'scanner.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    store = DatabaseState(db)
    session = MagicMock()
    session.post.return_value = response or Response(200, jev_payload())
    cfg = ScreeningConfig(jev_token='test', jev_validated=True, jev_min_confidence=0.5)
    key = Fernet.generate_key()
    def gate():
        return ScreeningGate(Screeners(session=session, sleep=lambda _: None), cfg,
                             {'skills': ['private test skill']}, 'v1', key)
    return main, source, original, item, sender, args, path, store, session, gate


def test_database_intent_precedes_screening_and_retry_reuses_cache(tmp_path, monkeypatch):
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    pending_before_call = []
    def respond(*args, **kwargs):
        with sqlite3.connect(path) as connection:
            snapshot, _ = DatabaseState(connection).load()
            pending_before_call.append(any(x.get('status') == 'pending' for x in snapshot.get('screening', {}).values()))
        return Response(200, jev_payload())
    session.post.side_effect = respond
    sender.send_job_alert.side_effect = [False, True]
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert pending_before_call == [True]
    assert session.post.call_count == 1 and sender.send_job_alert.call_count == 2
    assert source.read_bytes() == original
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert state['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    assert 'private test skill' not in json.dumps(state)
    assert 'work_authorization' not in json.dumps(state.get('screening', {}))


def test_promising_product_role_reaches_screening_despite_legacy_filter(tmp_path, monkeypatch):
    from src.filtering import apply_filter_pipeline

    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(main, 'apply_filter_pipeline', apply_filter_pipeline)
    config = main.load_config('unused')
    config.filters['mode'] = 'new_grad_full_time'
    object.__setattr__(item, 'title', 'AI Product Manager')
    object.__setattr__(item, 'raw_text', 'AI Product Manager. Full-time. 0-1 years. United States.')
    sender.send_job_alert.return_value = True

    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 1
    assert sender.send_job_alert.call_count == 1


def test_explicit_internship_is_excluded_before_screening(tmp_path, monkeypatch):
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    object.__setattr__(item, 'employment_type', 'internship')
    assert main.do_run(args, database=store, screening=gate()) == 0
    session.post.assert_not_called()
    sender.send_job_alert.assert_not_called()


@pytest.mark.parametrize(("title", "manual_preference", "should_alert"), [
    ("Forward Deployed Engineer, New Grad", None, True),
    ("Applied AI Engineer, New Grad", None, True),
    ("Software Engineer, New Grad", None, False),
    ("Applied AI Engineer, New Grad", "avoid", False),
    ("Software Engineer, New Grad", "prefer", True),
])
def test_webhook_scans_prioritize_eligible_roles_without_discord_app(
    tmp_path, monkeypatch, title, manual_preference, should_alert,
):
    body = jev_payload()
    body["answers"]["profile_fit"].update(
        choice="weak", confidence=1.0, probabilities={"weak": 1.0, "strong": 0.0, "unknown": 0.0},
    )
    main, _, _, item, sender, args, _, store, session, make_gate = prepare(
        tmp_path, monkeypatch, response=Response(200, body),
    )
    monkeypatch.delenv("JOBBIE_DISCORD_FEEDBACK_READY", raising=False)
    object.__setattr__(item, "title", title)
    object.__setattr__(item, "description_complete", True)
    object.__setattr__(item, "raw_text", "Full-time in the US, 0–1 years. Build Python services and SQL integrations.")
    gate = make_gate()
    gate.profile = {"skills": ["Python", "SQL"]}
    sender.send_job_alert.return_value = True
    if manual_preference:
        from src.application_cli import annotate

        store.acquire()
        state, revision = store.load()
        annotate(state, "feedback", "earlier-posting", "Example preference",
                 preference=(manual_preference, "title"), item={"title": title})
        store.save(state, revision)
        store.release()

    assert main.do_run(args, database=store, screening=gate) == 0
    assert session.post.call_count == 1
    assert sender.send_job_alert.call_count == int(should_alert)


_INTERNSHIP = "As our platform engineering intern, you'll build deployment tools in Python and SQL."
_POOL = 'We consider applications for several teams. A current vacancy or interview is not guaranteed.'


@pytest.mark.parametrize(('title', 'description', 'reason', 'description_complete'), [
    pytest.param('Software Engineer, New Grad', _INTERNSHIP, 'full_time_internship_conflict', True,
                 id='board-conflict'),
    pytest.param('Software Engineer, New Grad', _INTERNSHIP, 'full_time_internship_conflict', False,
                 id='detail-conflict-incomplete-summary'),
    pytest.param('Software Engineer, New Grad', _INTERNSHIP, 'full_time_internship_conflict', None,
                 id='detail-conflict-unknown-summary'),
    pytest.param('Software Engineer I', _POOL, 'recruiting_pool_no_confirmed_opening', True,
                 id='board-pool'),
    pytest.param('Software Engineer I', _POOL, 'recruiting_pool_no_confirmed_opening', False,
                 id='detail-pool-incomplete-summary'),
    pytest.param('Software Engineer I', _POOL, 'recruiting_pool_no_confirmed_opening', None,
                 id='detail-pool-unknown-summary'),
    pytest.param('Software Engineering | Expression of Interest', 'We would like to hear from you.',
                 'recruiting_pool_no_confirmed_opening', True, id='pool-title'),
])
def test_source_hold_stays_in_review_for_network_employers(
    tmp_path, monkeypatch, title, description, reason, description_complete,
):
    from src.discord_feedback import AlertPreferences, FeedbackConfig, _employer_key, _missed_results

    body = jev_payload()
    body['answers']['profile_fit'].update(
        choice='weak', confidence=1.0, probabilities={'strong': 0.0, 'weak': 1.0, 'unknown': 0.0})
    main, _, _, item, sender, args, _, store, session, gate = prepare(
        tmp_path, monkeypatch, response=Response(200, body))
    main.load_config('unused').companies[0]['network_priority'] = True
    monkeypatch.setenv('JOBBIE_DISCORD_FEEDBACK_READY', 'true')
    monkeypatch.setattr(FeedbackConfig, 'from_environment', lambda: object())
    monkeypatch.setattr('src.discord_feedback.load_alert_preferences',
                        lambda _: AlertPreferences({('employer', _employer_key(item.company)): 'more'}))
    sender.send_job_alert.return_value = True
    detail_reads = []
    detail_only = description_complete is not True
    board_description = 'US software engineering' if detail_only else description

    class Adapter:
        complete_scan_evidence = True

        def __init__(self, *args, **kwargs):
            self.fetch_errors = []

        def fetch(self):
            yield replace(item, title=title, raw_text=board_description, employment_type='full_time',
                          description_complete=description_complete)

        def enrich_for_screening(self, job):
            detail_reads.append(job.id)
            return replace(job, raw_text=description, description_complete=True)

    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 0
    assert sender.send_job_alert.call_count == 0
    assert detail_reads == ([item.id] if detail_only else [])
    state, _ = store.load()
    retained = state['review_queue'][item.id]
    assert retained['network_priority'] is True
    assert retained['raw_text'] == description
    assert any(reason in value.lower() for value in retained['reasons'])
    assert _missed_results(state, datetime.now(timezone.utc)) == ([], [])

    if detail_only:
        clock = MagicMock(wraps=datetime)
        clock.now.return_value = datetime.now(timezone.utc) + timedelta(days=2)
        monkeypatch.setattr(main, 'datetime', clock)
        assert main.do_run(args, database=store, screening=gate()) == 0
        next_state, _ = store.load()
        assert next_state['review_queue'][item.id]['reasons'] == retained['reasons']
        assert next_state['review_queue'][item.id]['raw_text'] == description
        assert detail_reads == [item.id]
        assert _missed_results(next_state, clock.now.return_value) == ([], [])
        session.post.assert_not_called()
        sender.send_job_alert.assert_not_called()

        board_description = 'We have a current full-time opening for a software engineer with 0-1 years of experience.'
        description_complete = True
        assert main.do_run(args, database=store, screening=gate()) == 0
        corrected_state, _ = store.load()
        corrected = corrected_state['review_queue'][item.id]
        assert corrected['reasons'] == ['freshness: retained for manual discovery']
        assert corrected['raw_text'] == board_description
        assert _missed_results(corrected_state, clock.now.return_value) == ([], [])
        session.post.assert_not_called()
        sender.send_job_alert.assert_not_called()


@pytest.mark.parametrize('description', [
    'This is an open full-time role. A past internship is helpful. You will mentor interns.',
    'A current full-time position on our platform team. Help plan for future headcount.',
    'This is an open position. Experience as an intern counts. An interview is not guaranteed.',
    "As our team welcomes an intern, you'll help mentor them. This is a full-time opening.",
])
def test_current_full_time_vacancy_reaches_screening(tmp_path, monkeypatch, description):
    main, _, _, item, sender, args, _, store, session, gate = prepare(tmp_path, monkeypatch)
    object.__setattr__(item, 'employment_type', 'full_time')
    object.__setattr__(item, 'description_complete', True)
    object.__setattr__(item, 'raw_text', description)
    sender.send_job_alert.return_value = True

    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 1
    assert sender.send_job_alert.call_count == 1
    assert item.id not in store.load()[0]['review_queue']


def test_source_hold_replaces_an_existing_near_miss(tmp_path, monkeypatch):
    from src.discord_feedback import AlertPreferences, FeedbackConfig, _missed_results

    body = jev_payload()
    body['answers']['profile_fit'].update(
        choice='weak', confidence=1.0, probabilities={'strong': 0.0, 'weak': 1.0, 'unknown': 0.0})
    main, _, _, item, sender, args, _, store, session, gate = prepare(
        tmp_path, monkeypatch, response=Response(200, body))
    monkeypatch.setenv('JOBBIE_DISCORD_FEEDBACK_READY', 'true')
    monkeypatch.setattr(FeedbackConfig, 'from_environment', lambda: object())
    monkeypatch.setattr('src.discord_feedback.load_alert_preferences', lambda _: AlertPreferences({}))
    object.__setattr__(item, 'employment_type', 'full_time')
    object.__setattr__(item, 'description_complete', True)
    object.__setattr__(item, 'raw_text', 'Open full-time software engineering job with Python and SQL.')
    screening = gate()
    screening.profile['skills'] = ['Python', 'SQL']
    assert main.do_run(args, database=store, screening=screening) == 0
    embeds, controls = _missed_results(store.load()[0], datetime.now(timezone.utc))
    assert [entry['url'] for entry in embeds] == [item.url]
    assert controls

    object.__setattr__(item, 'raw_text', _POOL)
    assert main.do_run(args, database=store, screening=screening) == 0
    state, _ = store.load()
    assert _missed_results(state, datetime.now(timezone.utc)) == ([], [])
    assert state['review_queue'][item.id]['raw_text'] == _POOL
    assert 'SOURCE_RECRUITING_POOL_NO_CONFIRMED_OPENING' in state['review_queue'][item.id]['reasons'][0]
    assert session.post.call_count == 1
    sender.send_job_alert.assert_not_called()


def test_jev_incompatible_result_is_not_delivered(tmp_path, monkeypatch):
    body = jev_payload()
    body['answers']['employment_type'].update(
        choice='incompatible', confidence=0.9,
        probabilities={'compatible': 0.05, 'incompatible': 0.9, 'unknown': 0.05})
    main, source, original, item, sender, args, path, store, session, gate = prepare(
        tmp_path, monkeypatch, response=Response(200, body))
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 1
    sender.send_job_alert.assert_not_called()


def test_fresh_job_detail_is_retrieved_before_jev_screening(tmp_path, monkeypatch):
    from dataclasses import replace
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    enriched = []
    class Adapter:
        complete_scan_evidence = True
        def __init__(self, *args, **kwargs): self.fetch_errors = []
        def fetch(self): yield item
        def enrich_for_screening(self, job):
            enriched.append(job.id)
            return replace(job, raw_text='actual employer role and qualifications')
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    sender.send_job_alert.return_value = True
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert enriched == [item.id]
    payload = session.post.call_args.kwargs['json']
    assert 'actual employer role and qualifications' in json.dumps(payload)
    assert sender.send_job_alert.call_count == 1


def test_missing_detail_defers_without_screening_or_delivery(tmp_path, monkeypatch):
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    class Adapter:
        complete_scan_evidence = True
        def __init__(self, *args, **kwargs): self.fetch_errors = []
        def fetch(self): yield item
        def enrich_for_screening(self, job): return None
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    assert main.do_run(args, database=store, screening=gate()) == 0
    session.post.assert_not_called()
    sender.send_job_alert.assert_not_called()


def test_freshness_expiring_during_detail_fetch_skips_screening(tmp_path, monkeypatch):
    from types import SimpleNamespace
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    original_assess = main.assess_freshness
    finished = [False]
    class Adapter:
        complete_scan_evidence = True
        def __init__(self, *args, **kwargs): self.fetch_errors = []
        def fetch(self): yield item
        def enrich_for_screening(self, job):
            finished[0] = True
            return job
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'assess_freshness',
                        lambda *a: SimpleNamespace(fresh=False) if finished[0] else original_assess(*a))
    assert main.do_run(args, database=store, screening=gate()) == 0
    session.post.assert_not_called()
    sender.send_job_alert.assert_not_called()


def test_ambiguous_job_uses_reasoning_once_before_alert(tmp_path, monkeypatch):
    from tests.test_screening_providers import selected
    main, source, original, item, sender, args, path, store, session, _ = prepare(tmp_path, monkeypatch)
    jev = jev_payload()
    jev['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoning = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(selected())}]}]}
    pending = []
    def respond(*args, **kwargs):
        with sqlite3.connect(path) as connection:
            state, _ = DatabaseState(connection).load()
            pending.append(any(v.get('status') == 'pending' for v in state.get('screening', {}).values()))
        return Response(200, jev if len(pending) == 1 else reasoning)
    session.post.side_effect = respond
    cfg = ScreeningConfig(jev_token='j', jev_validated=True,
                          jev_min_confidence=0.5, openai_token='o',
                          openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v1')
    key = Fernet.generate_key()
    def gate():
        return ScreeningGate(Screeners(session=session), cfg, {}, 'v1', key)
    sender.send_job_alert.return_value = True
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert pending == [True, True]
    assert session.post.call_count == 2 and sender.send_job_alert.call_count == 1
    assert source.read_bytes() == original


def test_reasoning_that_cannot_resolve_experience_retains_job_without_delivery(tmp_path, monkeypatch):
    from tests.test_screening_providers import selected
    main, source, original, item, sender, args, path, store, session, _ = prepare(tmp_path, monkeypatch)
    jev = jev_payload()
    jev['answers']['required_experience'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7, 'not_stated': 0.0})
    unresolved = selected(); unresolved['required_experience'] = 'unknown'
    reasoning = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(unresolved)}]}]}
    session.post.side_effect = [Response(200, jev), Response(200, reasoning)]
    cfg = ScreeningConfig(jev_token='j', jev_validated=True,
                          jev_min_confidence=0.5, openai_token='o', openai_budget_verified=True,
                          reasoning_validated=True, reasoning_credential_version='verified-v1')
    key = Fernet.generate_key()
    def gate():
        return ScreeningGate(Screeners(session=session), cfg, {}, 'v1', key)
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    sender.send_job_alert.assert_not_called()
    assert session.post.call_count == 2
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert state['review_queue']
    assert state['companies']['Acme']['seen_jobs']['a']['alerted'] is False
    assert source.read_bytes() == original


def test_complete_posting_with_unstated_experience_and_graduation_can_alert_once(tmp_path, monkeypatch):
    body = jev_payload()
    for field in ('required_experience', 'graduation'):
        body['answers'][field].update(choice='not_stated', confidence=1.0,
            probabilities={'compatible': 0.0, 'incompatible': 0.0, 'unknown': 0.0, 'not_stated': 1.0})
    main, source, original, item, sender, args, path, store, session, gate = prepare(
        tmp_path, monkeypatch, response=Response(200, body))
    object.__setattr__(item, 'raw_text', 'Full-time software engineer in the United States')
    object.__setattr__(item, 'description_complete', True)
    sender.send_job_alert.return_value = True
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert sender.send_job_alert.call_count == 1
    assert session.post.call_count == 1
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert state['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    assert source.read_bytes() == original


def test_uncertain_screening_survives_database_restart_without_retry(tmp_path, monkeypatch):
    import requests
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    session.post.side_effect = requests.Timeout('outcome unknown')
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 1
    sender.send_job_alert.assert_not_called()
    assert source.read_bytes() == original
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert any(x.get('status') == 'pending' for x in state['screening'].values())
    assert not state['companies']['Acme']['seen_jobs']['a']['alerted']


def test_ambiguous_screen_is_saved_as_deferred_across_scans(tmp_path, monkeypatch):
    body = jev_payload()
    body['answers']['work_authorization'].update(
        choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    main, source, original, item, sender, args, path, store, session, gate = prepare(
        tmp_path, monkeypatch, response=Response(200, body))
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 1
    sender.send_job_alert.assert_not_called()
    assert source.read_bytes() == original
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert any(x.get('status') == 'deferred' for x in state['screening'].values())
    assert not state['companies']['Acme']['seen_jobs']['a']['alerted']


def test_database_safety_revision_change_blocks_screening_result_and_delivery(tmp_path, monkeypatch):
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    def intervening_checkpoint(*args, **kwargs):
        state, revision = store.load()
        state['provider_rate_limit_until'] = {'example.test': 9999999999}
        store.save_safety(state, revision)
        return Response(200, jev_payload())
    session.post.side_effect = intervening_checkpoint
    assert main.do_run(args, database=store, screening=gate()) == 1
    sender.send_job_alert.assert_not_called()
    assert session.post.call_count == 1 and source.read_bytes() == original
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert state['provider_rate_limit_until'] == {'example.test': 9999999999}
    assert any(x.get('status') == 'pending' for x in state['screening'].values())
    assert not state['companies']['Acme']['seen_jobs']['a']['alerted']


def test_database_dry_run_never_calls_screening_or_sends(tmp_path, monkeypatch):
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    args.dry_run = True
    assert main.do_run(args, database=store, screening=gate()) == 0
    session.post.assert_not_called()
    sender.send_job_alert.assert_not_called()
    assert source.read_bytes() == original
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert 'screening' not in state


def test_database_screening_cooldown_survives_new_gate(tmp_path, monkeypatch):
    main, source, original, item, sender, args, path, store, session, gate = prepare(
        tmp_path, monkeypatch, response=Response(429, headers={'Retry-After': '120'}))
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 1
    sender.send_job_alert.assert_not_called()
    assert source.read_bytes() == original
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert state['screening_provider_limits']['https://api.typesafe.ai/v1/systemone'] > 0


def test_existing_database_ack_suppresses_screening_and_delivery(tmp_path, monkeypatch):
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    store.acquire()
    state, revision = store.load()
    state.setdefault('alerted_urls', {})[item.url] = {'company': 'Prior', 'job_id': 'previous'}
    store.save(state, revision)
    store.release()
    assert main.do_run(args, database=store, screening=gate()) == 0
    session.post.assert_not_called()
    sender.send_job_alert.assert_not_called()
    assert source.read_bytes() == original
    with sqlite3.connect(path) as connection:
        after, _ = DatabaseState(connection).load()
    assert after['alerted_urls'][item.url]['job_id'] == 'previous'


def test_database_screening_rechecks_freshness_before_delivery(tmp_path, monkeypatch):
    from types import SimpleNamespace
    main, source, original, item, sender, args, path, store, session, gate = prepare(tmp_path, monkeypatch)
    original_assess = main.assess_freshness
    screen_finished = [False]
    def assess(*args):
        return SimpleNamespace(fresh=False) if screen_finished[0] else original_assess(*args)
    monkeypatch.setattr(main, 'assess_freshness', assess)
    def respond(*args, **kwargs):
        screen_finished[0] = True
        return Response(200, jev_payload())
    session.post.side_effect = respond
    assert main.do_run(args, database=store, screening=gate()) == 0
    sender.send_job_alert.assert_not_called()
    assert session.post.call_count == 1 and source.read_bytes() == original
    with sqlite3.connect(path) as connection:
        state, _ = DatabaseState(connection).load()
    assert not state['companies']['Acme']['seen_jobs']['a']['alerted']
    assert item.id in state['review_queue']


def test_lost_database_reply_during_screening_never_sends_or_retries(tmp_path, monkeypatch):
    import pytest
    from src.database_state import StateBusy
    for phase in ('pending', 'complete'):
        case = tmp_path / phase
        case.mkdir()
        main, source, original, item, sender, args, path, existing, session, gate = prepare(case, monkeypatch)
        raw = existing.db
        class LostReply:
            failed = False
            def execute(self, *args): return raw.execute(*args)
            def rollback(self): return raw.rollback()
            def commit(self):
                raw.commit()
                state = json.loads(raw.execute('SELECT payload FROM jobbie_state WHERE id=1').fetchone()[0])
                if not self.failed and any(x.get('status') == phase for x in state.get('screening', {}).values()):
                    self.failed = True
                    raise OSError('commit response lost')
        connection = LostReply()
        store = DatabaseState(connection)
        assert main.do_run(args, database=store, screening=gate()) == 1
        assert connection.failed and store.unknown
        assert session.post.call_count == (0 if phase == 'pending' else 1)
        sender.send_job_alert.assert_not_called()
        assert source.read_bytes() == original
        with sqlite3.connect(path) as check_db:
            check = DatabaseState(check_db)
            state, _ = check.load()
            assert any(x.get('status') == phase for x in state['screening'].values())
            with pytest.raises(StateBusy):
                check.acquire()


def test_ambiguous_delivery_ack_recovery_never_repeats_screening_or_delivery(tmp_path, monkeypatch):
    for commit_before_error in (False, True):
        case = tmp_path / str(commit_before_error)
        case.mkdir()
        main, source, original, item, sender, args, path, existing, session, gate = prepare(case, monkeypatch)
        raw = existing.db
        class LostAck:
            fail_next = False
            def execute(self, sql, *params):
                if sql.startswith('UPDATE jobbie_state SET'):
                    payload = json.loads(params[0][1])
                    if item.url in payload.get('alerted_urls', {}):
                        self.fail_next = True
                return raw.execute(sql, *params)
            def commit(self):
                if self.fail_next:
                    if commit_before_error:
                        raw.commit()
                    raise OSError('lost commit response')
                raw.commit()
            def rollback(self): return raw.rollback()
        sender.send_job_alert.return_value = True
        assert main.do_run(args, database=DatabaseState(LostAck()), screening=gate()) == 1
        assert session.post.call_count == 1 and sender.send_job_alert.call_count == 1
        raw.close()
        connection = sqlite3.connect(path)
        recovery = DatabaseState(connection)
        checkpoint = recovery.recovery_checkpoint()
        recovery.recover_lock(**checkpoint, writers_stopped=True)
        assert main.do_run(args, database=recovery, screening=gate()) == 0
        assert session.post.call_count == 1 and sender.send_job_alert.call_count == 1
        state, _ = recovery.load()
        assert item.url in state['alerted_urls'] or item.url in state['delivery_attempts']
        assert source.read_bytes() == original
        connection.close()
