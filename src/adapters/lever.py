"""Public Lever boards, with snapshot evidence from a single full listing."""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterator
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from src.adapters.base import BaseAdapter
from src.adapters.public_board import (MAX_DESCRIPTION_CHARS, MAX_JOBS, description, public_https_url,
                                       read_public_json, text, unique_parts)
from src.filtering import make_job_id
from src.models import Job

logger = logging.getLogger(__name__)
_PAGE_SIZE = 100
_MAX_PAGES = 100
_HOSTS = frozenset({'jobs.lever.co', 'jobs.eu.lever.co'})


class LeverAdapter(BaseAdapter):
    source_platform = 'lever'
    # Offset pagination has no documented snapshot guarantee. A successful
    # fetch is useful discovery, but cannot alone establish prior absence.
    complete_scan_evidence = False

    def fetch(self) -> Iterator[Job]:
        self.complete_scan_evidence = False
        self.fetch_errors.clear()
        slug = self.config['slug']
        if not isinstance(slug, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', slug):
            raise ValueError('invalid Lever board identifier')
        url = f'https://api.lever.co/v0/postings/{slug}'
        offset = 0
        seen: set[str] = set()
        detected_at = datetime.now(timezone.utc)

        if (self.config.get('board_url') == f'https://jobs.lever.co/{slug}' and
                public_https_url(self.config.get('employer_careers_url'))):
            # The public listing API returns published jobs without skip/limit.
            # One verified board response can establish absence across scans.
            postings = read_public_json(self.http, url, {'mode': 'json'}, expected_type=list)
            if len(postings) > MAX_JOBS:
                self.record_fetch_error('LEVER_BOARD_LIMIT')
                return
            yield from self._collect_postings(postings, seen, slug, detected_at)
            self.complete_scan_evidence = not self.fetch_errors
            return

        for _ in range(_MAX_PAGES):
            try:
                response = self.http.get(url, params={'mode': 'json', 'limit': _PAGE_SIZE, 'skip': offset})
                postings = response.json()
            except (requests.RequestException, ValueError) as exc:
                logger.error('LeverAdapter [%s] request failed (%s)', slug, type(exc).__name__)
                raise
            if not isinstance(postings, list) or len(postings) > _PAGE_SIZE:
                self.record_fetch_error('INVALID_LEVER_PAGE')
                return
            if not postings:
                return

            before = len(seen)
            yield from self._collect_postings(postings, seen, slug, detected_at)
            if len(seen) == before:
                # A repeated page is not the end of a trustworthy scan.
                return
            offset += len(postings)
            self.http.polite_delay(1.0, 1.5)
        self.record_fetch_error('LEVER_PAGE_LIMIT')

    def _collect_postings(self, postings: list, seen: set[str], slug: str, detected_at: datetime) -> Iterator[Job]:
        for posting in postings:
            try:
                if not isinstance(posting, dict):
                    raise ValueError('invalid posting')
                identity, title = posting.get('id'), posting.get('text')
                if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identity):
                    raise ValueError('invalid posting identity')
                if not isinstance(title, str) or not title.strip():
                    raise ValueError('invalid posting title')
                hosted = public_https_url(posting.get('hostedUrl'), _HOSTS)
                parts = urlsplit(hosted).path.strip('/').split('/') if hosted else []
                if len(parts) != 2 or parts[0].casefold() != slug.casefold() or parts[1] != identity:
                    raise ValueError('invalid hosted posting URL')
                if identity in seen:
                    self.record_fetch_error('DUPLICATE_LEVER_POSTING')
                    continue
                seen.add(identity)
                yield self._parse(posting, detected_at)
            except Exception as exc:  # noqa: BLE001
                self.record_fetch_error('INVALID_LEVER_POSTING')
                logger.warning('LeverAdapter [%s] skipped invalid posting (%s)', slug, type(exc).__name__)

    def _parse(self, posting: dict, detected_at: datetime) -> Job:
        categories = posting.get('categories') or {}
        if not isinstance(categories, dict):
            raise ValueError('invalid categories')
        official_id = posting['id']
        title = posting['text']
        locations = categories.get('allLocations')
        location = unique_parts([text(categories.get('location'))] +
                                [text(v) for v in locations if isinstance(v, str)]
                                if isinstance(locations, list) else [text(categories.get('location'))])
        department = text(categories.get('department')) or None
        team = text(categories.get('team')) or None
        url = posting['hostedUrl']

        # Lever's creation timestamp is retained, but is not treated as an
        # employer publication instant without a verified source contract.
        created_ms = posting.get('createdAt')
        posted_at = None
        if isinstance(created_ms, (int, float)) and not isinstance(created_ms, bool) and math.isfinite(created_ms):
            try:
                posted_at = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                pass

        plain = posting.get('descriptionPlain')
        body, complete = description(plain if isinstance(plain, str) and plain else posting.get('description'),
                                     is_html=not (isinstance(plain, str) and bool(plain)))
        sections = [body]
        extra_lists = posting.get('lists')
        if not isinstance(extra_lists, list):
            complete = False
            extra_lists = []
        for section in extra_lists:
            if not isinstance(section, dict) or not isinstance(section.get('content'), str):
                complete = False
                continue
            content, valid = description(section['content'], is_html=True)
            complete = complete and valid
            sections.extend([text(section.get('text')), content])
        additional = posting.get('additionalPlain')
        if not isinstance(additional, str):
            additional, _ = description(posting.get('additional'), is_html=True)
        sections.append(additional)
        full_description = '\n'.join(part for part in sections if part)
        if len(full_description) > MAX_DESCRIPTION_CHARS:
            complete = False
            full_description = full_description[:MAX_DESCRIPTION_CHARS]
        raw_text = '\n'.join(part for part in [title, location, department, team, full_description] if part).lower()
        job_id = make_job_id(company=self.company, source_platform=self.source_platform,
                             title=title, location=location, official_id=official_id)
        return Job(id=job_id, company=self.company, title=title, location=location,
                   department=department, category=team, url=url,
                   source_platform=self.source_platform, posted_at=posted_at,
                   detected_at=detected_at, raw_text=raw_text, role_type='unknown',
                   priority='normal', matched_keywords=(), posted_at_kind='unknown',
                   source_board=self.config['slug'], source_job_id=official_id,
                   description_complete=complete)
