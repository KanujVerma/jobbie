"""Weekly RocketList company metadata for discovering official employer boards."""
import csv
import gzip
import hashlib
import io
import json
import logging
import re
from urllib.parse import urlencode, urlsplit

import requests

from src.adapters.public_board import public_https_url
from src.public_feeds import candidate_boards

REPOSITORY = "https://github.com/rocketlist-ai/startup-jobs"
API = "https://api.github.com/repos/rocketlist-ai/startup-jobs/releases"
LICENSE_URL = "https://raw.githubusercontent.com/rocketlist-ai/startup-jobs/main/DATA_LICENSE.md"
LICENSE_DIGEST = "c32d9d913f06b3a76095b6c4e83e46c7838b01a13db5926b5a815114e9d91ab4"
HOSTS = {"jobs.ashbyhq.com": "ashby", "jobs.lever.co": "lever",
         "boards.greenhouse.io": "greenhouse", "job-boards.greenhouse.io": "greenhouse"}
WEEK = 7 * 86400
DAY = 86400
SPEEDRUN_JOBS = "https://speedrun-talent-network.com/api/v1/jobs"
HN_API = "https://hacker-news.firebaseio.com/v0"
ENGINEERING_TITLE = re.compile(r"\b(software|full.stack|front.end|back.end|developer|forward.deployed|"
                               r"product engineer|machine learning|ai|agents?|llm|data engineer|product manager)\b", re.I)
logger = logging.getLogger(__name__)


def _read(response, limit):
    with response:
        if response.status_code != 200:
            raise ValueError("directory data unavailable")
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError("directory data too large")
        return bytes(data)


def _download_asset(http, asset_id, size):
    try:
        response = http.get(f"{API}/assets/{asset_id}", headers={"Accept": "application/octet-stream"}, stream=True)
    except requests.HTTPError as error:
        if error.response is None or error.response.status_code != 302:
            raise
        with error.response as redirect:
            url = redirect.headers.get("Location", "")
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.netloc != "release-assets.githubusercontent.com"
                    or not parsed.path.startswith("/github-production-release-asset/") or parsed.fragment):
                raise ValueError("unrecognized GitHub asset destination")
        response = http.get(url, stream=True)
    return _read(response, size)


def _boards(data):
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as zipped:
        plain = zipped.read(16 * 1024 * 1024 + 1)
    if len(plain) > 16 * 1024 * 1024:
        raise ValueError("directory is too large")
    rows = csv.DictReader(io.StringIO(plain.decode("utf-8-sig"), newline=""))
    if not {"name", "stage", "active", "careers_url", "industry", "hq_country"} <= set(rows.fieldnames or []):
        raise ValueError("unrecognized company directory")
    groups = {}
    for row in rows:
        if row["active"] != "True" or row["stage"] not in {"Pre-Seed", "Seed", "Series A", "Series B", "Series C"}:
            continue
        url = urlsplit(public_https_url(row["careers_url"], HOSTS) or "")
        name = (row["name"] or "").strip()
        if not (name and len(name) <= 160 and name.isprintable() and
                re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9_-]{0,99}/?", url.path) and not url.query):
            continue
        provider = HOSTS[url.hostname]
        slug = url.path.strip("/")
        host = "job-boards.greenhouse.io" if provider == "greenhouse" else url.hostname
        key = provider, slug.casefold()
        group = groups.setdefault(key, {"provider": provider, "board_id": slug, "board_url": f"https://{host}/{slug}",
                                        "employers": [], "source_ids": ["rocketlist"], "ownership": "unverified"})
        if name not in group["employers"]:
            group["employers"].append(name)
        group["priority"] = max(group.get("priority", 0), int(row["hq_country"] == "United States")
                                + 2 * int(row["industry"] in {"AI & ML", "Developer Tools", "Data & Analytics", "Enterprise Software"}))
    return sorted(groups.values(), key=lambda g: (-g["priority"], g["board_id"].casefold()))[:500]


def refresh_directory(cache, http, now, persist):
    if now < cache.get("next_check", 0):
        return
    cache["next_check"] = now + WEEK
    persist()
    try:
        release = json.loads(_read(http.get(API + "/tags/latest", stream=True), 512 * 1024))
        asset, = [a for a in release["assets"] if a["name"] == "companies.csv.gz"]
        digest, size = asset["digest"], asset["size"]
        if (not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or type(size) is not int or not 0 < size <= 4 * 1024 * 1024
                or type(asset["id"]) is not int or asset["id"] <= 0):
            raise ValueError("unverified directory asset")
        if cache.get("digest") == digest:
            return
        if hashlib.sha256(_read(http.get(LICENSE_URL, stream=True), 16384)).hexdigest() != LICENSE_DIGEST:
            raise ValueError("dataset reuse terms changed")
        data = _download_asset(http, asset["id"], size)
        if len(data) != size or "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("directory checksum mismatch")
        groups = _boards(data)
    except (KeyError, TypeError, ValueError, OSError, EOFError, csv.Error, requests.RequestException) as error:
        logger.warning("RocketList refresh deferred (%s)", type(error).__name__)
        return
    cache.update(digest=digest, boards=groups, attribution="RocketList · https://rocketlist.ai · " + REPOSITORY)
    persist()


def _json(http, url):
    response = http.get(url, headers={"Accept": "application/json"}, timeout=5, stream=True)
    return json.loads(_read(response, 2 * 1024 * 1024))


def _a16z_leads(http):
    common = {"source": "jobbie", "scope": "portfolio", "posted": "7d",
              "stage": "pre_seed,seed,series_a,series_b,series_c"}
    priority = {"spec": "llm_application_agents,solutions_forward_deployed"}
    early = {"fn": "engineering,data,product", "lvl": "new_grad,junior"}
    checked = set()
    for filters in (priority, early):
        listings = _json(http, f"{SPEEDRUN_JOBS}?{urlencode({**common, **filters})}")
        selected = 0
        for job in listings["jobs"]:
            identity = job.get("id")
            if (not isinstance(identity, str) or identity in checked
                    or not re.fullmatch(r"[a-f0-9-]{36}", identity)
                    or not ENGINEERING_TITLE.search(job.get("title") or "")
                    or job.get("stealth") or job.get("seniority") in {"intern", "senior", "staff", "exec"}
                    or job.get("employment_type") not in {None, "FullTime"}):
                continue
            if selected == 4:
                break
            selected += 1
            checked.add(identity)
            try:
                detail = _json(http, f"{SPEEDRUN_JOBS}/{identity}?source=jobbie")["job"]
            except requests.HTTPError as error:
                if error.response is not None and error.response.status_code == 404:
                    continue
                raise
            apply = detail.get("apply")
            if (detail.get("id") == identity and detail.get("status") == "open"
                    and isinstance(apply, dict) and apply.get("kind") == "external"):
                yield {"employer": detail.get("company"), "url": apply.get("url"), "source_id": "a16z-speedrun"}


def _yc_leads(http):
    # The published Hacker News API is permitted. The YC jobs website is not a feed.
    for identity in _json(http, f"{HN_API}/jobstories.json")[:8]:
        if type(identity) is not int or identity <= 0:
            continue
        story = _json(http, f"{HN_API}/item/{identity}.json")
        if (not isinstance(story, dict) or story.get("id") != identity or story.get("type") != "job"
                or story.get("deleted") or story.get("dead")):
            continue
        title = story.get("title")
        company = re.match(r"^(.+?) \(YC [A-Z][A-Z0-9/ ]*\)", title) if isinstance(title, str) else None
        if company:
            yield {"employer": company[1], "url": story.get("url"), "source_id": "yc-hacker-news"}


def refresh_portfolios(cache, http, now, persist):
    """Look up a bounded sample daily. Only employer board URLs enter discovery."""
    boards = []
    for source, leads in (("a16z", _a16z_leads), ("yc", _yc_leads)):
        source_cache = cache.setdefault(source, {})
        if now >= source_cache.get("next_check", 0):
            source_cache["next_check"] = now + DAY
            persist()
            try:
                source_cache["boards"] = candidate_boards(list(leads(http)), allow_board_urls=True)
            except (AttributeError, KeyError, TypeError, ValueError, OSError, requests.RequestException) as error:
                logger.warning("%s discovery deferred (%s)", source, type(error).__name__)
            else:
                logger.info("%s discovery found %d board candidates", source, len(source_cache["boards"]))
                persist()
        boards.extend(source_cache.get("boards", ()))
    return boards
