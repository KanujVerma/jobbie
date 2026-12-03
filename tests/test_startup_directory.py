import gzip
import hashlib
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
