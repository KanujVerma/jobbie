import gzip
import hashlib
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import responses

from src import startup_directory as directory
from src.http import HTTPClient


def test_release_is_conditional_and_checksum_verified(monkeypatch):
    terms = b"approved test terms"
    data = gzip.compress(b"name,stage,active,careers_url,industry,hq_country\n"
                         b"Acme,Seed,True,https://jobs.ashbyhq.com/acme,AI & ML,United States\n"
                         b"Other,Public,True,https://jobs.lever.co/other,AI & ML,United States\n")
    monkeypatch.setattr(directory, "LICENSE_DIGEST", hashlib.sha256(terms).hexdigest())
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    asset = {"name": "companies.csv.gz", "size": len(data), "id": 123, "digest": digest}
    meta = {"assets": [asset]}
    signed = "https://release-assets.githubusercontent.com/github-production-release-asset/example?test=signed"
    cache, persist, http = {}, Mock(), HTTPClient("Jobbie-test", max_retries=0)
    with responses.RequestsMock() as mock:
        latest = mock.get(directory.API + "/tags/latest", json=meta)
        license_req = mock.get(directory.LICENSE_URL, body=terms)
        mock.get(directory.API + "/assets/123", status=302, headers={"Location": signed})
        download = mock.get(signed, body=data)
        directory.refresh_directory(cache, http, 1000, persist)
        directory.refresh_directory(cache, http, 1001, persist)
        directory.refresh_directory(cache, http, 1000 + directory.WEEK, persist)
        assert latest.call_count == 2 and download.call_count == license_req.call_count == 1
        assert [g["employers"] for g in cache["boards"]] == [["Acme"]]
        assert cache["digest"] == digest and "rocketlist.ai" in cache["attribution"]
        asset["digest"] = "sha256:" + "0" * 64
        mock.replace(responses.GET, directory.API + "/tags/latest", json=meta)
        directory.refresh_directory(cache, http, 1000 + 2 * directory.WEEK, persist)
        assert cache["digest"] == digest and len(cache["boards"]) == 1


def test_portfolios_use_official_api_and_cache_board_links(monkeypatch):
    identity = "8a7a2849-a386-4ad7-9e49-93ce102a8d12"
    ignored = "8d9fb83f-b99a-4d93-afa5-93ca4c27b213"
    listing_calls = []

    def read(http, url):
        if url.startswith(directory.SPEEDRUN_JOBS + "?"):
            listing_calls.append(parse_qs(urlsplit(url).query))
            return {"jobs": [{"id": identity, "title": "Forward Deployed Engineer"},
                             {"id": ignored, "title": "Senior Software Engineer", "seniority": "senior"}]}
        if url == f"{directory.SPEEDRUN_JOBS}/{identity}?source=jobbie":
            return {"job": {"id": identity, "status": "open", "company": "Acme", "apply": {
                "kind": "external", "url": "https://jobs.lever.co/acme/abc-123/apply"}}}
        if url == f"{directory.HN_API}/jobstories.json":
            return [1, 2, 3]
        links = {1: "https://jobs.ashbyhq.com/smallco", 2: "https://www.ycombinator.com/companies/smallco/jobs/role"}
        article_id = int(urlsplit(url).path.rsplit('/', 1)[-1].split('.')[0])
        return {"id": article_id, "type": "job", "title": "SmallCo (YC W26) is hiring AI engineers",
                "url": links.get(article_id), "dead": article_id == 3}

    fetch = Mock(side_effect=read)
    monkeypatch.setattr(directory, "_json", fetch)
    cache, persist = {}, Mock()
    boards = directory.refresh_portfolios(cache, None, 1000, persist)
    assert [(board["board_url"], board["source_ids"]) for board in boards] == [
        ("https://jobs.lever.co/acme", ["a16z-speedrun"]), ("https://jobs.ashbyhq.com/smallco", ["yc-hacker-news"]),
    ]
    assert len(listing_calls) == 2 and fetch.call_count == 7
    assert directory.refresh_portfolios(cache, None, 1001, persist) == boards
    assert fetch.call_count == 7
