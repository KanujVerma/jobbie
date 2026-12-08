"""Conservative freshness evidence for employer listings.

A source's complete scan is a baseline, not proof of when any listing was
published. Each later appearance may use the preceding complete scan's start
as a conservative absence bound. Partial scans never advance that bound.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from src.job_identity import canonical_job_url

WINDOW = timedelta(hours=24)
# Existing records may derive from unstable offset scans; retain them, but do
# not reuse their unversioned absence claims for new deliveries.
EVIDENCE_POLICY = 'snapshot-absence-v2'


@dataclass(frozen=True)
class Freshness:
    fresh: bool
    basis: str | None = None
    expires_at: datetime | None = None
    observed_at: datetime | None = None
    basis_at: datetime | None = None


def source_key(config: dict) -> str:
    """A material adapter configuration change starts a new silent baseline."""
    value = {k: config.get(k) for k in ('name', 'adapter', 'source_revision', 'config')}
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(data.encode()).hexdigest()


def _aware(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _parse(value):
    try:
        return _aware(datetime.fromisoformat(value))
    except (ValueError, TypeError):
        return None


def _publication(job):
    # This adapter's first_published value comes from an aware ISO timestamp.
    # Other adapters may contain last-updated or approximate calendar dates.
    if (job.source_platform == 'greenhouse' and job.posted_at_kind == 'first_published'
            and not job.source_posted_date):
        return _aware(job.posted_at)
    return None


def _date_expiry(value):
    """Latest possible expiry for a calendar date with unknown timezone."""
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return None
    try:
        day = date.fromisoformat(value)
        # The latest possible end of a civil day is midnight at UTC-12.
        # This is a conservative bound, never an invented publication time.
        return datetime.combine(day + timedelta(days=1), time.min, timezone.utc) + timedelta(hours=36)
    except (ValueError, OverflowError):
        return None


def observe_scan(state: dict, source: str, jobs: list, scan_started: datetime,
                 observed_at: datetime, *, complete: bool, observation_times: dict | None = None,
                 successful: bool | None = None) -> None:
    start, observed = _aware(scan_started), _aware(observed_at)
    if start is None or observed is None or start > observed:
        raise ValueError('scan timestamps must be aware and ordered')
    root = state.setdefault('freshness_evidence', {'sources': {}, 'jobs': {}})
    sources, records = root['sources'], root['jobs']
    initializations = root.setdefault('publication_sources', {})
    prior_success = _parse(initializations.get(source))
    publication_ready = prior_success is not None and prior_success <= start
    if successful is None:
        successful = complete
    previous = sources.get(source)
    prior_at = _parse(previous.get('started_at')) if isinstance(previous, dict) else None
    prior_completed = _parse(previous.get('completed_at')) if isinstance(previous, dict) else None
    prior_urls = previous.get('urls') if isinstance(previous, dict) else None
    if (not isinstance(previous, dict) or previous.get('evidence_policy') != EVIDENCE_POLICY
            or not isinstance(prior_urls, list) or prior_at is None or prior_completed is None
            or prior_at > prior_completed or prior_completed > start):
        prior_at, prior_urls = None, []
    previous_urls = set(prior_urls)
    current_urls = set()
    for job in jobs:
        url = canonical_job_url(job.url)
        if not url:
            continue
        current_urls.add(url)
        first_observed = _aware((observation_times or {}).get(url)) or observed
        if not start <= first_observed <= observed:
            raise ValueError('row observation must fall within the scan')
        entry = records.get(url)
        previously_observed_offer = False
        if job.source_platform == 'recruitee':
            offer_ids = root.setdefault('recruitee_offer_ids', {})
            previously_observed_offer = job.id in offer_ids
            offer_ids[job.id] = True
            if entry is not None and entry.get('recruitee_offer_id') != job.id:
                entry['identity_conflict'] = True
                continue
        published = _publication(job)
        last_published = (_aware(job.posted_at) if job.source_platform in {'ashby', 'recruitee', 'smartrecruiters'}
                          and job.posted_at_kind == 'last_published' else None)
        date_expiry = _date_expiry(job.source_posted_date)
        relative = (re.fullmatch(r'Posted\s+(\d+)\+?\s+Days?\s+Ago',
                                 job.source_posted_text or '', re.IGNORECASE)
                    if job.source_platform == 'workday' else None)
        known_stale = bool(relative and int(relative.group(1)) >= 2)
        if entry is None:
            # A source's first observation is always silent. An incomplete
            # initial scan also cannot later be reinterpreted as a new posting.
            absent = prior_at if successful and prior_at and url not in previous_urls else None
            legacy = state.get('companies', {}).get(job.company, {}).get('seen_jobs', {}).get(job.id)
            if legacy is not None or previously_observed_offer:
                absent = None
            entry = records[url] = {
                'first_observed_at': first_observed.isoformat(),
                'absence_at': absent.isoformat() if absent else None,
                'absence_policy': EVIDENCE_POLICY if absent else None,
                'publication_policy': EVIDENCE_POLICY if successful and publication_ready and legacy is None and published else None,
                'published_at': published.isoformat() if published else None,
                'last_published_at': last_published.isoformat() if last_published else None,
                'date_expiry': date_expiry.isoformat() if date_expiry else None,
                'known_stale': known_stale,
                'invalid_publication': bool((published and published > first_observed) or
                                            (last_published and last_published > first_observed)),
            }
            if job.source_platform == 'recruitee':
                entry['recruitee_offer_id'] = job.id
        else:
            entry['known_stale'] = entry.get('known_stale', False) or known_stale
            # Failed scans may add conservative stale vetoes, but may not add
            # publication evidence capable of extending a delivery window.
            for name, candidate in (('published_at', published if successful else None),
                                    ('last_published_at', last_published), ('date_expiry', date_expiry)):
                old = _parse(entry.get(name))
                if candidate and (old is None or candidate < old):
                    entry[name] = candidate.isoformat()
            if (published and published > first_observed) or (last_published and last_published > first_observed):
                entry['invalid_publication'] = True
    if complete:
        sources[source] = {'started_at': start.isoformat(), 'completed_at': observed.isoformat(),
                           'urls': sorted(current_urls), 'evidence_policy': EVIDENCE_POLICY}
    if successful and not publication_ready:
        initializations[source] = observed.isoformat()


def assess_freshness(state: dict, job, now: datetime) -> Freshness:
    now = _aware(now)
    url = canonical_job_url(job.url)
    if now is None or url is None:
        return Freshness(False)
    root = state.get('freshness_evidence', {})
    entry = root.get('jobs', {}).get(url, {}) if isinstance(root, dict) else {}
    if (not isinstance(entry, dict) or entry.get('identity_conflict')
            or entry.get('invalid_publication') or entry.get('known_stale')):
        return Freshness(False)
    first, absent, published = (_parse(entry.get(k)) for k in
                                ('first_observed_at', 'absence_at', 'published_at'))
    if first is None or first > now:
        return Freshness(False)
    trusted_absence = (absent is not None and absent <= first and
                       entry.get('absence_policy') == EVIDENCE_POLICY)
    trusted_publication = (published is not None and published <= first and published <= now and
                           entry.get('publication_policy') == EVIDENCE_POLICY)
    if published is not None and (published > first or published > now):
        return Freshness(False)
    if trusted_absence and (published is None or absent <= published):
        basis, bound = 'observed', absent
    elif trusted_publication or (trusted_absence and published is not None):
        basis, bound = 'publication', published
    else:
        return Freshness(False)
    expires = bound + WINDOW
    last_published = _parse(entry.get('last_published_at'))
    if last_published is not None:
        # Last publication cannot prove a listing is new, but an old one
        # proves it cannot be younger than the elapsed time since that date.
        expires = min(expires, last_published + WINDOW)
    date_expiry = _parse(entry.get('date_expiry'))
    if date_expiry is not None:
        expires = min(expires, date_expiry)
    return Freshness(bound <= now < expires, basis, expires, first, bound)
