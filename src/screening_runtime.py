"""Construct the existing screening gate from explicitly verified settings."""
import hmac
import json
import os

from src.private_files import _token_from_file
from src.screening_gate import POLICY, ScreeningGate, bound_openai_key_tag, reasoning_key_tag
from src.screening_providers import Screeners, ScreeningConfig, _input_ok
from src.turso_migration import _reject_constant, _unique_pairs


def _validated(name):
    return os.getenv(name) == "true" and os.getenv(name + "_POLICY") == POLICY


def _openai_settings():
    return {
        "openai_token": os.getenv("OPENAI_API_KEY") or None,
        "openai_budget_verified": os.getenv("JOBBIE_OPENAI_BUDGET_VERIFIED") == "true",
        "decisions_validated": _validated("JOBBIE_OPENAI_DECISIONS_VALIDATED"),
        "responses_validated": _validated("JOBBIE_OPENAI_RESPONSES_VALIDATED"),
        "reasoning_validated": _validated("JOBBIE_OPENAI_REASONING_VALIDATED"),
        "reasoning_credential_version": os.getenv("JOBBIE_OPENAI_REASONING_CREDENTIAL_VERSION") or None,
    }


def configure_resume_reasoning(screener, state, persist):
    """Authorize the existing bound reasoning credential and durably share Responses cooldowns."""
    config = ScreeningConfig(**_openai_settings())
    if not config.openai_budget_verified:
        raise ValueError("OpenAI tailoring requires verified spending controls.")
    if not config.reasoning_validated:
        raise ValueError("OpenAI tailoring requires the validated GPT-6.2 Sol configuration.")
    limits = state.get("screening_provider_limits", {})
    if not isinstance(limits, dict):
        raise ValueError("OpenAI tailoring cooldown state is invalid.")
    if not configure_bound_responses(screener, config, state, persist):
        raise ValueError("Tailoring requires an existing verified, bound OpenAI credential.")
    return config


def configure_bound_responses(screener, config, state, persist):
    """Reuse the verified credential and existing Responses cooldown ledger."""
    from cryptography.fernet import Fernet

    if not config.openai_budget_verified:
        return False
    key = os.getenv("JOBBIE_SCREENING_CACHE_KEY", "")
    try:
        bound_tag = bound_openai_key_tag(Fernet(key), state, config.reasoning_credential_version)
    except (ValueError, TypeError):
        bound_tag = None
    current_tag = reasoning_key_tag(key, config.openai_token)
    if not bound_tag or not current_tag or not hmac.compare_digest(bound_tag, current_tag):
        return False

    limits = state.get("screening_provider_limits", {})
    if not isinstance(limits, dict):
        return False
    updated_limits = limits.copy()

    def persist_limits():
        if updated_limits != limits:
            state["screening_provider_limits"] = updated_limits
            persist()

    screener.configure_limits(
        {"screening_provider_limits": updated_limits}, persist_limits,
        openai_guard=lambda token: "allowed" if token == config.openai_token else "blocked",
    )
    return True


def configured_screening():
    """Build a gate without contacting a provider; fail closed if unconfigured.

    Validation flags are operator attestations, not evidence of model quality.
    Other providers still require their independently verified spending controls.
    """
    jev = os.getenv("JEV_API_KEY") or None
    jev_validated = _validated("JOBBIE_JEV_VALIDATED")
    confidence_raw = os.getenv("JOBBIE_JEV_MIN_CONFIDENCE")
    confidence = float(confidence_raw) if confidence_raw else None
    if jev and jev_validated and confidence is None:
        raise ValueError("Jev confidence calibration missing")
    config = ScreeningConfig(jev_token=jev, jev_validated=jev_validated, jev_min_confidence=confidence,
                             **_openai_settings())
    if not ((jev and jev_validated) or (config.openai_token and config.openai_budget_verified
                                       and (config.decisions_validated or config.responses_validated))):
        raise ValueError("no verified screening provider")
    path = os.getenv('JOBBIE_SCREENING_PROFILE_FILE', '')
    profile_json = os.getenv('JOBBIE_SCREENING_PROFILE_JSON', '')
    version = os.getenv('JOBBIE_SCREENING_PROFILE_VERSION', '')
    key = os.getenv('JOBBIE_SCREENING_CACHE_KEY', '')
    if bool(path) == bool(profile_json) or not version or not key:
        raise ValueError('private screening configuration missing')
    raw = _token_from_file(path) if path else profile_json
    if len(raw.encode('utf-8')) > 16384:
        raise ValueError('screening profile too large')
    profile = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    if not profile or not _input_ok({'title': 'validation', 'description': 'validation'}, profile):
        raise ValueError('invalid screening profile')
    return ScreeningGate(Screeners(), config, profile, version, key)
