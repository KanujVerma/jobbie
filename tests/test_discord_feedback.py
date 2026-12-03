"""Signed Discord interactions and future delivery using the real scan entry point."""
import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.freshness import observe_scan, source_key
from tests.test_database_screening_integration import prepare
from tests.test_screening_providers import Response


def send_interaction(app, key, payload, *, timestamp=None, tampered=False):
    body = json.dumps(payload).encode()
    timestamp = (timestamp or str(int(time.time()))).encode()
    signed = body + b" " if tampered else body
    headers = [
        (b"x-signature-timestamp", timestamp),
        (b"x-signature-ed25519", key.sign(timestamp + signed).hex().encode()),
    ]
    events = []

    async def receive():
        return {"type": "http.request", "body": body}

    async def send(event):
        events.append(event)

    asyncio.run(app({"type": "http", "method": "POST", "headers": headers}, receive, send))
    return events[0]["status"], json.loads(events[1]["body"])


def test_signed_owner_feedback_changes_future_alerts_and_undo(tmp_path, monkeypatch):
    from src import notifier
    from src.discord_feedback import FeedbackConfig, discord_feedback_app

    main, _, _, initial, _, args, path, store, screening, gate = prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "Notifier", notifier.Notifier)
    key = Ed25519PrivateKey.generate()
    for name, value in {
        "JOBBIE_DISCORD_FEEDBACK_READY": "true", "DISCORD_APPLICATION_ID": "123",
        "DISCORD_ALERT_CHANNEL_ID": "234", "DISCORD_OWNER_ID": "345",
        "DISCORD_PUBLIC_KEY": key.public_key().public_bytes_raw().hex(),
        "DISCORD_BOT_TOKEN": "synthetic.bot.token",
        "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/999/synthetic",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("JOBBIE_OPENAI_RESEARCH_VALIDATED_POLICY", raising=False)
    config = main.load_config(args.config)
    jobs = [replace(initial, title="Software Engineer")]
    board = config.companies[0]
    other_board = {**board, "name": "Other"}
    config.companies.append(other_board)
    original_init = main.ADAPTER_REGISTRY["stub"].__init__

    def init(adapter, name, *args, **kwargs):
        original_init(adapter, name, *args, **kwargs)
        adapter.fetch = lambda: (job for job in jobs if job.company == name)

    monkeypatch.setattr(main.ADAPTER_REGISTRY["stub"], "__init__", init)
    store.acquire()
    state, revision = store.load()
    baseline = datetime.now(timezone.utc) - timedelta(minutes=2)
    for item in (board, other_board):
        observe_scan(state, source_key(item), [], baseline, baseline, complete=True)
    store.save(state, revision)
    store.release()

    calls = []
    def deliver(url, *, json, **kwargs):
        assert url == "https://discord.com/api/v10/channels/234/messages"
        assert kwargs["headers"]["Authorization"] == "Bot synthetic.bot.token"
        calls.append(json)
        return Response(200, {"id": str(500 + len(calls)), "channel_id": "234", "author": {"id": "123"}})

    post = Mock(side_effect=deliver)
    monkeypatch.setattr(notifier.requests, "post", post)
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert post.call_count == 1
    initial_components = calls[0]["components"]
    buttons = initial_components[0]["components"]
    assert [button["label"] for button in buttons] == [
        "More software engineering", "Less software engineering", "More from this employer",
    ]
    assert all(button["emoji"]["name"] for button in buttons)
    assert "private test skill" not in str(calls)

    feedback = discord_feedback_app(FeedbackConfig.from_environment(), lambda: sqlite3.connect(path, isolation_level=None))
    first_message = {"id": "501", "author": {"id": "123"}, "components": initial_components}

    def click(button, interaction_id, *, user="345", message=first_message, channel="234", **request):
        event = {"id": interaction_id, "type": 3, "application_id": "123", "channel_id": channel,
                 "member": {"user": {"id": user}}, "message": message,
                 "data": {"component_type": 2, "custom_id": button["custom_id"]}}
        return send_interaction(feedback, key, event, **request)

    assert send_interaction(feedback, key, {"type": 1}) == (200, {"type": 1})
    assert click(buttons[1], "601", tampered=True)[0] == 401
    assert click(buttons[1], "601", timestamp="100")[0] == 401
    assert click(buttons[1], "601", user="456")[1]["data"]["flags"] == 64
    assert click(buttons[1], "601", channel="456")[1]["data"]["flags"] == 64
    assert screening.post.call_count == 1

    # The callback can save during a scan's writer lease using the same private ledger.
    store.acquire()
    status, saved = click(buttons[1], "601")
    store.release()
    assert status == 200 and saved["data"]["flags"] == 64
    assert "less software engineering" in saved["data"]["content"].lower()
    assert "Undo" == saved["data"]["components"][0]["components"][0]["label"]
    assert click(buttons[1], "601")[1] == saved
    assert "already" in click(buttons[1], "602")[1]["data"]["content"].lower()

    jobs += [
        replace(jobs[0], id="acme-next", url="https://example.com/job/acme-next"),
        replace(jobs[0], id="other-next", company="Other", url="https://example.com/job/other-next"),
        replace(jobs[0], id="stale", url="https://example.com/job/stale",
                source_platform="greenhouse", posted_at_kind="first_published",
                posted_at=datetime.now(timezone.utc) - timedelta(days=2)),
        replace(jobs[0], id="ineligible", url="https://example.com/job/ineligible", employment_type="internship"),
    ]
    assert main.do_run(args, database=store, screening=gate()) == 0
    post.assert_called_once()
    state, _ = store.load()
    assert "acme-next" in state["review_queue"]
    assert "other-next" in state["review_queue"]

    assert "employer" in click(buttons[2], "603")[1]["data"]["content"].lower()
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert post.call_count == 2
    assert calls[-1]["embeds"][0]["url"].endswith("/acme-next")

    undo_components = saved["data"]["components"]
    undo = undo_components[0]["components"][0]
    undo_message = {"id": "800", "flags": 64, "author": {"id": "123"}, "components": undo_components}
    assert click(undo, "604", message=undo_message)[1]["data"]["content"] == "Preference undone."
    assert click(undo, "604", message=undo_message)[1]["data"]["flags"] == 64
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert post.call_count == 3
    assert calls[-1]["embeds"][0]["url"].endswith("/other-next")
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert post.call_count == 3
    assert set(store.load()[0]["alerted_urls"]) == {jobs[0].url, jobs[1].url, jobs[2].url}
    no_type = replace(jobs[0], id="unknown", url="https://example.com/job/unknown", title="Rotational Associate")
    jobs.append(no_type)
    assert "less software" in click(buttons[1], "605")[1]["data"]["content"].lower()
    assert "more software" in click(buttons[0], "606")[1]["data"]["content"].lower()
    assert "changed" in click(undo, "607", message=undo_message)[1]["data"]["content"].lower()
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert post.call_count == 4
    assert calls[-1]["embeds"][0]["url"].endswith("/unknown")
    assert [b["label"] for b in calls[-1]["components"][0]["components"]] == ["More from this employer"]

    import src.discord_feedback as module
    with sqlite3.connect(path) as db:
        assert module.FeedbackStore(db).preferences().priority(jobs[2])
        assert not module.FeedbackStore(db).preferences().suppresses(jobs[2])

    # An app alert's in-place research edit keeps its original feedback buttons.
    ack = store.load()[0]["alerted_urls"][no_type.url]
    sender = notifier.Notifier("https://discord.com/api/webhooks/999/synthetic")
    sender.configure_feedback(FeedbackConfig.from_environment())
    message = {"id": "504", "channel_id": "234", "author": {"id": "123"}}
    patch = Mock(return_value=Response(200, message))
    monkeypatch.setattr(notifier.requests, "patch", patch)
    notes = [{"topic": "product", "confidence": "employer_reported", "summary": "A software company",
              "source_url": "https://example.com/"}]
    assert sender.refresh_alert(ack["discord_receipt"], no_type.id, notes)
    assert patch.call_args.args[0] == "https://discord.com/api/v10/channels/234/messages/504"
    # Discord's PATCH updates only supplied fields.
    assert "components" not in patch.call_args.kwargs["json"]


def test_partial_setup_keeps_ordinary_webhook_delivery(tmp_path, monkeypatch):
    from src import notifier

    main, _, _, _, _, args, _, store, _, gate = prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "Notifier", notifier.Notifier)
    monkeypatch.setenv("JOBBIE_DISCORD_FEEDBACK_READY", "true")
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.delenv("JOBBIE_OPENAI_RESEARCH_VALIDATED_POLICY", raising=False)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/999/synthetic")
    post = Mock(return_value=Response(200, {"id": "501"}))
    monkeypatch.setattr(notifier.requests, "post", post)

    assert main.do_run(args, database=store, screening=gate()) == 0
    post.assert_called_once()
    assert post.call_args.args[0] == "https://discord.com/api/webhooks/999/synthetic?wait=true"
    assert "components" not in post.call_args.kwargs["json"]
    assert "Authorization" not in post.call_args.kwargs["headers"]
