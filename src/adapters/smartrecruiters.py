# src/adapters/smartrecruiters.py
from __future__ import annotations

import logging
import re
from dataclasses import replace
from collections.abc import Iterator
from datetime import date, datetime, timezone

import requests

from src.adapters.base import BaseAdapter
from src.filtering import make_job_id
from src.models import Job
from src.adapters.public_board import MAX_DESCRIPTION_CHARS, description, timestamp
from src.database_state import StateOutcomeUnknown

logger = logging.getLogger(__name__)

_LIMIT = 100


def _build_location(loc: dict) -> str:
    """Combine city, region, country — skip None/empty parts."""
    parts = [loc.get("city"), loc.get("region"), loc.get("country")]
    return ", ".join(p for p in parts if p)


class SmartRecruitersAdapter(BaseAdapter):
    source_platform = "smartrecruiters"
    # Multi-page offset scans cannot establish a consistent snapshot.
    complete_scan_evidence = False

    def enrich_for_screening(self, job: Job) -> Job | None:
        """Read the official detail only for a fresh, undelivered candidate."""
        slug, identity = self.config.get('slug'), job.source_job_id
        if (not isinstance(slug, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', slug)
                or not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identity)):
            return None
        try:
            body = self.http.get(f'https://api.smartrecruiters.com/v1/companies/{slug}/postings/{identity}').json()
            if not isinstance(body, dict) or body.get('id') != identity or body.get('active') is not True:
                return None
            company = body.get('company')
            if company is not None and (not isinstance(company, dict)
                    or not isinstance(company.get('identifier'), str)
                    or company['identifier'].casefold() != slug.casefold()):
                return None
            sections = body['jobAd']['sections']
            if not isinstance(sections, dict):
                return None
            parts = []
            qualifications_complete = False
            for name in ('companyDescription', 'jobDescription', 'qualifications', 'additionalInformation'):
                section = sections.get(name)
                if section is None:
                    continue
                if not isinstance(section, dict):
                    return None
                if name != 'jobDescription' and section.get('text') in (None, ''):
                    continue
                value, complete = description(section.get('text'), is_html=True)
                if not complete:
                    return None
                parts.append(value)
                if name == 'qualifications':
                    qualifications_complete = True
            if not parts or not isinstance(sections.get('jobDescription'), dict):
                return None
            raw = '\n'.join([job.raw_text, *parts]).lower()
            if len(raw) > MAX_DESCRIPTION_CHARS:
                return None
            return replace(job, raw_text=raw, description_complete=qualifications_complete)
        except StateOutcomeUnknown:
            raise
        except (requests.RequestException, ValueError, TypeError, KeyError):
            return None

    def fetch(self) -> Iterator[Job]:
        self.complete_scan_evidence = False
        slug = self.config["slug"]
        base_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
        detected_at = datetime.now(tz=timezone.utc)

        offset = 0
        total_found: int | None = None
        seen: set[str] = set()

        while True:
            try:
                resp = self.http.get(base_url, params={"limit": _LIMIT, "offset": offset})
                data = resp.json()
            except (requests.RequestException, ValueError) as exc:
                logger.error(
                    "SmartRecruitersAdapter [%s] fetch failed at offset %d: %s",
                    slug,
                    offset,
                    exc,
                )
                self.record_fetch_error(exc)
                return

            if not isinstance(data, dict):
                self.record_fetch_error("INVALID_RESPONSE")
                return
            page_total, content = data.get("totalFound"), data.get("content")
            if type(page_total) is not int or page_total < 0 or not isinstance(content, list):
                self.record_fetch_error("INVALID_PAGINATION")
                return
            if total_found is None:
                total_found = page_total
            elif total_found != page_total:
                self.record_fetch_error("TOTAL_CHANGED")
            if (len(content) > _LIMIT or offset + len(content) > page_total or
                    ("offset" in data and data["offset"] != offset)):
                self.record_fetch_error("INCONSISTENT_PAGE")
            if not content and offset < page_total:
                self.record_fetch_error("INCOMPLETE_PAGE")
                return
            for item in content:
                try:
                    if not isinstance(item, dict):
                        raise ValueError("invalid posting")
                    identity = item.get("id")
                    title = item.get("name")
                    if (not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identity)
                            or not isinstance(title, str) or not title.strip()):
                        raise ValueError("posting missing identity or title")
                    if identity in seen:
                        self.record_fetch_error("DUPLICATE_POSTING")
                        continue
                    seen.add(identity)
                    yield self._parse(item, detected_at)
                except Exception as exc:  # noqa: BLE001
                    self.record_fetch_error("INVALID_POSTING")
                    logger.warning(
                        "SmartRecruitersAdapter [%s] skipped invalid posting (%s)", slug, type(exc).__name__,
                    )

            single_response = (
                offset == 0 and type(data.get('offset')) is int and data['offset'] == 0
                and type(data.get('limit')) is int and 0 < data['limit'] <= _LIMIT
                and len(content) <= data['limit'] and len(content) == total_found
            )
            offset += len(content)
            if offset >= total_found or not content:
                # Only a fully parsed single response can prove absence.
                # Counts across offset pages do not prove a stable snapshot.
                self.complete_scan_evidence = single_response and not self.fetch_errors
                break

    def _parse(self, item: dict, detected_at: datetime) -> Job:
        official_id = item.get("id", "")
        title = item.get("name", "")

        loc_dict = item.get("location") or {}
        location = _build_location(loc_dict)

        dept_dict = item.get("department") or {}
        department = dept_dict.get("label") or None

        emp_dict = item.get("typeOfEmployment") or {}
        category = emp_dict.get("label") or None

        slug = self.config["slug"]
        url = (
            f"https://jobs.smartrecruiters.com/{slug}/{official_id}"
            if official_id
            else item.get("ref", "")
        )

        released = item.get("releasedDate")
        posted_at = timestamp(released)
        posted_date = None
        if isinstance(released, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", released):
            try:
                posted_date = date.fromisoformat(released).isoformat()
            except ValueError:
                pass

        raw_text = " ".join(
            filter(None, [title, location, department, category])
        ).lower()

        job_id = make_job_id(
            company=self.company,
            source_platform=self.source_platform,
            title=title,
            location=location,
            official_id=official_id,
        )

        return Job(
            id=job_id,
            company=self.company,
            title=title,
            location=location,
            department=department,
            category=category,
            url=url,
            source_platform=self.source_platform,
            posted_at=posted_at,
            detected_at=detected_at,
            raw_text=raw_text,
            role_type="unknown",
            priority="normal",
            matched_keywords=(),
            posted_at_kind="last_published" if posted_at else "unknown",
            source_posted_date=posted_date,
            source_posted_text=released if isinstance(released, str) and not posted_at else None,
            source_job_id=official_id,
            description_complete=False,
        )
