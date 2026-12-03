"""Exercise auto research through the scanner and its private database."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from cryptography.fernet import Fernet

from src.freshness import observe_scan, source_key
from src.screening_gate import reasoning_key_tag
from src.screening_providers import LUNA_MODEL
from tests.test_database_screening_integration import prepare
from tests.test_screening_providers import Response


@pytest.fixture
def scanner(tmp_path, monkeypatch):
    main, source, _, job, _, args, _, store, _, gate = prepare(tmp_path, monkeypatch)
    import src.notifier as discord

    board = main.load_config(args.config).companies[0]
    board["config"]["employer_careers_url"] = "https://example.com/careers"
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/123/synthetic")
    monkeypatch.setattr(main, "Notifier", discord.Notifier)
    posted = Mock(return_value=Response(200, {"id": "98765"}))
    patched = Mock(return_value=Response(200, {"id": "98765"}))
    monkeypatch.setattr(discord.requests, "post", posted)
    monkeypatch.setattr(discord.requests, "patch", patched)

    token, version, key = "synthetic-openai-token", "test-version", Fernet.generate_key()
    monkeypatch.setenv("OPENAI_API_KEY", token)
    monkeypatch.setenv("JOBBIE_OPENAI_BUDGET_VERIFIED", "true")
    monkeypatch.setenv("JOBBIE_OPENAI_RESEARCH_VALIDATED_POLICY", "public-research-v1")
    monkeypatch.setenv("JOBBIE_OPENAI_REASONING_CREDENTIAL_VERSION", version)
    monkeypatch.setenv("JOBBIE_SCREENING_CACHE_KEY", key.decode())
    bound = {"version": version, "key_tag": reasoning_key_tag(key, token)}
    store.acquire()
    state, revision = store.load()
    baseline = datetime.now(timezone.utc) - timedelta(minutes=2)
    observe_scan(state, source_key(board), [], baseline, baseline, complete=True)
    state["screening_openai_credentials"] = {version: Fernet(key).encrypt(json.dumps(bound).encode()).decode()}
    store.save(state, revision)
    store.release()
    lookup = Mock()
    monkeypatch.setattr(requests.Session, "post", lookup)
    return main, args, store, gate, source, job, posted, patched, lookup


def result(*rows, sources):
    return Response(200, {"model": LUNA_MODEL, "status": "completed", "output": [
        {"type": "web_search_call", "status": "completed", "action": {
            "type": "search", "sources": [{"type": "url", "url": url} for url in sources],
        }},
        {"type": "message", "content": [
            {"type": "output_text", "text": json.dumps({"facts": rows})},
        ]},
    ]})


def fact(topic, summary, url, *, scope="company", confidence="employer_reported"):
    return {"topic": topic, "summary": summary, "source_url": url, "scope": scope,
            "confidence": confidence, "as_of": None}


def test_run_delivers_before_research_and_edits_same_alert_once(scanner, capsys):
    main, args, store, gate, source, job, posted, patched, lookup = scanner
    official = "https://example.com/careers"
    original = source.read_bytes()

    def search(url, *, json, **kwargs):
        posted.assert_called_once()
        patched.assert_not_called()
        ack = store.load()[0]["alerted_urls"][job.url]
        assert ack["discord_receipt"]["message_id"] == "98765"
        assert ack["automatic_research"] == "attempted"
        assert url == "https://api.openai.com/v1/responses"
        assert json["model"] == LUNA_MODEL and json["store"] is False
        assert json["tools"][0]["type"] == "web_search"
        assert json["max_tool_calls"] == 3
        evidence = json["input"][-1]["content"]
        assert "private test skill" not in evidence
        assert job.raw_text not in evidence
        assert job.url in evidence
        assert kwargs["allow_redirects"] is False
        return result(
            fact("product", "Acme makes compliance software.", official),
            fact("interview_format", "The role includes live debugging.", job.url, scope="role"),
            fact("interview_preparation", "Practice explaining a debugging decision.", job.url,
                 scope="role", confidence="inferred"),
            fact("equity", "Invented", "https://invented.example/claim", scope="role"),
            sources=[official, job.url],
        )

    lookup.side_effect = search
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    posted.assert_called_once()
    lookup.assert_called_once()
    patched.assert_called_once()
    assert patched.call_args.args[0].endswith("/messages/98765")
    fields = patched.call_args.kwargs["json"]["embeds"][0]["fields"]
    assert any("live debugging" in row["value"] and job.url in row["value"] for row in fields)
    notes = store.load()[0]["company_intelligence"]["Acme"]
    assert {row["topic"] for row in notes} == {"product", "interview_format", "interview_preparation"}
    assert next(row for row in notes if row["topic"] == "interview_preparation")["confidence"] == "inferred"
    assert source.read_bytes() == original
    command = SimpleNamespace(command="research", id=job.id, import_file=None, update_alert=False)
    assert main.cmd_owner_action(command, database=store) == 0
    assert json.loads(capsys.readouterr().out) == notes


@pytest.mark.parametrize("failure", [requests.Timeout("do not log credential"), None])
def test_research_failure_preserves_alert_and_is_not_repeated(scanner, failure):
    main, args, store, gate, _, job, posted, patched, lookup = scanner
    if failure:
        lookup.side_effect = failure
    else:
        lookup.return_value = result(
            fact("product", "Unsupported.", "https://invented.example/claim"),
            sources=["https://example.com/careers"],
        )
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    posted.assert_called_once()
    lookup.assert_called_once()
    patched.assert_not_called()
    state, _ = store.load()
    assert job.url in state["alerted_urls"]
    assert not state.get("company_intelligence")


@pytest.mark.parametrize("setting", ["JOBBIE_OPENAI_RESEARCH_VALIDATED_POLICY",
                                     "JOBBIE_OPENAI_BUDGET_VERIFIED", "OPENAI_API_KEY"])
def test_research_stays_off_without_verified_policy_budget_and_key(scanner, monkeypatch, setting):
    main, args, store, gate, _, _, posted, patched, lookup = scanner
    monkeypatch.setenv(setting, "unverified")
    assert main.do_run(args, database=store, screening=gate()) == 0
    posted.assert_called_once()
    lookup.assert_not_called()
    patched.assert_not_called()


def test_cooldown_defers_without_retrying_or_losing_delivery(scanner):
    main, args, store, gate, _, job, posted, patched, lookup = scanner
    lookup.return_value = Response(429, headers={"Retry-After": "3600"})
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    posted.assert_called_once()
    lookup.assert_called_once()
    patched.assert_not_called()
    state, _ = store.load()
    assert "automatic_research" not in state["alerted_urls"][job.url]
    assert state["screening_provider_limits"]["https://api.openai.com/v1/responses"] > datetime.now(timezone.utc).timestamp()


def test_later_role_reuses_company_sources_and_keeps_its_own_scope(scanner):
    from dataclasses import replace

    main, args, store, gate, _, job, posted, patched, lookup = scanner
    next_job = replace(job, id="b", url="https://example.com/job/b", title="Security Engineer")

    class TwoJobs(main.ADAPTER_REGISTRY["stub"]):
        def fetch(self):
            yield job
            yield next_job

    main.ADAPTER_REGISTRY["stub"] = TwoJobs
    posted.side_effect = [Response(200, {"id": "98765"}), Response(200, {"id": "98766"})]
    patched.side_effect = [Response(200, {"id": "98765"}), Response(200, {"id": "98766"})]
    employer = "https://example.com/careers"
    anecdote = "https://forum.example/interviews/acme"

    def search(url, **kwargs):
        evidence = json.loads(kwargs["json"]["input"][-1]["content"])
        if evidence["public_posting_url"] == job.url:
            assert evidence["company_facts_cached"] is False
            return result(fact("product", "Acme makes compliance software.", employer), sources=[employer])
        assert evidence["public_posting_url"] == next_job.url
        assert evidence["company_facts_cached"] is True
        return result(
            fact("product", "Unneeded replacement.", employer),
            fact("interview_format", "An anecdote presented as role-specific.", anecdote, scope="role"),
            fact("interview_format", "Employer specifies a take-home exercise.", next_job.url, scope="role"),
            sources=[employer, anecdote, next_job.url],
        )

    lookup.side_effect = search
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert posted.call_count == 2 and lookup.call_count == 1
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert posted.call_count == lookup.call_count == patched.call_count == 2
    assert patched.call_args.args[0].endswith("/messages/98766")
    notes = store.load()[0]["company_intelligence"]["Acme"]
    assert {(row["topic"], row["job_id"], row["summary"]) for row in notes} == {
        ("product", None, "Acme makes compliance software."),
        ("interview_format", next_job.id, "Employer specifies a take-home exercise."),
    }


def test_discord_refresh_retries_original_message_after_cooldown(scanner, monkeypatch):
    import src.notifier as discord

    main, args, store, gate, _, job, posted, patched, lookup = scanner
    employer = "https://example.com/careers"
    lookup.return_value = result(fact("product", "Acme makes compliance software.", employer), sources=[employer])
    clock = [datetime.now(timezone.utc).timestamp()]
    monkeypatch.setattr(discord.time, "time", lambda: clock[0])
    patched.side_effect = [Response(429, headers={"retry-after": "3600"}), Response(200, {"id": "98765"})]

    assert main.do_run(args, database=store, screening=gate()) == 0
    assert store.load()[0]["alerted_urls"][job.url]["automatic_research"] == "saved"
    clock[0] += 3599
    assert main.do_run(args, database=store, screening=gate()) == 0
    patched.assert_called_once()

    clock[0] += 1
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert store.load()[0]["alerted_urls"][job.url]["automatic_research"] == "done"
    assert patched.call_count == 2
    assert all(call.args[0].endswith("/messages/98765") for call in patched.call_args_list)
    posted.assert_called_once()
    lookup.assert_called_once()


def test_irrecoverable_saved_receipts_do_not_block_new_research(scanner):
    main, args, store, gate, _, job, posted, patched, lookup = scanner
    employer = "https://example.com/careers"
    lookup.return_value = result(fact("product", "Acme makes compliance software.", employer), sources=[employer])
    store.acquire()
    state, revision = store.load()
    old_time = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    for old_id in ("missing", "mismatched"):
        state.setdefault("alerted_urls", {})[f"https://example.com/job/{old_id}"] = {
            "company": "Acme", "title": "Older job", "job_id": old_id, "alerted_at": old_time,
            "automatic_research": "saved",
        }
    state["alerted_urls"]["https://example.com/job/mismatched"]["discord_receipt"] = {
        "message_id": "123", "webhook_id": "456", "base_embed": {"fields": []}, "research_fields": [],
    }
    store.save(state, revision)
    store.release()

    assert main.do_run(args, database=store, screening=gate()) == 0
    receipts = store.load()[0]["alerted_urls"]
    assert receipts[job.url]["automatic_research"] == "done"
    assert all(receipts[f"https://example.com/job/{old_id}"]["automatic_research"] == "refresh_unavailable"
               for old_id in ("missing", "mismatched"))
    assert patched.call_args.args[0].endswith("/messages/98765")
    posted.assert_called_once()
    lookup.assert_called_once()
