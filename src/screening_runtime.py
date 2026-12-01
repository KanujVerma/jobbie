"""Construct the existing screening gate from explicitly verified settings."""
import json
import os

from src.private_files import _token_from_file
from src.screening_gate import POLICY, ScreeningGate
from src.screening_providers import Screeners, ScreeningConfig, _input_ok
from src.turso_migration import _reject_constant, _unique_pairs


def configured_screening():
    """Build a gate without contacting a provider; fail closed if unconfigured.

    Verification flags are operator attestations, not enforcement of spending
    limits or evidence of model quality. Verify both independently before use.
    """
    jev = os.getenv('JEV_API_KEY', '')
    jev_budget = os.getenv('JOBBIE_JEV_BUDGET_VERIFIED') == 'true'
    def validated(name):
        return os.getenv(name) == 'true' and os.getenv(name + '_POLICY') == POLICY

    jev_validated = validated('JOBBIE_JEV_VALIDATED')
    confidence_raw = os.getenv('JOBBIE_JEV_MIN_CONFIDENCE', '')
    confidence = float(confidence_raw) if confidence_raw else None
    openai = os.getenv('OPENAI_API_KEY', '')
    openai_budget = os.getenv('JOBBIE_OPENAI_BUDGET_VERIFIED') == 'true'
    decisions = validated('JOBBIE_OPENAI_DECISIONS_VALIDATED')
    responses = validated('JOBBIE_OPENAI_RESPONSES_VALIDATED')
    reasoning = validated('JOBBIE_OPENAI_REASONING_VALIDATED')
    credential_version = os.getenv('JOBBIE_OPENAI_REASONING_CREDENTIAL_VERSION', '') or None
    if jev and jev_budget and jev_validated and confidence is None:
        raise ValueError('Jev confidence calibration missing')
    if not ((jev and jev_budget and jev_validated) or
            (openai and openai_budget and (decisions or responses))):
        raise ValueError('no verified screening provider')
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
    config = ScreeningConfig(jev_token=jev or None, jev_budget_verified=jev_budget,
                             jev_validated=jev_validated, jev_min_confidence=confidence, openai_token=openai or None,
                             openai_budget_verified=openai_budget, decisions_validated=decisions,
                             responses_validated=responses, reasoning_validated=reasoning,
                             reasoning_credential_version=credential_version)
    return ScreeningGate(Screeners(), config, profile, version, key)
