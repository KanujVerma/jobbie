"""Published vacancies from the public Recruitee offer feed."""
from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime, timezone
from urllib.parse import urlsplit
from xml.etree import ElementTree

from src.adapters.base import BaseAdapter
from src.adapters.public_board import (
    MAX_DESCRIPTION_CHARS, MAX_JOBS, PublicBoardError, description,
    public_https_url, read_public_body, text, timestamp, unique_parts,
)
from src.models import Job

_BOARD_SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_OFFER_SLUG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,199}")
_FULL_TIME = {"fulltime_permanent", "fulltime_fixed_term"}


class RecruiteeAdapter(BaseAdapter):
    source_platform = "recruitee"
    complete_scan_evidence = False

    @staticmethod
    def validate_source_config(config: dict) -> None:
        if (not isinstance(config, dict)
                or set(config) != {"board_slug", "employer_careers_url"}
                or not isinstance(config["board_slug"], str)
                or not _BOARD_SLUG.fullmatch(config["board_slug"])
                or not public_https_url(config["employer_careers_url"])):
            raise ValueError("Recruitee needs its exact board slug and public employer careers URL")

    def fetch(self) -> Iterator[Job]:
        self.complete_scan_evidence = False
        self.validate_source_config(self.config)
        board = self.config["board_slug"]
        host = f"{board}.recruitee.com"
        endpoint = f"https://{host}/api/feeds/offers.xml"
        employer_host = urlsplit(self.config["employer_careers_url"]).hostname
        allowed_hosts = frozenset({host, employer_host})
        body = read_public_body(self.http, endpoint)
        try:
            xml = body.decode("utf-8-sig")
            if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
                raise PublicBoardError("Recruitee offer feed contains a DTD")
            offers = ElementTree.fromstring(xml)
        except (UnicodeError, ElementTree.ParseError):
            raise PublicBoardError("invalid Recruitee offer feed XML") from None
        if (offers.tag != "offers" or offers.attrib or len(offers) > MAX_JOBS
                or (offers.text or "").strip() or any((offer.tail or "").strip() for offer in offers)):
            raise PublicBoardError("unexpected Recruitee offers response")

        now = datetime.now(timezone.utc)
        jobs = []
        ids = set()
        urls = set()
        for offer in offers:
            job = self._job(offer, host, allowed_hosts, board, endpoint, now)
            if job.source_job_id in ids or job.url in urls:
                raise PublicBoardError("duplicate Recruitee offer")
            ids.add(job.source_job_id)
            urls.add(job.url)
            jobs.append(job)
        self.complete_scan_evidence = True
        yield from jobs

    def _job(self, offer, host, allowed_hosts, board, endpoint, now):
        if (offer.tag != "offer" or len({item.tag for item in offer}) != len(offer)
                or offer.findtext("status") not in (None, "published")):
            raise PublicBoardError("unexpected Recruitee listing")
        identity, slug = offer.findtext("id", ""), offer.findtext("slug")
        title = text(offer.findtext("title"))
        url = public_https_url(offer.findtext("careers_url"), allowed_hosts)
        if (not re.fullmatch(r"[1-9][0-9]{0,17}", identity)
                or not isinstance(slug, str) or not _OFFER_SLUG.fullmatch(slug)
                or not 0 < len(title) <= 4096 or not url
                or urlsplit(url).path.rstrip("/") != f"/o/{slug}" or urlsplit(url).query):
            raise PublicBoardError("invalid Recruitee offer identity")
        # Emit one URL per ID even if the provider varies the trailing slash.
        url = f"https://{host}/o/{slug}"

        overview, overview_complete = description(offer.findtext("description"), is_html=True)
        requirements, requirements_complete = description(offer.findtext("requirements"), is_html=True)
        location = unique_parts([
            unique_parts([text(value.findtext(key)) for key in ("city", "state", "country")], ", ")
            for value in offer.findall("locations/location")
        ]) or text(offer.findtext("location"))
        employment_code = text(offer.findtext("employment_type_code"))
        employment_type = "full_time" if employment_code in _FULL_TIME else "unknown"
        raw_text = "\n".join(filter(None, (
            overview, requirements, title, location,
            "Employment type: full-time" if employment_type == "full_time" else "",
        )))
        published_at = offer.findtext("published_at")
        if isinstance(published_at, str) and published_at.endswith(" UTC"):
            published_at = published_at.removesuffix(" UTC").replace(" ", "T") + "+00:00"
        published = timestamp(published_at)

        return Job(
            id=f"{self.company}::recruitee::{board}:{identity}", company=self.company, title=title,
            location=location, department=text(offer.findtext("department")) or None, category=None,
            url=url, source_platform=self.source_platform, posted_at=published, detected_at=now,
            raw_text=raw_text[:MAX_DESCRIPTION_CHARS], role_type="unknown", priority="normal",
            matched_keywords=(), source_board=board, source_url=endpoint, source_job_id=identity,
            posted_at_kind="last_published" if published else "unknown",
            employment_type=employment_type,
            description_complete=overview_complete and requirements_complete and len(raw_text) <= MAX_DESCRIPTION_CHARS,
        )
