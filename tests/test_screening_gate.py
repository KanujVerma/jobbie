import json
from datetime import datetime, timezone
from unittest.mock import MagicMock
import pytest
from cryptography.fernet import Fernet

from src.models import Job
from src.screening_providers import QUESTIONS, ScreeningConfig, ScreeningResult
from src.screening_gate import ScreeningGate

TEST_KEY = Fernet.generate_key()


def job():
    return Job(id='one', company='Acme', title='Engineer', location='United States',
               department=None, category=None, url='https://example.com/job/one',
               source_platform='greenhouse', posted_at=None, detected_at=datetime.now(timezone.utc),
               raw_text='full-time engineer, 0-1 years', role_type='entry-level',
               priority='normal', matched_keywords=(), network_priority=True)


def choices():
    return {q.name: next(iter(q.options)) for q in QUESTIONS}


def gate(screener):
    return ScreeningGate(screener, ScreeningConfig(jev_validated=True, jev_min_confidence=0.5), {'skills': ['private skill']}, 'profile-v1', TEST_KEY)


def test_intent_is_persisted_before_call_and_result_is_reused_without_private_profile():
    state, saved = {}, []
    def persist(): saved.append(json.dumps(state))
    screener = MagicMock()
    def screen(*args):
        assert 'pending' in saved[-1]
        return ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', choices())
    screener.screen.side_effect = screen
    screening = gate(screener)
    assert screening.evaluate(job(), state, persist).route == 'alert'
    assert screening.evaluate(job(), state, persist).route == 'alert'
    assert screener.screen.call_count == 1
    assert 'private skill' not in json.dumps(state)


def test_withdrawn_jev_validation_does_not_reuse_cached_jev_decision():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload, openai_payload
    state = {}; session = MagicMock()
    fallback = openai_payload()
    for answer in fallback['answers']:
        if answer['name'] == 'role_category':
            answer['choice'] = 'unrelated'
            for option in answer['probabilities']:
                option['probability'] = float(option['value'] == 'unrelated')
    session.post.side_effect = [Response(200, jev_payload()), Response(200, fallback)]
    first = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    later = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=False,
                            openai_token='o', openai_budget_verified=True, decisions_validated=True,
                            reasoning_credential_version='verified-v1')
    assert ScreeningGate(Screeners(session=session), first, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'alert'
    assert ScreeningGate(Screeners(session=session), later, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'exclude'
    assert session.post.call_count == 2
    assert session.post.call_args_list[-1].args[0] == 'https://api.openai.com/v1/decisions'


def test_withdrawn_validation_with_no_alternative_defers_and_preserves_cache():
    from copy import deepcopy
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    state = {}; session = MagicMock(); session.post.return_value = Response(200, jev_payload())
    active = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    gate1 = ScreeningGate(Screeners(session=session), active, {}, 'v1', TEST_KEY)
    assert gate1.evaluate(job(), state, lambda: None).route == 'alert'
    previous = deepcopy(state['screening'])
    paused = ScreeningGate(Screeners(session=session), ScreeningConfig(), {}, 'v1', TEST_KEY)
    assert paused.evaluate(job(), state, lambda: None).route == 'defer'
    assert state['screening'] == previous and session.post.call_count == 1
    assert gate1.evaluate(job(), state, lambda: None).route == 'alert'
    assert session.post.call_count == 1


def test_withdrawn_decisions_validation_requires_validated_responses_result():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, openai_payload
    state = {}; session = MagicMock()
    revised = choices(); revised['role_category'] = 'unrelated'
    responses = {'status': 'completed', 'model': 'gpt-6-luna', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(revised)}]}]}
    session.post.side_effect = [Response(200, openai_payload()), Response(200, responses)]
    first = ScreeningConfig(openai_token='o', openai_budget_verified=True, decisions_validated=True,
                            reasoning_credential_version='verified-v1')
    later = ScreeningConfig(openai_token='o', openai_budget_verified=True, responses_validated=True,
                            reasoning_credential_version='verified-v1')
    assert ScreeningGate(Screeners(session=session), first, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'alert'
    assert ScreeningGate(Screeners(session=session), later, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'exclude'
    assert session.post.call_count == 2
    assert session.post.call_args_list[-1].args[0] == 'https://api.openai.com/v1/responses'


def test_uncertain_outcome_blocks_retry_even_after_content_or_profile_change():
    state = {}
    screener = MagicMock()
    screener.screen.return_value = ScreeningResult('deferred', reason='uncertain')
    screening = gate(screener)
    assert screening.evaluate(job(), state, lambda: None).route == 'defer'
    changed = job().__class__(**{**job().__dict__, 'raw_text': 'changed description'})
    assert ScreeningGate(screener, ScreeningConfig(), {}, 'profile-v2', TEST_KEY).evaluate(changed, state, lambda: None).route == 'defer'
    assert screener.screen.call_count == 1


def test_jev_402_remains_pending_after_state_reload(tmp_path):
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response
    path = tmp_path / 'state.json'
    session = MagicMock()
    session.post.return_value = Response(402)
    cfg = ScreeningConfig(jev_token='test', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                          openai_token='fallback', openai_budget_verified=True, decisions_validated=True)
    state = {}
    persist = lambda: path.write_text(json.dumps(state))
    first = ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY)
    assert first.evaluate(job(), state, persist).route == 'defer'
    state = json.loads(path.read_text())
    assert next(iter(state['screening'].values()))['status'] == 'pending'
    restarted = ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY)
    assert restarted.evaluate(job(), state, persist).route == 'defer'
    assert session.post.call_count == 1


def test_ambiguous_jev_response_is_deferred_without_stale_pending(tmp_path):
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(
        choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock()
    session.post.return_value = Response(200, body)
    cfg = ScreeningConfig(jev_token='test', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    path = tmp_path / 'state.json'
    state = {}
    persist = lambda: path.write_text(json.dumps(state))
    first = ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY)
    assert first.evaluate(job(), state, persist).route == 'defer'
    state = json.loads(path.read_text())
    deferred = next(iter(state['screening'].values()))
    assert deferred['status'] == 'deferred' and deferred['reported_model'] == 'jev-1.14.0'
    assert 'work_authorization' not in json.dumps(state)
    restarted = ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY)
    assert restarted.evaluate(job(), state, persist).route == 'defer'
    assert session.post.call_count == 1
    assert restarted.evaluate(replace(job(), raw_text='changed description'), state, persist).route == 'defer'
    assert session.post.call_count == 2


def test_changing_jev_threshold_reconsiders_a_previously_deferred_result():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['employment_type'].update(
        confidence=0.4, probabilities={'compatible': 0.6, 'incompatible': 0.2, 'unknown': 0.2})
    session = MagicMock(); session.post.return_value = Response(200, body)
    first = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    later = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.3)
    state = {}
    assert ScreeningGate(Screeners(session=session), first, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert ScreeningGate(Screeners(session=session), later, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'alert'
    assert session.post.call_count == 2


def test_deferred_jev_result_can_be_reconsidered_when_its_validation_is_withdrawn():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload, openai_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(
        choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock()
    session.post.side_effect = [Response(200, body), Response(200, openai_payload())]
    first = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    later = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=False,
                            openai_token='o', openai_budget_verified=True, decisions_validated=True,
                            reasoning_credential_version='verified-v1')
    state = {}
    assert ScreeningGate(Screeners(session=session), first, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert ScreeningGate(Screeners(session=session), later, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'alert'
    assert session.post.call_count == 2


def test_reasoning_can_be_enabled_later_without_repeating_jev():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(
        choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(200, reasoned)]
    first = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    later = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                            openai_token='o', openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v1')
    state = {}
    assert ScreeningGate(Screeners(session=session), first, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert ScreeningGate(Screeners(session=session), later, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'alert'
    assert session.post.call_count == 2
    assert session.post.call_args_list[1].kwargs['json']['model'] == 'gpt-6.2-sol'


@pytest.mark.parametrize('status', [401, 403])
def test_corrected_reasoning_credential_retries_without_repeating_jev(status):
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(status), Response(200, reasoned)]
    def config(token, version):
        return ScreeningConfig(jev_token='jev-private', jev_budget_verified=True, jev_validated=True,
                               jev_min_confidence=0.5, openai_token=token,
                               openai_budget_verified=True, reasoning_validated=True,
                               reasoning_credential_version=version)
    state = {}
    def evaluate(token, version):
        return ScreeningGate(Screeners(session=session), config(token, version), {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route
    assert evaluate('old-private-key', 'verified-old') == 'defer'
    assert evaluate('old-private-key', 'verified-old') == 'defer'
    assert session.post.call_count == 2
    assert 'old-private-key' not in json.dumps(state) and 'jev-private' not in json.dumps(state)
    assert evaluate('new-private-key', 'verified-old') == 'defer'
    assert session.post.call_count == 2
    assert evaluate('new-private-key', 'verified-new') == 'alert'
    assert session.post.call_count == 3
    assert session.post.call_args_list[-1].kwargs['json']['model'] == 'gpt-6.2-sol'


def test_new_job_cannot_use_replacement_key_under_old_verification():
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); replies = [Response(200, body), Response(401), Response(200, body)]
    def config(token):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                               reasoning_credential_version='verified-v1')
    state = {}; snapshots = []; first = job(); second = replace(first, id='two', url='https://example.com/job/two')
    def respond(url, **kwargs):
        if url.startswith('https://api.openai.com/'):
            assert 'screening_openai_credentials' in json.loads(snapshots[-1])
        return replies.pop(0)
    session.post.side_effect = respond
    persist = lambda: snapshots.append(json.dumps(state))
    assert ScreeningGate(Screeners(session=session), config('old-key'), {}, 'v1', TEST_KEY).evaluate(first, state, persist).route == 'defer'
    state = json.loads(snapshots[-1])
    assert ScreeningGate(Screeners(session=session), config('new-key'), {}, 'v1', TEST_KEY).evaluate(second, state, persist).route == 'defer'
    assert session.post.call_count == 3
    assert session.post.call_args_list[-1].kwargs['json']['model'] == 'jev-latest'
    assert 'old-key' not in json.dumps(state) and 'new-key' not in json.dumps(state)


def test_successful_reasoning_allows_a_new_verified_credential_version():
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(200, reasoned),
                                                       Response(200, body), Response(200, reasoned)]
    def config(token, version):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                               reasoning_credential_version=version)
    state = {}; first = job(); second = replace(first, id='two', url='https://example.com/job/two')
    assert ScreeningGate(Screeners(session=session), config('old-key', 'v1'), {}, 'v1', TEST_KEY).evaluate(first, state, lambda: None).route == 'alert'
    assert ScreeningGate(Screeners(session=session), config('new-key', 'v2'), {}, 'v1', TEST_KEY).evaluate(second, state, lambda: None).route == 'alert'
    assert session.post.call_count == 4


def test_restored_verified_key_recovers_job_blocked_by_replacement():
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(401),
                                                       Response(200, body), Response(200, reasoned)]
    def config(token):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                               reasoning_credential_version='verified-v1')
    state = {}; first = job(); second = replace(first, id='two', url='https://example.com/job/two')
    def evaluate(item, token):
        return ScreeningGate(Screeners(session=session), config(token), {}, 'v1', TEST_KEY).evaluate(item, state, lambda: None).route
    assert evaluate(first, 'old-key') == 'defer'
    assert evaluate(second, 'new-key') == 'defer'
    assert evaluate(second, 'new-key') == 'defer'
    assert session.post.call_count == 3
    assert evaluate(second, 'old-key') == 'alert'
    assert session.post.call_count == 4


def test_replacement_key_cannot_use_luna_fallback_under_old_verification():
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(401), Response(401)]
    def config(token):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                               decisions_validated=True, responses_validated=True, reasoning_credential_version='verified-v1')
    state = {}; first = job(); second = replace(first, id='two', url='https://example.com/job/two')
    assert ScreeningGate(Screeners(session=session), config('old-key'), {}, 'v1', TEST_KEY).evaluate(first, state, lambda: None).route == 'defer'
    assert ScreeningGate(Screeners(session=session), config('new-key'), {}, 'v1', TEST_KEY).evaluate(second, state, lambda: None).route == 'defer'
    assert session.post.call_count == 3
    assert session.post.call_args_list[-1].kwargs['json']['model'] == 'jev-latest'


def test_previous_verification_version_cannot_be_reassigned_after_rotation():
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(401),
                                                       Response(200, body), Response(401), Response(200, body)]
    state = {}
    def evaluate(index, token, version):
        item = replace(job(), id=str(index), url=f'https://example.com/job/{index}')
        cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                              openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                              reasoning_credential_version=version)
        return ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(item, state, lambda: None).route
    assert evaluate(1, 'first-key', 'v1') == 'defer'
    assert evaluate(2, 'second-key', 'v2') == 'defer'
    assert evaluate(3, 'third-key', 'v1') == 'defer'
    assert session.post.call_count == 5
    assert session.post.call_args_list[-1].kwargs['json']['model'] == 'jev-latest'


def test_failed_credential_binding_save_never_calls_reasoner():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); session.post.return_value = Response(200, body)
    cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                          openai_token='o', openai_budget_verified=True, reasoning_validated=True,
                          reasoning_credential_version='v1')
    state = {}
    def persist():
        if 'screening_openai_credentials' in state:
            raise OSError('synthetic save failure')
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(job(), state, persist).route == 'defer'
    assert session.post.call_count == 1
    assert next(iter(state['screening'].values()))['status'] == 'pending'


def test_deferred_while_disabled_cannot_use_changed_key_under_old_verification():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(200, reasoned)]
    def config(token, enabled):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=enabled, reasoning_validated=enabled,
                               reasoning_credential_version='verified-v1')
    state = {}; item = job()
    assert ScreeningGate(Screeners(session=session), config('old-key', False), {}, 'v1', TEST_KEY).evaluate(item, state, lambda: None).route == 'defer'
    assert ScreeningGate(Screeners(session=session), config('new-key', True), {}, 'v1', TEST_KEY).evaluate(item, state, lambda: None).route == 'defer'
    assert session.post.call_count == 1
    assert ScreeningGate(Screeners(session=session), config('old-key', True), {}, 'v1', TEST_KEY).evaluate(item, state, lambda: None).route == 'alert'
    assert session.post.call_count == 2


def test_legacy_deferred_record_without_key_binding_requires_new_version():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); session.post.return_value = Response(200, body)
    def config(token, enabled):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=enabled, reasoning_validated=enabled,
                               reasoning_credential_version='verified-v1')
    state = {}; item = job()
    assert ScreeningGate(Screeners(session=session), config('old-key', False), {}, 'v1', TEST_KEY).evaluate(item, state, lambda: None).route == 'defer'
    record = next(iter(state['screening'].values()))
    cipher = Fernet(TEST_KEY)
    payload = json.loads(cipher.decrypt(record['ciphertext'].encode('ascii')))
    payload['reasoning_key_tag'] = None
    record['ciphertext'] = cipher.encrypt(json.dumps(payload).encode('utf-8')).decode('ascii')
    assert ScreeningGate(Screeners(session=session), config('new-key', True), {}, 'v1', TEST_KEY).evaluate(item, state, lambda: None).route == 'defer'
    assert session.post.call_count == 1


def test_legacy_completed_openai_result_without_binding_blocks_new_calls():
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, openai_payload
    session = MagicMock(); session.post.return_value = Response(200, openai_payload())
    cfg = ScreeningConfig(openai_token='test', openai_budget_verified=True, decisions_validated=True,
                          reasoning_credential_version='verified-v1')
    state = {}; first = job(); second = replace(first, id='two', url='https://example.com/job/two')
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(first, state, lambda: None).route == 'alert'
    state.pop('screening_openai_credentials')
    record = next(iter(state['screening'].values()))
    cipher = Fernet(TEST_KEY)
    payload = json.loads(cipher.decrypt(record['ciphertext'].encode('ascii')))
    payload.pop('reasoning_key_tag'); payload.pop('reasoning_credential_version')
    record['ciphertext'] = cipher.encrypt(json.dumps(payload).encode('utf-8')).decode('ascii')
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(second, state, lambda: None).route == 'defer'
    assert session.post.call_count == 1


def test_legacy_pending_result_without_binding_blocks_new_openai_call():
    from dataclasses import replace
    import requests
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); session.post.side_effect = [requests.Timeout('unknown'), Response(200, body)]
    cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                          openai_token='o', openai_budget_verified=True, reasoning_validated=True,
                          reasoning_credential_version='verified-v1')
    state = {}; first = job(); second = replace(first, id='two', url='https://example.com/job/two')
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(first, state, lambda: None).route == 'defer'
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(second, state, lambda: None).route == 'defer'
    assert session.post.call_count == 2
    assert session.post.call_args_list[-1].kwargs['json']['model'] == 'jev-latest'


def test_job_recovers_when_unrelated_pending_record_is_reconciled():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(200, reasoned)]
    def config(token):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                               reasoning_credential_version='verified-v1')
    state = {'screening': {'unrelated': {'status': 'pending'}}}; snapshots = []
    persist = lambda: snapshots.append(json.dumps(state))
    def evaluate(token):
        return ScreeningGate(Screeners(session=session), config(token), {}, 'v1', TEST_KEY).evaluate(job(), state, persist).route
    assert evaluate('original-key') == 'defer'
    assert session.post.call_count == 1
    saved_count = len(snapshots)
    assert evaluate('original-key') == 'defer'
    assert len(snapshots) == saved_count and session.post.call_count == 1
    state['screening'].pop('unrelated')  # Simulated, externally verified reconciliation.
    assert evaluate('replacement-key') == 'defer'
    assert session.post.call_count == 1
    assert evaluate('original-key') == 'alert'
    assert session.post.call_count == 2


def test_corrected_key_cannot_bypass_unknown_reasoning_cooldown():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(429)]
    def config(token):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                               reasoning_credential_version='verified-v1' if token == 'old-key' else 'verified-v2')
    state = {}
    for token in ('old-key', 'new-key'):
        assert ScreeningGate(Screeners(session=session), config(token), {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert session.post.call_count == 2
    assert state['screening_provider_limits']['https://api.openai.com/v1/responses'] is None


def test_corrected_key_waits_for_known_reasoning_deadline(monkeypatch):
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    import src.screening_gate as gate_module
    now = [1000.0]
    monkeypatch.setattr(gate_module.time, 'time', lambda: now[0])
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body),
        Response(429, headers={'Retry-After': '120'}), Response(200, reasoned)]
    def config(token):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                               reasoning_credential_version='verified-v1' if token == 'old-key' else 'verified-v2')
    state = {}
    def evaluate(token):
        gate = ScreeningGate(Screeners(session=session, clock=lambda: now[0]), config(token), {}, 'v1', TEST_KEY)
        return gate.evaluate(job(), state, lambda: None).route
    assert evaluate('old-key') == 'defer'
    assert evaluate('new-key') == 'defer'
    assert session.post.call_count == 2
    now[0] += 121
    assert evaluate('new-key') == 'alert'
    assert session.post.call_count == 3


def test_restored_verified_key_recovers_job_seen_during_cooldown(monkeypatch):
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    import src.screening_gate as gate_module
    now = [1000.0]
    monkeypatch.setattr(gate_module.time, 'time', lambda: now[0])
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body),
        Response(429, headers={'Retry-After': '120'}), Response(200, body), Response(200, reasoned)]
    def config(token):
        return ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                               openai_token=token, openai_budget_verified=True, reasoning_validated=True,
                               reasoning_credential_version='verified-v1')
    state = {}; first = job(); second = replace(first, id='two', url='https://example.com/job/two')
    def evaluate(item, token):
        gate = ScreeningGate(Screeners(session=session, clock=lambda: now[0]), config(token), {}, 'v1', TEST_KEY)
        return gate.evaluate(item, state, lambda: None).route
    assert evaluate(first, 'verified-key') == 'defer'
    assert evaluate(second, 'replacement-key') == 'defer'
    assert session.post.call_count == 3
    now[0] += 121
    assert evaluate(second, 'verified-key') == 'alert'
    assert session.post.call_count == 4
    assert session.post.call_args_list[-1].kwargs['json']['model'] == 'gpt-6.2-sol'


@pytest.mark.parametrize('initially_ready', [False, True])
@pytest.mark.parametrize(('before', 'after'), [
    ('incompatible', 'compatible'), ('incompatible', 'unknown'), ('compatible', 'incompatible')])
def test_disagreement_on_factual_eligibility_never_alerts(initially_ready, before, after):
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['education'].update(choice=before,
        probabilities={value: float(value == before) for value in ('compatible', 'incompatible', 'unknown')})
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    resolved = choices(); resolved['education'] = after
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(resolved)}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(200, reasoned)]
    cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                          openai_token='o', openai_budget_verified=True, reasoning_validated=initially_ready,
                          reasoning_credential_version='verified-v1')
    state = {}
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    if not initially_ready:
        cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                              openai_token='o', openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v1')
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert session.post.call_count == 2


def test_unpromising_deferred_role_does_not_trigger_later_reasoning():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['role_category'].update(choice='unrelated',
        probabilities={'priority': 0, 'other_software': 0, 'unrelated': 1, 'unknown': 0})
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); session.post.return_value = Response(200, body)
    first = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    later = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                            openai_token='o', openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v1')
    state = {}
    assert ScreeningGate(Screeners(session=session), first, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert ScreeningGate(Screeners(session=session), later, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert session.post.call_count == 1


@pytest.mark.parametrize('outcome', ['timeout', 402, 503])
def test_unknown_reasoning_outcome_is_not_retried_after_restart(outcome):
    import requests
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(
        choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    failure = requests.Timeout('unknown') if outcome == 'timeout' else Response(outcome)
    session = MagicMock(); session.post.side_effect = [Response(200, body), failure]
    cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                          openai_token='o', openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v1')
    state = {}; snapshots = []
    persist = lambda: snapshots.append(json.dumps(state))
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(job(), state, persist).route == 'defer'
    state = json.loads(snapshots[-1])
    assert next(iter(state['screening'].values()))['status'] == 'pending'
    rotated = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                              openai_token='replacement', openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v2')
    assert ScreeningGate(Screeners(session=session), rotated, {}, 'v1', TEST_KEY).evaluate(job(), state, persist).route == 'defer'
    assert session.post.call_count == 2


def test_reasoning_cooldown_retries_without_repeating_jev(monkeypatch):
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    import src.screening_gate as gate_module
    now = [1000.0]
    monkeypatch.setattr(gate_module.time, 'time', lambda: now[0])
    body = jev_payload()
    body['answers']['work_authorization'].update(
        choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock()
    session.post.side_effect = [Response(200, body), Response(429, headers={'Retry-After': '120'}),
                                Response(200, reasoned)]
    cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                          openai_token='o', openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v1')
    state = {}
    def make_gate():
        return ScreeningGate(Screeners(session=session, clock=lambda: now[0]), cfg, {}, 'v1', TEST_KEY)
    assert make_gate().evaluate(job(), state, lambda: None).route == 'defer'
    assert make_gate().evaluate(job(), state, lambda: None).route == 'defer'
    assert session.post.call_count == 2
    now[0] += 121
    assert make_gate().evaluate(job(), state, lambda: None).route == 'alert'
    assert session.post.call_count == 3
    assert session.post.call_args_list[-1].kwargs['json']['model'] == 'gpt-6.2-sol'


@pytest.mark.parametrize(('delay', 'advance_during_save'), [(0, 0), (5, 6)])
def test_expired_reasoning_deadline_retries_without_repeating_jev(monkeypatch, delay, advance_during_save):
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    import src.screening_gate as gate_module
    now = [1000.0]; advanced = [False]
    monkeypatch.setattr(gate_module.time, 'time', lambda: now[0])
    body = jev_payload()
    body['answers']['work_authorization'].update(choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    reasoned = {'status': 'completed', 'model': 'gpt-6.2-sol', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(choices())}]}]}
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(429, headers={'Retry-After': str(delay)}), Response(200, reasoned)]
    cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                          openai_token='o', openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v1')
    state = {}
    def persist():
        if not advanced[0] and 'https://api.openai.com/v1/responses' in state.get('screening_provider_limits', {}):
            now[0] += advance_during_save
            advanced[0] = True
    def make_gate():
        return ScreeningGate(Screeners(session=session, clock=lambda: now[0]), cfg, {}, 'v1', TEST_KEY)
    assert make_gate().evaluate(job(), state, persist).route == 'defer'
    assert make_gate().evaluate(job(), state, persist).route == 'alert'
    assert session.post.call_count == 3


def test_reasoning_429_without_deadline_does_not_retry():
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    body = jev_payload()
    body['answers']['work_authorization'].update(
        choice='unknown', confidence=0.7,
        probabilities={'compatible': 0.2, 'incompatible': 0.1, 'unknown': 0.7})
    session = MagicMock(); session.post.side_effect = [Response(200, body), Response(429)]
    cfg = ScreeningConfig(jev_token='j', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5,
                          openai_token='o', openai_budget_verified=True, reasoning_validated=True, reasoning_credential_version='verified-v1')
    state = {}
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert state['screening_provider_limits']['https://api.openai.com/v1/responses'] is None
    assert ScreeningGate(Screeners(session=session), cfg, {}, 'v1', TEST_KEY).evaluate(job(), state, lambda: None).route == 'defer'
    assert session.post.call_count == 2


def test_no_provider_and_persist_failure_never_send_a_request():
    screener = MagicMock()
    screening = gate(screener)
    def failed(): raise OSError('no disk')
    assert screening.evaluate(job(), {}, failed).route == 'defer'
    screener.screen.assert_not_called()


def test_incompatible_and_unknown_roles_are_not_alerted():
    for name, value, expected in [('education', 'incompatible', 'exclude'),
                                  ('role_category', 'unknown', 'defer')]:
        c = choices(); c[name] = value
        screener = MagicMock()
        screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', c)
        assert gate(screener).evaluate(job(), {}, lambda: None).route == expected


@pytest.mark.parametrize('field', ['employment_type', 'education', 'required_experience',
                                   'graduation', 'work_authorization', 'geographic_eligibility'])
@pytest.mark.parametrize('network', [True, False])
def test_unknown_eligibility_is_retained_for_review_including_cached_result(field, network):
    from dataclasses import replace
    c = choices(); c[field] = 'unknown'
    screener = MagicMock()
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', c)
    screening = gate(screener)
    state = {}
    opportunity = replace(job(), network_priority=network)
    assert screening.evaluate(opportunity, state, lambda: None).route == 'defer'
    assert screening.evaluate(opportunity, state, lambda: None).route == 'defer'
    assert screener.screen.call_count == 1


@pytest.mark.parametrize('field', ['required_experience', 'graduation'])
@pytest.mark.parametrize(('complete', 'route'), [(True, 'alert'), (False, 'defer'), (None, 'defer')])
def test_absent_requirement_needs_complete_description_including_cached_result(field, complete, route):
    from dataclasses import replace
    c = choices(); c[field] = 'not_stated'
    screener = MagicMock()
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', c)
    screening = gate(screener); state = {}
    opportunity = replace(job(), description_complete=complete)
    assert screening.evaluate(opportunity, state, lambda: None).route == route
    assert screening.evaluate(opportunity, state, lambda: None).route == route
    assert screener.screen.call_count == 1


def test_description_completeness_change_invalidates_cached_decision():
    from dataclasses import replace
    c = choices(); c['graduation'] = 'not_stated'
    screener = MagicMock()
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', c)
    screening = gate(screener); state = {}
    assert screening.evaluate(replace(job(), description_complete=True), state, lambda: None).route == 'alert'
    assert screening.evaluate(replace(job(), description_complete=False), state, lambda: None).route == 'defer'
    assert screener.screen.call_count == 2


def test_changed_screening_policy_reassesses_cached_results(monkeypatch):
    import src.screening_gate as screening_gate
    screener = MagicMock()
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', choices())
    screening = gate(screener); state = {}
    monkeypatch.setattr(screening_gate, 'POLICY', 'old-policy')
    assert screening.evaluate(job(), state, lambda: None).route == 'alert'
    monkeypatch.setattr(screening_gate, 'POLICY', 'new-policy')
    assert screening.evaluate(job(), state, lambda: None).route == 'alert'
    assert screener.screen.call_count == 2


def test_screened_alert_is_concise_and_does_not_include_private_profile():
    from dataclasses import replace
    from src.notifier import build_job_embed
    screened = replace(job(), screening_role='priority', screening_fit='strong')
    embed = build_job_embed(screened)
    text = json.dumps(embed)
    assert 'Priority role' in text and 'Strong fit' in text
    assert 'Not disclosed' not in text and 'Deterministic screen' not in text
    assert 'private skill' not in text
    assert embed['url'] == screened.url


def test_cached_choices_are_encrypted_and_tampering_fails_closed():
    state = {}
    screener = MagicMock()
    c = choices(); c['work_authorization'] = 'compatible'
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', c)
    screening = gate(screener)
    assert screening.evaluate(job(), state, lambda: None).route == 'alert'
    assert 'work_authorization' not in json.dumps(state)
    entry = next(iter(state['screening'].values()))
    entry['ciphertext'] = entry['ciphertext'][:-3] + 'xxx'
    assert screening.evaluate(job(), state, lambda: None).route == 'defer'
    assert screener.screen.call_count == 1


def test_changed_profile_invalidates_cache_without_storing_private_text():
    state = {}
    screener = MagicMock()
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', choices())
    assert gate(screener).evaluate(job(), state, lambda: None).route == 'alert'
    revised = ScreeningGate(screener, ScreeningConfig(jev_validated=True, jev_min_confidence=0.5), {'skills': ['other private skill']}, 'profile-v1', TEST_KEY)
    assert revised.evaluate(job(), state, lambda: None).route == 'alert'
    assert screener.screen.call_count == 2
    assert 'private skill' not in json.dumps(state)


def test_responses_ambiguous_or_invalid_result_keeps_intent_after_restart(tmp_path):
    import requests
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response
    outcomes = [requests.Timeout('timeout'), Response(503), Response(400),
                Response(200, ValueError('invalid JSON')), Response(200, {}),
                Response(200, {'status': 'completed', 'output': [
                    {'type': 'message', 'content': [{'type': 'refusal'}]}]})]
    for outcome in outcomes:
        path = tmp_path / 'state.json'
        session = MagicMock()
        if isinstance(outcome, Exception):
            session.post.side_effect = outcome
        else:
            session.post.return_value = outcome
        cfg = ScreeningConfig(openai_token='test', openai_budget_verified=True, responses_validated=True,
                              reasoning_credential_version='verified-v1')
        screening = ScreeningGate(Screeners(session=session, sleep=lambda _: None), cfg, {}, 'v1', TEST_KEY)
        state = {}
        persist = lambda: path.write_text(json.dumps(state))
        assert screening.evaluate(job(), state, persist).route == 'defer'
        state = json.loads(path.read_text())
        assert next(iter(state['screening'].values()))['status'] == 'pending'
        restarted = ScreeningGate(Screeners(session=session, sleep=lambda _: None), cfg, {}, 'v1', TEST_KEY)
        assert restarted.evaluate(job(), state, persist).route == 'defer'
        assert session.post.call_count == 1


def test_corrected_input_is_not_blocked_by_pre_request_rejection_after_restart(tmp_path):
    from dataclasses import replace
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    path = tmp_path / 'state.json'
    session = MagicMock()
    session.post.return_value = Response(200, jev_payload())
    cfg = ScreeningConfig(jev_token='test', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    state = {}
    persist = lambda: path.write_text(json.dumps(state))
    screening = ScreeningGate(Screeners(session=session, sleep=lambda _: None), cfg, {}, 'v1', TEST_KEY)
    assert screening.evaluate(replace(job(), raw_text=''), state, persist).route == 'defer'
    session.post.assert_not_called()
    state = json.loads(path.read_text())
    restarted = ScreeningGate(Screeners(session=session, sleep=lambda _: None), cfg, {}, 'v1', TEST_KEY)
    assert restarted.evaluate(job(), state, persist).route == 'alert'
    assert session.post.call_count == 1


def test_failed_intent_save_can_recover_after_later_successful_save_and_restart(tmp_path):
    from src.screening_providers import Screeners
    from tests.test_screening_providers import Response, jev_payload
    path = tmp_path / 'state.json'
    session = MagicMock()
    session.post.return_value = Response(200, jev_payload())
    cfg = ScreeningConfig(jev_token='test', jev_budget_verified=True, jev_validated=True, jev_min_confidence=0.5)
    state = {}
    def failed_save():
        path.write_text(json.dumps(state))
        raise OSError('failure after writing but before provider call')
    screening = ScreeningGate(Screeners(session=session, sleep=lambda _: None), cfg, {}, 'v1', TEST_KEY)
    assert screening.evaluate(job(), state, failed_save).route == 'defer'
    session.post.assert_not_called()
    # A later scanner save should not publish an unexecuted intent.
    path.write_text(json.dumps(state))
    state = json.loads(path.read_text())
    restarted = ScreeningGate(Screeners(session=session, sleep=lambda _: None), cfg, {}, 'v1', TEST_KEY)
    assert restarted.evaluate(job(), state, lambda: path.write_text(json.dumps(state))).route == 'alert'
    assert session.post.call_count == 1


def test_failed_intent_save_restores_existing_cached_classification():
    from dataclasses import replace
    state = {}
    screener = MagicMock()
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', choices())
    screening = gate(screener)
    assert screening.evaluate(job(), state, lambda: None).route == 'alert'
    def fail():
        raise OSError('unavailable')
    assert screening.evaluate(replace(job(), raw_text='new text'), state, fail).route == 'defer'
    assert screening.evaluate(job(), state, lambda: None).route == 'alert'
    assert screener.screen.call_count == 1
