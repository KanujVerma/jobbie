"""Signed Discord interactions and future delivery using the real scan entry point."""
import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.freshness import observe_scan, source_key
from src.models import CompensationRange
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


def test_posting_feedback_requires_independent_examples_to_adjust_work_preference():
    from src.application_cli import annotate
    from src.discord_feedback import AlertPreferences

    state = {}
    work = ("work", "forward-deployed")

    def feedback(identity, company, verdict, about_work=False):
        return annotate(state, "feedback", identity, "Prefer more product work" if about_work else None,
                        verdict=verdict, about_work=about_work,
                        item={"company": company, "title": "Forward Deployed Engineer"})

    def learned():
        return AlertPreferences({}).with_target_roles(state["owner_actions"]).directions[work]

    assert feedback("first", "First", "pass", True)
    assert feedback("same-employer", "First", "pass", True)
    assert feedback("no-reason", "Second", "pass")
    assert learned() == "more"
    assert feedback("no-reason", "Second", "pass", True)
    assert not feedback("no-reason", "Second", "pass", True)
    assert learned() == "less"
    assert AlertPreferences({work: "more"}).with_target_roles(state["owner_actions"]).directions[work] == "more"
    assert feedback("no-reason", "Second", "unsure")
    assert learned() == "more"


def test_signed_owner_feedback_changes_future_alerts_and_undo(tmp_path, monkeypatch):
    from src import notifier
    from src.database_state import DatabaseState
    from src.discord_feedback import FeedbackConfig, discord_feedback_app
    from tests.test_screening_providers import jev_payload

    main, _, _, initial, _, args, path, store, screening, make_gate = prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "Notifier", notifier.Notifier)
    key = Ed25519PrivateKey.generate()
    for name, value in {
        "JOBBIE_DISCORD_FEEDBACK_READY": "true", "DISCORD_APPLICATION_ID": "123",
        "DISCORD_ALERT_CHANNEL_ID": "234", "DISCORD_OWNER_ID": "345",
        "DISCORD_PUBLIC_KEY": key.public_key().public_bytes_raw().hex(),
        "DISCORD_BOT_TOKEN": "synthetic.bot.token",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL")
    monkeypatch.delenv("JOBBIE_OPENAI_RESEARCH_VALIDATED_POLICY", raising=False)
    config = main.load_config(args.config)
    board = config.companies[0]
    board["network_priority"] = True
    other_board = {**board, "name": "Other", "network_priority": False}
    config.companies.append(other_board)
    initial = replace(initial, title="Software Engineer", description_complete=True,
                      raw_text="Full-time, 0–1 years. Build Python services and PostgreSQL integrations.")
    jobs = [initial]

    def opening(id, company, fit="Borderline", **changes):
        return replace(initial, id=id, url=f"https://example.com/job/{id}", company=company,
                       raw_text=f"{fit}. {initial.raw_text}", **changes)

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

    def respond(_url, *, json, **kwargs):
        body = jev_payload()
        evidence = str(json)
        for marker, field, choice in (
            ("Borderline", "profile_fit", "weak"),
            ("UnknownAuthorization", "work_authorization", "unknown"),
            ("WrongGraduation", "graduation", "incompatible"),
            ("UnknownRole", "role_category", "unknown"),
        ):
            if marker in evidence:
                answer = body["answers"][field]
                answer.update(choice=choice, confidence=1.0,
                              probabilities={name: float(name == choice) for name in answer["probabilities"]})
        if any(marker in evidence for marker in ("UnknownAuthorization", "WrongGraduation", "UnknownRole")):
            answer = body["answers"]["profile_fit"]
            answer.update(choice="weak", confidence=1.0, probabilities={"weak": 1.0, "strong": 0.0, "unknown": 0.0})
        return Response(200, body)

    screening.post.side_effect = respond
    gate = make_gate()
    gate.profile = {"skills": ["Python", "PostgreSQL", "Private Test Skill"]}

    calls = []
    replies = []

    def deliver(url, *, json, **kwargs):
        assert url == "https://discord.com/api/v10/channels/234/messages"
        assert kwargs["headers"]["Authorization"] == "Bot synthetic.bot.token"
        calls.append(json)
        return Response(200, {"id": str(500 + len(calls)), "channel_id": "234", "author": {"id": "123"}})

    def patch(url, *, json, **kwargs):
        if "/webhooks/" in url:
            assert url == "https://discord.com/api/v10/webhooks/123/synthetic-interaction/messages/@original"
            replies.append(json)
            return Response(200)
        assert url == "https://discord.com/api/v10/channels/234/messages/501"
        assert "components" not in json
        return Response(200, {"id": "501", "channel_id": "234", "author": {"id": "123"}})

    monkeypatch.setattr(notifier.requests, "post", deliver)
    monkeypatch.setattr(notifier.requests, "patch", patch)

    def scan():
        assert main.do_run(args, database=store, screening=gate) == 0
        return {item["embeds"][0]["url"].rsplit("/", 1)[1] for item in calls}

    assert scan() == {"a"}
    initial_components = calls[0]["components"]
    more, less, company = initial_components[0]["components"]
    assert [button["label"] for button in (more, less, company)] == [
        "More software engineering", "Less software engineering", "More from Acme",
    ]
    assert company["emoji"]["name"] == "⭐"

    def connect():
        return sqlite3.connect(path, isolation_level=None)

    load = Mock(side_effect=lambda db: DatabaseState(db).load()[0])
    feedback = discord_feedback_app(FeedbackConfig.from_environment(), connect, load)
    first_message = {"id": "501", "author": {"id": "123"}, "components": initial_components}

    def click(button, interaction_id, *, user="345", message=first_message, channel="234", **request):
        event = {"id": interaction_id, "type": 3, "application_id": "123", "channel_id": channel,
                 "member": {"user": {"id": user}}, "message": message,
                 "data": {"component_type": 2, "custom_id": button["custom_id"]}}
        return send_interaction(feedback, key, event, **request)

    def missing(user="345", channel="234", **request):
        event = {"id": "900", "type": 2, "application_id": "123", "channel": {"id": channel},
                 "member": {"user": {"id": user}}, "token": "synthetic-interaction",
                 "data": {"type": 1, "name": "what-did-i-miss"}}
        return send_interaction(feedback, key, event, **request)

    def undo(saved, interaction_id):
        components = saved["data"]["components"]
        button = components[0]["components"][0]
        assert button["label"] == "Undo"
        message = {"id": "800", "flags": 64, "author": {"id": "123"}, "components": components}
        return click(button, interaction_id, message=message)[1]["data"]["content"]

    assert send_interaction(feedback, key, {"type": 1}) == (200, {"type": 1})
    assert click(more, "601", tampered=True)[0] == 401
    assert click(more, "601", timestamp="100")[0] == 401
    assert click(more, "601", user="456")[1]["data"]["flags"] == 64
    assert click(more, "601", channel="456")[1]["data"]["flags"] == 64
    assert missing(tampered=True)[0] == 401
    assert missing(user="456")[1]["type"] == 4
    assert missing(channel="456")[1]["type"] == 4
    assert not replies
    load.assert_not_called()

    # Ignored alerts and ordinary messages leave the clean preference state inert.
    unknown_interaction = {"type": 3, "application_id": "123", "data": {"custom_id": "unrelated"}}
    send_interaction(feedback, key, unknown_interaction)
    jobs.extend([
        opening("promotable", "Other"),
        opening("unknown-authority", "Other", fit="UnknownAuthorization"),
        opening("ineligible-graduation", "Other", fit="WrongGraduation"),
        opening("unknown-role", "Other", fit="UnknownRole"),
        opening("internship", "Other", employment_type="internship"),
        opening("stale", "Other", source_platform="greenhouse", posted_at_kind="first_published",
                posted_at=datetime.now(timezone.utc) - timedelta(days=2)),
        opening("incomplete", "Other", description_complete=False),
        opening("underpaid", "Other", compensation=(
            CompensationRange(Decimal("65000"), Decimal("75000"), "USD", "1 YEAR", "synthetic"),
        )),
        opening("clearance", "Other", fit="Borderline. Active security clearance required"),
        replace(opening("no-overlap", "Other"), raw_text="Borderline. Write generic reports."),
    ])
    assert scan() == {"a"}
    assert missing() == (200, {"type": 5, "data": {"flags": 64}})
    assert [embed["url"] for embed in replies[-1]["embeds"]] == ["https://example.com/job/promotable"]
    explanation = replies[-1]["embeds"][0]["description"].casefold()
    assert "profile match" in explanation and "python" in explanation and "postgresql" in explanation
    assert "private test skill" not in str(replies).casefold()
    assert replies[-1]["allowed_mentions"] == {"parse": []}

    private_rows = replies[-1]["components"]
    missed_more, missed_employer = private_rows[0]["components"]
    assert [missed_more["label"], missed_employer["label"]] == ["More software engineering", "More from Other"]
    private_message = {"id": "901", "flags": 64, "author": {"id": "123"}, "components": private_rows}
    assert "unavailable" in click(missed_more, "598", user="456", message=private_message)[1]["data"]["content"]
    assert "unavailable" in click(missed_more, "598", message={**private_message, "flags": 0})[1]["data"]["content"]
    _, saved_employer = click(missed_employer, "599", message=private_message)
    assert undo(saved_employer, "600") == "Preference undone."

    # The callback can save during the scanner lease. A positive signal can
    # change the selected set even when there was no earlier negative signal.
    store.acquire()
    status, saved = click(missed_more, "601", message=private_message)
    store.release()
    assert status == 200 and saved["data"]["flags"] == 64
    assert click(missed_more, "601", message=private_message)[1] == saved
    assert "already" in click(more, "602")[1]["data"]["content"].lower()
    assert scan() == {"a", "promotable"}
    assert undo(saved, "603") == "Preference undone."
    jobs.append(opening("after-positive-undo", "Other"))
    assert scan() == {"a", "promotable"}

    # A less signal withholds a future borderline alert. Strong fits of the
    # same type still alert, and the independent company signal can offset it.
    _, saved_less = click(less, "604")
    jobs.extend([
        opening("held", "Acme"), opening("strong", "Acme", fit="Strong"),
        opening("second", "Other"), opening("third", "Other"), opening("fourth", "Other"),
    ])
    assert scan() == {"a", "promotable", "strong"}
    assert missing()[1]["type"] == 5
    ids = [b["custom_id"] for row in replies[-1]["components"] for b in row["components"]]
    assert len(ids) == len(set(ids))
    embeds = replies[-1]["embeds"]
    assert len(embeds) == 3 and any(embed["url"].endswith("/held") for embed in embeds)
    assert "less software engineering" in next(embed["description"].lower() for embed in embeds
                                                if embed["url"].endswith("/held"))
    assert undo(saved_less, "605") == "Preference undone."
    assert scan() == {"a", "promotable", "strong", "held"}
    click(less, "606")
    jobs.append(opening("company-offset", "Acme"))
    assert scan() == {"a", "promotable", "strong", "held"}
    click(company, "607")
    assert scan() == {"a", "promotable", "strong", "held", "company-offset"}
    assert len(calls) == 5

    from src import discord_feedback
    with monkeypatch.context() as clock:
        future = Mock(wraps=datetime)
        future.now.return_value = datetime.now(timezone.utc) + timedelta(days=1)
        clock.setattr(discord_feedback, "datetime", future)
        assert missing()[1]["type"] == 5
        assert not replies[-1]["embeds"]

    jobs[:] = [job for job in jobs if job.company == "Acme"]
    scan()
    assert missing()[1]["type"] == 5
    assert not replies[-1]["embeds"]
    assert "no" in replies[-1]["content"].casefold()
    assert not replies[-1]["components"]

    ack = store.load()[0]["alerted_urls"][initial.url]
    sender = notifier.Notifier("")
    sender.configure_feedback(FeedbackConfig.from_environment())
    notes = [{"topic": "product", "confidence": "employer_reported", "summary": "A software company",
              "source_url": "https://example.com/"}]
    assert sender.refresh_alert(ack["discord_receipt"], initial.id, notes)


def test_work_feedback_uses_solution_duties_and_explicit_sales_titles(tmp_path, monkeypatch):
    from src.discord_feedback import alert_components

    _, _, _, job, _, _, _, _, _, _ = prepare(tmp_path, monkeypatch)
    for title, text, expected in [
        ("Sales Engineer", "", "sales engineering"),
        ("Solutions Engineer", "Own a sales quota and run presales demonstrations.", "sales engineering"),
        ("Solutions Engineer", "Implement customer integrations and own production deployments.", "implementation engineering"),
        ("Solutions Engineer", "Own a sales quota and implement customer integrations.", None),
        ("Solutions Engineer", "Partner with customers.", None),
        ("Implementation Engineer", "", "implementation engineering"),
    ]:
        buttons = alert_components(replace(job, title=title, raw_text=text))[0]["components"]
        labels = [button["label"] for button in buttons]
        assert labels == ([f"More {expected}", f"Less {expected}"] if expected else []) + ["More from Acme"]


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


def test_register_missed_command_upserts_only_the_alert_guild(monkeypatch, capsys):
    from src import discord_feedback

    monkeypatch.setenv("DISCORD_APPLICATION_ID", "123")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "synthetic.bot.token")
    post = Mock(return_value=Response(201))
    monkeypatch.setattr(discord_feedback.requests, "post", post)

    assert discord_feedback.main(["--register-missed-command", "456"]) == 0
    assert post.call_args.args[0] == "https://discord.com/api/v10/applications/123/guilds/456/commands"
    assert post.call_args.kwargs["json"]["name"] == "what-did-i-miss"
    assert post.call_args.kwargs["json"]["type"] == 1
    assert post.call_args.kwargs["allow_redirects"] is False
    assert "synthetic.bot.token" not in capsys.readouterr().out
