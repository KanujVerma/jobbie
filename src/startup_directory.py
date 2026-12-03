"""Weekly RocketList company metadata for discovering official employer boards."""
import csv
import gzip
import hashlib
import io
import json
import logging
import re
from urllib.parse import urlsplit

import requests

from src.adapters.public_board import public_https_url

REPOSITORY = "https://github.com/rocketlist-ai/startup-jobs"
API = "https://api.github.com/repos/rocketlist-ai/startup-jobs/releases"
LICENSE_URL = "https://raw.githubusercontent.com/rocketlist-ai/startup-jobs/main/DATA_LICENSE.md"
LICENSE_DIGEST = "c32d9d913f06b3a76095b6c4e83e46c7838b01a13db5926b5a815114e9d91ab4"
HOSTS = {"jobs.ashbyhq.com": "ashby", "jobs.lever.co": "lever",
         "boards.greenhouse.io": "greenhouse", "job-boards.greenhouse.io": "greenhouse"}
WEEK = 7 * 86400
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
