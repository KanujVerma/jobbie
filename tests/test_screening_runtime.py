from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from tests.test_delivery_uncertainty import setup_run


@pytest.mark.parametrize(('provider', 'token_env', 'budget_env', 'flag', 'version_env'), [
    ('jev', 'JEV_API_KEY', 'JOBBIE_JEV_BUDGET_VERIFIED', 'JOBBIE_JEV_VALIDATED', 'JOBBIE_JEV_VALIDATED_POLICY'),
    ('decisions', 'OPENAI_API_KEY', 'JOBBIE_OPENAI_BUDGET_VERIFIED', 'JOBBIE_OPENAI_DECISIONS_VALIDATED', 'JOBBIE_OPENAI_DECISIONS_VALIDATED_POLICY'),
    ('responses', 'OPENAI_API_KEY', 'JOBBIE_OPENAI_BUDGET_VERIFIED', 'JOBBIE_OPENAI_RESPONSES_VALIDATED', 'JOBBIE_OPENAI_RESPONSES_VALIDATED_POLICY'),
])
@pytest.mark.parametrize('validated_policy', [None, 'screening-v2'])
def test_old_provider_validation_does_not_enable_changed_contract(monkeypatch, provider, token_env, budget_env, flag, version_env, validated_policy):
    from src.screening_runtime import configured_screening
    for name in ('JEV_API_KEY', 'OPENAI_API_KEY', 'JOBBIE_JEV_VALIDATED',
                 'JOBBIE_OPENAI_DECISIONS_VALIDATED', 'JOBBIE_OPENAI_RESPONSES_VALIDATED'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(token_env, 'synthetic')
    monkeypatch.setenv(budget_env, 'true')
    monkeypatch.setenv(flag, 'true')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    if validated_policy is None:
        monkeypatch.delenv(version_env, raising=False)
    else:
        monkeypatch.setenv(version_env, validated_policy)
    with pytest.raises(ValueError, match='no verified screening provider'):
        configured_screening()


@pytest.mark.parametrize(('token_env', 'budget_env', 'flag'), [
    ('JEV_API_KEY', 'JOBBIE_JEV_BUDGET_VERIFIED', 'JOBBIE_JEV_VALIDATED'),
    ('OPENAI_API_KEY', 'JOBBIE_OPENAI_BUDGET_VERIFIED', 'JOBBIE_OPENAI_DECISIONS_VALIDATED'),
    ('OPENAI_API_KEY', 'JOBBIE_OPENAI_BUDGET_VERIFIED', 'JOBBIE_OPENAI_RESPONSES_VALIDATED'),
])
def test_current_policy_validation_enables_only_attested_provider(monkeypatch, token_env, budget_env, flag):
    from cryptography.fernet import Fernet
    from src.screening_runtime import configured_screening
    for name in ('JEV_API_KEY', 'OPENAI_API_KEY', 'JOBBIE_JEV_VALIDATED',
                 'JOBBIE_OPENAI_DECISIONS_VALIDATED', 'JOBBIE_OPENAI_RESPONSES_VALIDATED',
                 'JOBBIE_SCREENING_PROFILE_FILE'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(token_env, 'synthetic')
    monkeypatch.setenv(budget_env, 'true')
    monkeypatch.setenv(flag, 'true')
    monkeypatch.setenv(flag + '_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_JSON', '{"skills":["synthetic"]}')
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    config = configured_screening().config
    assert (config.jev_validated, config.decisions_validated, config.responses_validated) == (
        flag == 'JOBBIE_JEV_VALIDATED', flag == 'JOBBIE_OPENAI_DECISIONS_VALIDATED',
        flag == 'JOBBIE_OPENAI_RESPONSES_VALIDATED')


def test_runtime_requires_a_jev_threshold_before_constructing_live_gate(monkeypatch):
    import pytest
    from src.screening_runtime import configured_screening
    monkeypatch.setenv('JEV_API_KEY', 'synthetic')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.delenv('JOBBIE_JEV_MIN_CONFIDENCE', raising=False)
    with pytest.raises(ValueError, match='calibration'):
        configured_screening()


def test_authorized_jev_needs_no_budget_attestation(monkeypatch):
    from cryptography.fernet import Fernet
    from src.screening_runtime import configured_screening
    monkeypatch.delenv('JOBBIE_JEV_BUDGET_VERIFIED', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('JOBBIE_SCREENING_PROFILE_FILE', raising=False)
    monkeypatch.setenv('JEV_API_KEY', 'synthetic')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_JSON', '{"skills":["synthetic"]}')
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    assert configured_screening().config.jev_validated


def test_runtime_wires_reasoning_validation_and_calibrated_threshold(monkeypatch):
    import json
    from cryptography.fernet import Fernet
    from src.screening_runtime import configured_screening
    monkeypatch.setenv('JEV_API_KEY', 'synthetic')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    monkeypatch.setenv('OPENAI_API_KEY', 'synthetic')
    monkeypatch.setenv('JOBBIE_OPENAI_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_OPENAI_REASONING_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_OPENAI_REASONING_VALIDATED_POLICY', 'screening-v2')
    monkeypatch.setenv('JOBBIE_OPENAI_REASONING_CREDENTIAL_VERSION', 'verified-v1')
    monkeypatch.delenv('JOBBIE_SCREENING_PROFILE_FILE', raising=False)
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_JSON', json.dumps({'skills': ['synthetic']}))
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    gate = configured_screening()
    assert gate.config.jev_min_confidence == 0.5 and gate.config.reasoning_validated is False
    monkeypatch.setenv('JOBBIE_OPENAI_REASONING_VALIDATED_POLICY', 'screening-v3')
    assert configured_screening().config.reasoning_validated is True


def test_deferred_screen_is_retained_and_never_sent_or_acknowledged(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    gate = MagicMock()
    gate.evaluate.return_value = SimpleNamespace(route='defer')
    assert main.do_run(args, screening=gate) == 0
    sender.send_job_alert.assert_not_called()
    import json
    state = json.loads(path.read_text())
    assert not state['companies']['Acme']['seen_jobs']['a']['alerted']
    assert item.id in state['review_queue']


def test_successful_screen_uses_existing_delivery_and_does_not_repeat_after_ack(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    gate = MagicMock()
    gate.evaluate.return_value = SimpleNamespace(route='alert', role_category='priority', profile_fit='strong')
    sender.send_job_alert.return_value = True
    assert main.do_run(args, screening=gate) == 0
    assert main.do_run(args, screening=gate) == 0
    assert gate.evaluate.call_count == 1
    assert sender.send_job_alert.call_count == 1


def test_dry_run_never_invokes_screening(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    args.dry_run = True
    gate = MagicMock()
    assert main.do_run(args, screening=gate) == 0
    gate.evaluate.assert_not_called()


def test_freshness_is_rechecked_after_screening_before_delivery(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    original = main.assess_freshness
    done = [False]
    monkeypatch.setattr(main, 'assess_freshness', lambda *a: SimpleNamespace(fresh=False) if done[0] else original(*a))
    gate = MagicMock()
    def screen(*args):
        done[0] = True
        return SimpleNamespace(route='alert', role_category='priority', profile_fit='strong')
    gate.evaluate.side_effect = screen
    assert main.do_run(args, screening=gate) == 0
    sender.send_job_alert.assert_not_called()
    import json
    state = json.loads(path.read_text())
    assert not state['companies']['Acme']['seen_jobs']['a']['alerted']
    assert item.id in state['review_queue']


def test_missing_webhook_does_not_pay_for_screening(tmp_path, monkeypatch):
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    monkeypatch.delenv('DISCORD_WEBHOOK_URL')
    monkeypatch.setattr(main, 'load_dotenv', lambda: None)
    gate = MagicMock()
    assert main.do_run(args, screening=gate) == 0
    gate.evaluate.assert_not_called()


def test_real_gate_cache_survives_scanner_restart_and_failed_delivery(tmp_path, monkeypatch):
    import json
    from cryptography.fernet import Fernet
    from src.screening_gate import ScreeningGate
    from src.screening_providers import ScreeningConfig, ScreeningResult, QUESTIONS
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    screener = MagicMock()
    choices = {q.name: next(iter(q.options)) for q in QUESTIONS}
    screener.screen.return_value = ScreeningResult('screened', 'typesafe', 'jev-latest', 'jev-1.14.0', choices)
    gate = ScreeningGate(screener, ScreeningConfig(jev_validated=True, jev_min_confidence=0.5), {'skills': ['private value']}, 'v1', Fernet.generate_key())
    # Outside the network the scanner requires strong profile fit.
    sender.send_job_alert.side_effect = [False, True]
    assert main.do_run(args, screening=gate) == 0
    assert main.do_run(args, screening=gate) == 0
    assert screener.screen.call_count == 1 and sender.send_job_alert.call_count == 2
    persisted = path.read_text()
    assert 'private value' not in persisted and 'work_authorization' not in persisted
    assert json.loads(persisted)['companies']['Acme']['seen_jobs']['a']['alerted']


def test_scanner_recovers_when_intent_save_fails_after_writing(tmp_path, monkeypatch):
    import json
    from cryptography.fernet import Fernet
    from src.screening_gate import ScreeningGate
    from src.screening_providers import Screeners, ScreeningConfig
    from tests.test_screening_providers import Response, jev_payload
    main, path, item, sender, args = setup_run(tmp_path, monkeypatch)
    object.__setattr__(item, 'raw_text', 'Full-time engineer, 0-1 years')
    session = MagicMock()
    session.post.return_value = Response(200, jev_payload())
    gate = ScreeningGate(Screeners(session=session, sleep=lambda _: None),
                         ScreeningConfig(jev_token='test', jev_validated=True, jev_min_confidence=0.5),
                         {}, 'v1', Fernet.generate_key())
    real_save = main.save_state
    failed = [False]
    def save_then_fail_once(state, target):
        if not failed[0] and any(v.get('status') == 'pending' for v in state.get('screening', {}).values()):
            real_save(state, target)
            failed[0] = True
            raise OSError('failed after writing')
        real_save(state, target)
    monkeypatch.setattr(main, 'save_state', save_then_fail_once)
    sender.send_job_alert.return_value = True
    assert main.do_run(args, screening=gate) == 0
    session.post.assert_not_called()
    assert not json.loads(path.read_text()).get('screening')
    assert main.do_run(args, screening=gate) == 0
    assert session.post.call_count == 1
    sender.send_job_alert.assert_called_once()
