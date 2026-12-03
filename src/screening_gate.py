"""Optional screening gate; no credentials or profile text are persisted here."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from dataclasses import dataclass

from src.screening_providers import (JEV_MODEL, LUNA_MODEL, REASONING_MODEL, QUESTIONS,
                                     ScreeningResult, _RESPONSES_URL, reconcile_reasoning)
from src.job_identity import canonical_job_url

POLICY = 'screening-v4'


@dataclass(frozen=True)
class ScreeningDecision:
    route: str
    role_category: str | None = None
    profile_fit: str | None = None


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def _valid_choices(choices):
    return (isinstance(choices, dict) and set(choices) == {q.name for q in QUESTIONS}
            and all(isinstance(choices[q.name], str) and choices[q.name] in q.options for q in QUESTIONS))


def _validated_provider(provider, requested_model, config):
    if provider == 'typesafe':
        return config.jev_validated is True and requested_model == JEV_MODEL
    if provider == 'openai-decisions':
        return config.decisions_validated is True and requested_model == LUNA_MODEL
    if provider == 'openai-responses':
        return config.responses_validated is True and requested_model == LUNA_MODEL
    if provider == 'openai-reasoning':
        return config.reasoning_validated is True and requested_model == REASONING_MODEL
    return False


def _reasoning_ready(config):
    return bool(config.openai_token and config.openai_budget_verified and config.reasoning_validated
                and config.reasoning_credential_version)


def _decision(choices, network, description_complete=False):
    if any(choices[q.name] == 'incompatible' for q in QUESTIONS[:6]) or choices['role_category'] == 'unrelated':
        return ScreeningDecision('exclude')
    if any(choices[q.name] == 'unknown' for q in QUESTIONS[:6]):
        return ScreeningDecision('defer')
    if description_complete is not True and any(choices[name] == 'not_stated' for name in ('required_experience', 'graduation')):
        return ScreeningDecision('defer')
    if choices['role_category'] == 'unknown' or (not network and choices['profile_fit'] != 'strong'):
        return ScreeningDecision('defer')
    return ScreeningDecision('alert', choices['role_category'], choices['profile_fit'])


class ScreeningGate:
    def __init__(self, screener, config, profile, profile_version, cache_key):
        if not isinstance(profile_version, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', profile_version):
            raise ValueError('A non-sensitive profile version is required')
        from cryptography.fernet import Fernet
        self._cipher = Fernet(cache_key)
        self._cache_key = cache_key.encode('ascii') if isinstance(cache_key, str) else cache_key
        self.screener, self.config, self.profile, self.profile_version = screener, config, profile, profile_version

    def _reasoning_key_tag(self):
        if not self.config.openai_token:
            return None
        try:
            return hmac.new(self._cache_key, b'jobbie-reasoning-key-v1\x00' +
                            self.config.openai_token.encode('utf-8'), hashlib.sha256).hexdigest()
        except (AttributeError, TypeError, UnicodeError):
            return None

    def _bound_openai_key_tag(self, state):
        version = self.config.reasoning_credential_version
        registry = state.get('screening_openai_credentials', {})
        if not version or not isinstance(registry, dict) or version not in registry:
            return None
        try:
            bound = json.loads(self._cipher.decrypt(registry[version].encode('ascii')))
            tag = bound.get('key_tag')
            if bound.get('version') == version and isinstance(tag, str) and re.fullmatch(r'[0-9a-f]{64}', tag):
                return tag
        except Exception:
            pass
        return None

    def configure_bound_reasoning(self, state):
        """Use an existing approved binding and honor limits without writing screening state."""
        if not _reasoning_ready(self.config):
            return False
        tag = self._bound_openai_key_tag(state)
        current_tag = self._reasoning_key_tag()
        limits = state.get("screening_provider_limits", {})
        if not tag or not current_tag or not hmac.compare_digest(tag, current_tag) or not isinstance(limits, dict):
            return False
        self.screener.configure_limits(
            {"screening_provider_limits": limits.copy()}, lambda: None,
            openai_guard=lambda token: "allowed" if token == self.config.openai_token else "blocked",
        )
        return True

    def _authorize_openai(self, state, persist, token, current_identity, prior_record=None):
        version = self.config.reasoning_credential_version
        tag = self._reasoning_key_tag()
        if (not version or not tag or not self.config.openai_budget_verified
                or not isinstance(token, str) or token != self.config.openai_token):
            return 'blocked'
        registry = state.get('screening_openai_credentials', {})
        if not isinstance(registry, dict):
            return 'unresolved'
        if version in registry:
            try:
                bound = json.loads(self._cipher.decrypt(registry[version].encode('ascii')))
                if bound.get('version') != version or not hmac.compare_digest(bound.get('key_tag', ''), tag):
                    return 'blocked'
            except Exception:
                return 'unresolved'
            return 'allowed'
        # Preserve bindings implied by records written before the registry
        # existed. Unbound legacy OpenAI results require reconciliation.
        records = state.get('screening', {})
        if not isinstance(records, dict):
            return 'unresolved'
        candidates = []
        for identity, record in records.items():
            if identity == current_identity:
                continue
            if not isinstance(record, dict) or record.get('status') == 'pending':
                return 'unresolved'
            candidates.append(record)
        if isinstance(prior_record, dict):
            candidates.append(prior_record)
        for record in candidates:
            if not isinstance(record, dict) or record.get('status') not in {'complete', 'deferred'}:
                continue
            try:
                old = json.loads(self._cipher.decrypt(record['ciphertext'].encode('ascii')))
            except Exception:
                return 'unresolved'
            if (old.get('provider') in {'openai-decisions', 'openai-responses', 'openai-reasoning'}
                    and old.get('reasoning_credential_version') is None):
                return 'unresolved'
            if old.get('reasoning_credential_version') == version:
                prior = old.get('reasoning_key_tag')
                if prior is not None and (not isinstance(prior, str) or not hmac.compare_digest(prior, tag)):
                    return 'blocked'
                if prior is None:
                    return 'blocked'
        try:
            encrypted = self._cipher.encrypt(json.dumps({'version': version, 'key_tag': tag}).encode('utf-8')).decode('ascii')
            state['screening_openai_credentials'] = {**registry, version: encrypted}
            persist()
        except Exception:
            return 'uncertain'
        return 'allowed'

    def evaluate(self, job, state, persist):
        url = canonical_job_url(job.url)
        if not url or not isinstance(state, dict):
            return ScreeningDecision('defer')
        identity = _digest(url)
        evidence = {'title': job.title, 'description': job.raw_text,
                    'company': job.company, 'location': job.location}
        try:
            profile_bytes = json.dumps(self.profile, sort_keys=True, ensure_ascii=False,
                                       separators=(',', ':')).encode('utf-8')
            profile_digest = hmac.new(self._cache_key, profile_bytes, hashlib.sha256).hexdigest()
        except (TypeError, ValueError, UnicodeError):
            return ScreeningDecision('defer')
        fingerprint = _digest({'job': evidence, 'profile_version': self.profile_version,
                               'profile_digest': profile_digest, 'policy': POLICY,
                               'description_complete': job.description_complete is True,
                               'jev_min_confidence': self.config.jev_min_confidence,
                               'network_priority': job.network_priority is True})
        records = state.setdefault('screening', {})
        if not isinstance(records, dict):
            return ScreeningDecision('defer')
        record = records.get(identity)
        cached_deferred = None
        if record is not None and not isinstance(record, dict):
            return ScreeningDecision('defer')
        if record and record.get('status') == 'pending':
            return ScreeningDecision('defer')
        if (record and record.get('status') == 'deferred'
                and record.get('fingerprint') == fingerprint
                and _validated_provider(record.get('provider'), record.get('requested_model'), self.config)):
            if not record.get('reasoning_eligible', False):
                return ScreeningDecision('defer')
            ready = _reasoning_ready(self.config)
            until = record.get('reasoning_retry_after')
            retry_due = (ready and isinstance(until, (int, float)) and not isinstance(until, bool)
                         and math.isfinite(until) and time.time() >= until)
            if not ready:
                return ScreeningDecision('defer')
            try:
                payload = json.loads(self._cipher.decrypt(record['ciphertext'].encode('ascii')))
                if (payload.get('identity') != identity or payload.get('fingerprint') != fingerprint
                        or payload.get('provider') != record.get('provider')
                        or payload.get('requested_model') != record.get('requested_model')
                        or not _valid_choices(payload.get('choices'))):
                    return ScreeningDecision('defer')
                key_tag = self._reasoning_key_tag()
                if key_tag is None:
                    return ScreeningDecision('defer')
                if record.get('reason') == 'reasoning_credential_blocked':
                    prior_tag = payload.get('reasoning_key_tag')
                    if (payload.get('reasoning_credential_version') == self.config.reasoning_credential_version
                            and (not isinstance(prior_tag, str) or not hmac.compare_digest(prior_tag, key_tag))):
                        return ScreeningDecision('defer')
                if record.get('reason') == 'reasoning_credential_unresolved':
                    prior_tag = payload.get('reasoning_key_tag')
                    if (payload.get('reasoning_credential_version') == self.config.reasoning_credential_version
                            and (not isinstance(prior_tag, str) or not hmac.compare_digest(prior_tag, key_tag))):
                        return ScreeningDecision('defer')
                    if self._authorize_openai(state, persist, self.config.openai_token, identity, record) != 'allowed':
                        return ScreeningDecision('defer')
                if (record.get('reasoning_ready', False) and
                        payload.get('reasoning_key_tag') != key_tag and
                        payload.get('reasoning_credential_version') == self.config.reasoning_credential_version):
                    return ScreeningDecision('defer')
                if (record.get('reasoning_ready', False) == ready and not retry_due
                        and payload.get('reasoning_key_tag') == key_tag
                        and payload.get('reasoning_credential_version') == self.config.reasoning_credential_version):
                    return ScreeningDecision('defer')
                cached_deferred = payload
            except Exception:
                return ScreeningDecision('defer')
        if record and record.get('status') == 'complete' and record.get('fingerprint') == fingerprint:
            try:
                payload = json.loads(self._cipher.decrypt(record['ciphertext'].encode('ascii')))
                if payload.get('identity') != identity or payload.get('fingerprint') != fingerprint:
                    return ScreeningDecision('defer')
                choices = payload.get('choices')
            except Exception:
                return ScreeningDecision('defer')
            if not _valid_choices(choices):
                return ScreeningDecision('defer')
            if _validated_provider(payload.get('provider'), payload.get('requested_model'), self.config):
                return _decision(choices, job.network_priority, job.description_complete)
        if record and record.get('status') not in {'complete', 'deferred'}:
            return ScreeningDecision('defer')
        records[identity] = {'status': 'pending', 'fingerprint': fingerprint}
        try:
            persist()
        except Exception:
            # No provider call has occurred. A later scanner save must not
            # publish an unexecuted pending intent from memory.
            if record is None:
                records.pop(identity, None)
            else:
                records[identity] = record
            return ScreeningDecision('defer')
        try:
            self.screener.configure_limits(state, persist,
                openai_guard=lambda token: self._authorize_openai(state, persist, token, identity, record))
            if cached_deferred is None:
                result = self.screener.screen(evidence, self.profile, self.config, job.network_priority)
            else:
                result = reconcile_reasoning(cached_deferred['choices'],
                                             self.screener.reason(evidence, self.profile, self.config))
                if result.status == 'deferred' and result.reason in {'reasoning_unavailable', 'reasoning_rate_limited',
                        'reasoning_credential_blocked', 'reasoning_credential_unresolved'}:
                    result = ScreeningResult('deferred', cached_deferred['provider'],
                                             cached_deferred['requested_model'], cached_deferred['reported_model'],
                                             cached_deferred['choices'], reason=result.reason)
        except Exception:
            return ScreeningDecision('defer')
        if (result.status != 'screened' or not _valid_choices(result.choices)
                or not _validated_provider(result.provider, result.requested_model, self.config)):
            if (result.status == 'deferred' and result.reason in {'reasoning_unavailable', 'reasoning_rate_limited',
                    'reasoning_credential_blocked', 'reasoning_credential_unresolved', 'not_promising', 'provider_conflict'}
                    and _valid_choices(result.choices)
                    and _validated_provider(result.provider, result.requested_model, self.config)):
                payload = {'identity': identity, 'fingerprint': fingerprint, 'choices': dict(result.choices),
                           'provider': result.provider, 'requested_model': result.requested_model,
                           'reported_model': result.reported_model,
                           'reasoning_key_tag': self._reasoning_key_tag(),
                           'reasoning_credential_version': self.config.reasoning_credential_version}
                if result.reason == 'reasoning_credential_blocked':
                    payload['reasoning_key_tag'] = self._bound_openai_key_tag(state)
                    if (payload['reasoning_key_tag'] is None and cached_deferred is not None and
                            cached_deferred.get('reasoning_credential_version') == self.config.reasoning_credential_version):
                        payload['reasoning_key_tag'] = cached_deferred.get('reasoning_key_tag')
                if (_reasoning_ready(self.config) and payload['reasoning_key_tag'] is None
                        and result.reason != 'reasoning_credential_blocked'):
                    return ScreeningDecision('defer')
                try:
                    ciphertext = self._cipher.encrypt(json.dumps(payload).encode('utf-8')).decode('ascii')
                except Exception:
                    return ScreeningDecision('defer')
                records[identity] = {'status': 'deferred', 'fingerprint': fingerprint,
                                     'provider': result.provider, 'requested_model': result.requested_model,
                                     'reported_model': result.reported_model,
                                     'ciphertext': ciphertext,
                                     'reason': result.reason,
                                     'reasoning_eligible': result.reason in {'reasoning_unavailable', 'reasoning_rate_limited',
                                         'reasoning_credential_blocked', 'reasoning_credential_unresolved'},
                                     'reasoning_ready': (_reasoning_ready(self.config) and
                                         result.reason not in {'reasoning_credential_blocked', 'reasoning_credential_unresolved'})}
                limits = state.get('screening_provider_limits', {})
                until = limits.get(_RESPONSES_URL) if isinstance(limits, dict) else None
                if (result.reason == 'reasoning_rate_limited' and records[identity]['reasoning_ready']
                        and isinstance(until, (int, float)) and not isinstance(until, bool) and math.isfinite(until)):
                    records[identity]['reasoning_retry_after'] = until
                try:
                    persist()
                except Exception:
                    records[identity] = {'status': 'pending', 'fingerprint': fingerprint}
                return ScreeningDecision('defer')
            # Input validation happens before any provider call. Both it and
            # known provider unavailability are safe to reconsider later.
            # Ambiguous or invalid provider outcomes retain the durable intent.
            if result.status == 'deferred' and result.reason in {
                'no_validated_provider_result', 'invalid_or_unapproved_input'
            }:
                if record is None:
                    records.pop(identity, None)
                else:
                    records[identity] = record
                try:
                    persist()
                except Exception:
                    pass
            return ScreeningDecision('defer')
        payload = {'identity': identity, 'fingerprint': fingerprint, 'choices': dict(result.choices),
                   'provider': result.provider, 'requested_model': result.requested_model,
                   'reported_model': result.reported_model}
        if result.provider in {'openai-decisions', 'openai-responses', 'openai-reasoning'}:
            tag = self._reasoning_key_tag()
            bound = self._bound_openai_key_tag(state)
            if tag is None or bound is None or not hmac.compare_digest(tag, bound):
                return ScreeningDecision('defer')
            payload['reasoning_key_tag'] = tag
            payload['reasoning_credential_version'] = self.config.reasoning_credential_version
        try:
            ciphertext = self._cipher.encrypt(json.dumps(payload).encode('utf-8')).decode('ascii')
        except Exception:
            return ScreeningDecision('defer')
        records[identity] = {'status': 'complete', 'fingerprint': fingerprint, 'ciphertext': ciphertext}
        try:
            persist()
        except Exception:
            records[identity] = {'status': 'pending', 'fingerprint': fingerprint}
            return ScreeningDecision('defer')
        return _decision(result.choices, job.network_priority, job.description_complete)
