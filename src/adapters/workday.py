"""Workday CXS adapter.

Supports any company hosted on Workday by configuring:
  base_url, tenant, site

Known companies:
  Micron, Salesforce, CrowdStrike, Intel, Applied Materials
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlsplit

import requests

from src.adapters.base import BaseAdapter
from src.database_state import StateOutcomeUnknown
from src.eligibility import _check_tech_role, _SENIOR_TITLE_PATTERN, _INTERN_TITLE_PATTERN
from src.filtering import make_job_id, _check_single_location
from src.models import Job
from src.adapters.public_board import MAX_DESCRIPTION_CHARS, description

logger = logging.getLogger(__name__)

# Matches "Posting Date 01/06/2025"
_POSTING_DATE_RE = re.compile(r"Posting Date\s+(\d{2}/\d{2}/\d{4})")
# Matches "Posted Today"
_POSTED_TODAY_RE = re.compile(r"Posted\s+Today", re.IGNORECASE)
# Matches "Posted 3 Days Ago" or "Posted 30+ Days Ago"
_POSTED_DAYS_AGO_RE = re.compile(r"Posted\s+(\d+)\+?\s+Days?\s+Ago", re.IGNORECASE)
# Matches bullet field that looks like a req ID: starts with letters then digits
_REQ_ID_RE = re.compile(r"^[A-Z]{1,4}\d{4,}$")

_LIMIT = 20


def _parse_posted_on(raw: str, reference_dt: datetime | None = None) -> datetime | None:
    """Parse postedOn field to UTC datetime if possible.

    Handles absolute "Posting Date MM/DD/YYYY" and relative "Posted X Days Ago" / "Posted Today".
    For relative strings, reference_dt anchors the calculation (typically the fetch start time).
    """
    if not raw:
        return None

    # Absolute: "Posting Date 01/06/2025"
    m = _POSTING_DATE_RE.search(raw)
    if m:
        try:
            return datetime.strptime(m.group(1), "%m/%d/%Y").replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    if reference_dt is not None:
        ref = reference_dt.replace(hour=0, minute=0, second=0, microsecond=0)

        # "Posted Today"
        if _POSTED_TODAY_RE.search(raw):
            return ref

        # "Posted X Days Ago" or "Posted 30+ Days Ago"
        m = _POSTED_DAYS_AGO_RE.search(raw)
        if m:
            return ref - timedelta(days=int(m.group(1)))

    return None


def _extract_official_id(bullet_fields: list) -> str | None:
    """Return first bullet field that looks like a requisition ID."""
    for field in bullet_fields or []:
        if isinstance(field, str) and _REQ_ID_RE.match(field):
            return field
    return None


def _parse_workday_location(locations_text: str, external_path: str) -> str:
    """Normalize location string from locationsText and externalPath."""
    loc = locations_text.strip() if locations_text else ""
    if not loc:
        m = re.match(r"^/job/([^/]+)/", external_path or "")
        if m:
            slug = m.group(1)
            return slug.replace("---", ", ").replace("--", ", ").replace("-", " ")
    return loc


def _clean_workday_description(html_text: str) -> str:
    """Unescape HTML entities and strip markup into clean text."""
    if not html_text:
        return ""
    text = html.unescape(html_text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _fetch_workday_detail(
    http: Any,
    base_url: str,
    tenant: str,
    site: str,
    external_path: str,
) -> dict | None:
    """Retrieve full job detail from Workday CXS detail endpoint."""
    if not external_path:
        return None
    endpoint = f"{base_url}/wday/cxs/{tenant}/{site}{external_path}"
    try:
        resp = http.get(endpoint)
        if resp.status_code == 200:
            return resp.json().get("jobPostingInfo", {})
    except StateOutcomeUnknown:
        raise
    except Exception as exc:
        if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 429:
            raise
        logger.debug("Workday CXS detail fetch failed (%s)", type(exc).__name__)
    return None


class WorkdayAdapter(BaseAdapter):
    source_platform = "workday"
    # Only a validated, complete single response can establish prior absence.
    complete_scan_evidence = False
    defer_screening_details = False

    def enrich_for_screening(self, job: Job) -> Job | None:
        """Retrieve detail only after a job has passed freshness and deduplication."""
        if job.description_complete is True:
            return job
        if not self.config.get('fetch_details', True):
            return None
        path = job.source_job_id
        site = self.config['site'].strip('/')
        if not isinstance(path, str):
            return None
        if path.startswith(f'/{site}/job/'):
            path = path[len(site) + 1:]
        try:
            parsed = urlsplit(path)
        except ValueError:
            return None
        decoded = unquote(parsed.path)
        if (parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or not decoded.startswith('/job/')
                or any(part in {'.', '..'} for part in decoded.split('/'))
                or '%' in decoded
                or any(ord(c) < 32 or c == '\\' for c in decoded)):
            return None
        try:
            detail = _fetch_workday_detail(self.http, self.config['base_url'].rstrip('/'),
                                          self.config['tenant'], site, path)
        except requests.HTTPError as exc:
            self.record_fetch_error(exc)
            return None
        if not isinstance(detail, dict):
            return None
        body, complete = description(detail.get('jobDescription'), is_html=True)
        if not complete:
            return None
        time_type = detail.get('timeType')
        raw = '\n'.join(part for part in (body, job.raw_text,
                        time_type if isinstance(time_type, str) else '') if part).lower()
        if len(raw) > MAX_DESCRIPTION_CHARS:
            return None
        locations = [detail.get('location')]
        extra = detail.get('additionalLocations')
        if isinstance(extra, list):
            locations.extend(extra)
        location = '; '.join(dict.fromkeys(v.strip() for v in locations if isinstance(v, str) and v.strip()))
        return replace(job, raw_text=raw, location=location or job.location, description_complete=True)

    def fetch(self) -> Iterator[Job]:
        from src.job_identity import canonical_job_url
        self.complete_scan_evidence = False
        base_url = self.config["base_url"].rstrip("/")
        tenant = self.config["tenant"]
        site = self.config["site"]
        endpoint = f"{base_url}/wday/cxs/{tenant}/{site}/jobs"

        offset = 0
        total: int | None = None
        seen_paths: set[str] = set()
        seen_urls: set[str] = set()
        detected_at = datetime.now(timezone.utc)

        while True:
            payload = {
                "appliedFacets": {},
                "limit": _LIMIT,
                "offset": offset,
                "searchText": "",
            }

            try:
                resp = self.http.post(endpoint, json=payload)
            except StateOutcomeUnknown:
                raise
            except Exception as exc:
                logger.error(
                    "WorkdayAdapter[%s]: request failed at offset=%d (%s)",
                    self.company, offset, type(exc).__name__,
                )
                self.record_fetch_error(exc)
                return

            if resp.status_code != 200:
                self.record_fetch_error(f"HTTP {resp.status_code}")
                logger.error(
                    "WorkdayAdapter[%s]: non-200 at offset=%d: %s",
                    self.company, offset, resp.status_code,
                )
                return

            try:
                data = resp.json()
                page_total = data["total"]
                postings = data["jobPostings"]
                if type(page_total) is not int or page_total < 0 or not isinstance(postings, list):
                    raise ValueError("invalid Workday pagination metadata")
                if total is None:
                    total = page_total
            except Exception as exc:
                logger.error(
                    "WorkdayAdapter[%s]: JSON parse error at offset=%d (%s)",
                    self.company, offset, type(exc).__name__,
                )
                self.record_fetch_error(exc)
                return

            # A changing total, short page or overlapping page cannot prove
            # that every listing was observed. Retain usable rows as partial
            # evidence but never use the scan to establish a job's absence.
            invalid_page = page_total != total or len(postings) != min(_LIMIT, max(0, total - offset))
            if invalid_page:
                self.record_fetch_error("Workday incomplete pagination")

            detail_rate_limited = False
            for posting in postings:
                if not isinstance(posting, dict):
                    self.record_fetch_error("Workday invalid posting")
                    continue
                title = posting.get("title") or ""
                external_path = posting.get("externalPath") or ""
                if not isinstance(external_path, str) or not external_path:
                    self.record_fetch_error("Workday posting missing externalPath")
                    continue
                if not isinstance(title, str) or not title.strip():
                    self.record_fetch_error("Workday posting missing title")
                    continue
                if external_path in seen_paths:
                    self.record_fetch_error("Workday duplicate posting")
                    continue
                seen_paths.add(external_path)
                locations_text = posting.get("locationsText") or ""
                posted_on = posting.get("postedOn") or ""
                bullet_fields = posting.get("bulletFields") or []
                job_family_group = posting.get("jobFamilyGroup") or ""
                job_family = posting.get("jobFamily") or ""

                # Workday externalPath may or may not include the site segment.
                # Ensure it's always present: base_url/{site}/job/...
                site_prefix = f"/{site.strip('/')}/"
                if not external_path.startswith(site_prefix):
                    url = f"{base_url.rstrip('/')}/{site.strip('/')}{external_path}"
                else:
                    url = f"{base_url.rstrip('/')}{external_path}"
                canonical = canonical_job_url(url)
                if not canonical or canonical in seen_urls:
                    self.record_fetch_error("Workday invalid or duplicate posting URL")
                    continue
                seen_urls.add(canonical)
                official_id = _extract_official_id(bullet_fields)
                posted_at = _parse_posted_on(posted_on, reference_dt=detected_at)
                department = job_family_group if job_family_group else None
                category = job_family if job_family else None
                location = _parse_workday_location(locations_text, external_path)

                raw_parts = [
                    title.lower(),
                    location.lower(),
                    job_family_group.lower(),
                    job_family.lower(),
                ]
                raw_text = " ".join(part for part in raw_parts if part)

                role_type = "unknown"
                description_complete = False

                # Cheap filter check: only fetch CXS detail for promising candidates
                is_tech, is_nontech, _ = _check_tech_role(title, department, category)
                is_senior = bool(_SENIOR_TITLE_PATTERN.search(title))
                is_intern = bool(_INTERN_TITLE_PATTERN.search(title))
                is_multi_loc = bool(re.search(r"^\d+\s+locations?$", locations_text.strip(), re.IGNORECASE))
                # For multi-location postings, keep location ambiguous until detail is fetched
                is_us = None if is_multi_loc else _check_single_location(location)[0]

                if (
                    not detail_rate_limited
                    and is_tech
                    and not is_nontech
                    and not is_senior
                    and not is_intern
                    and is_us is not False
                    and self.config.get("fetch_details", True)
                    and not self.defer_screening_details
                ):
                    try:
                        detail = _fetch_workday_detail(self.http, base_url, tenant, site, external_path)
                    except requests.HTTPError as exc:
                        self.record_fetch_error(exc)
                        detail_rate_limited = True
                        detail = None
                    if detail:
                        clean_desc = _clean_workday_description(detail.get("jobDescription", ""))
                        time_type = detail.get("timeType")
                        if clean_desc:
                            raw_text = f"{clean_desc} {raw_text}"
                            description_complete = True
                        if time_type:
                            raw_text = f"{raw_text} {str(time_type).lower()}"
                            if "intern" in str(time_type).lower():
                                role_type = "internship"
                        detail_loc = detail.get("location")
                        add_locs = detail.get("additionalLocations") or []
                        loc_parts = []
                        if detail_loc:
                            loc_parts.append(str(detail_loc))
                        for l in add_locs:
                            if l and str(l) not in loc_parts:
                                loc_parts.append(str(l))
                        if loc_parts:
                            location = "; ".join(loc_parts)

                job_id = make_job_id(
                    company=self.company,
                    source_platform=self.source_platform,
                    title=title,
                    location=location,
                    official_id=official_id,
                )

                yield Job(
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
                    role_type=role_type,
                    priority="normal",
                    matched_keywords=(),
                    source_job_id=external_path,
                    description_complete=description_complete,
                    source_posted_date=(posted_at.date().isoformat()
                                        if posted_at and _POSTING_DATE_RE.fullmatch(posted_on.strip())
                                        else None),
                    source_posted_text=posted_on or None,
                )

            # Keep every usable row in this response, then stop calling the throttled tenant.
            if detail_rate_limited or invalid_page:
                return
            offset += _LIMIT
            if total is not None and offset >= total:
                self.complete_scan_evidence = (
                    total <= _LIMIT and len(seen_urls) == total and not self.fetch_errors
                )
                break
