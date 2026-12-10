"""Signed Discord interactions and future delivery using the real scan entry point."""
import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.freshness import observe_scan, source_key
from src.models import CompensationRange
from tests.test_database_screening_integration import prepare
from tests.test_screening_providers import Response


def send_interaction(app, key, payload, *, timestamp=None, tampered=False, method="PUT"):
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

    asyncio.run(app({"type": "http", "method": method, "headers": headers}, receive, send))
    return events[0]["status"], json.loads(events[1]["body"])


def discord_receipt(edit):
    return {**edit, "id": "800", "flags": 64, "author": {"id": "123"}, "channel_id": "234"}


@pytest.fixture
def feedback_callback(tmp_path):
    from contextlib import closing

    from src.discord_feedback import FeedbackConfig, FeedbackStore, discord_feedback_app

    key = Ed25519PrivateKey.generate()
    path = tmp_path / "feedback.db"

    def connect():
        return sqlite3.connect(path, isolation_level=None)

    with closing(connect()) as db:
        FeedbackStore(db).prepare()
    config = FeedbackConfig("123", "234", "345", key.public_key(), "")
    app = discord_feedback_app(config, connect, Mock())

    def click(interaction_id, custom_id, *, private=False, method="PUT", **fields):
        return send_interaction(app, key, {
            "id": interaction_id, "type": 3, "application_id": "123", "channel_id": "234",
            "token": f"receipt-{interaction_id}", "member": {"user": {"id": "345"}},
            "message": {"id": "501", "author": {"id": "123"}, "flags": 64 if private else 0,
                        "components": [{"components": [{"type": 2, "custom_id": custom_id}]}]},
            "data": {"component_type": 2, "custom_id": custom_id}, **fields,
        }, method=method)

    def preferences():
        with closing(connect()) as db:
            return FeedbackStore(db).preferences().directions

    return click, preferences


def test_only_relay_method_can_complete_feedback(feedback_callback, monkeypatch):
    from src import discord_feedback

    click, preferences = feedback_callback
    patch = Mock()
    monkeypatch.setattr(discord_feedback.requests, "patch", patch)

    assert click("601", "jobbie:1:more:work:data", method="POST")[0] == 405
    patch.assert_not_called()
    assert preferences() == {}


def test_preference_stays_unchanged_when_discord_cannot_publish_undo(feedback_callback, monkeypatch):
    from src import discord_feedback

    click, preferences = feedback_callback
    patch = Mock(return_value=Response(500))
    monkeypatch.setattr(discord_feedback.requests, "patch", patch)

    status, _ = click("601", "jobbie:1:more:work:data")

    assert preferences() == {}
    assert status == 502
    assert patch.call_count == 1
    receipt = patch.call_args.kwargs["json"]
    assert receipt["components"][0]["components"][0]["custom_id"] == "jobbie:1:undo:work:data:601"


@pytest.mark.parametrize("wrong_receipt", [
    {"flags": 0}, {"author": {"id": "456"}}, {"channel_id": "567"}, {"id": None},
    {"components": []}, {"components": [{"components": [{"type": 2, "custom_id": "other-button"}]}]},
    {"components": [{"components": [{"type": 2, "disabled": True, "custom_id": "jobbie:1:undo:work:data:601"}]}]},
    ValueError("synthetic malformed JSON"),
])
def test_success_response_requires_the_actual_private_undo_receipt(feedback_callback, monkeypatch, wrong_receipt):
    from src import discord_feedback

    click, preferences = feedback_callback

    def discord(url, *, json, **kwargs):
        if isinstance(wrong_receipt, Exception):
            return Response(200, wrong_receipt)
        return Response(200, {**discord_receipt(json), **wrong_receipt})

    patch = Mock(side_effect=discord)
    monkeypatch.setattr(discord_feedback.requests, "patch", patch)

    status, _ = click("601", "jobbie:1:more:work:data")

    assert preferences() == {}
    assert status == 502
    assert patch.call_count == 1


@pytest.mark.parametrize("response", [200, 204, 302, 404, 429, None])
def test_preference_requires_discord_to_publish_undo(feedback_callback, monkeypatch, response):
    from src import discord_feedback

    click, preferences = feedback_callback
    sleep = Mock()
    monkeypatch.setattr(discord_feedback.time, "sleep", sleep)

    def discord(url, *, json, allow_redirects, **kwargs):
        assert url == "https://discord.com/api/v10/webhooks/123/receipt-601/messages/@original"
        assert allow_redirects is False
        assert json["components"][0]["components"][0]["custom_id"] == "jobbie:1:undo:work:data:601"
        assert preferences() == ({("work", "data"): "more"} if json["content"].startswith("Saved") else {})
        if response is None:
            raise discord_feedback.requests.Timeout("synthetic timeout")
        return Response(response, discord_receipt(json))

    patch = Mock(side_effect=discord)
    monkeypatch.setattr(discord_feedback.requests, "patch", patch)

    status, _ = click("601", "jobbie:1:more:work:data")

    assert preferences() == ({("work", "data"): "more"} if response == 200 else {})
    assert status == (200 if response == 200 else 502)
    assert patch.call_count == {200: 2, 404: 4}.get(response, 1)
    assert sleep.call_count == (3 if response == 404 else 0)


@pytest.mark.parametrize("token", [None, "a/b", "a" * 513])
def test_invalid_interaction_token_cannot_edit_or_write(feedback_callback, monkeypatch, token):
    from src import discord_feedback

    click, preferences = feedback_callback
    patch = Mock()
    monkeypatch.setattr(discord_feedback.requests, "patch", patch)

    assert click("601", "jobbie:1:more:work:data", token=token)[0] == 400
    assert preferences() == {}
    patch.assert_not_called()


@pytest.mark.parametrize("undo_response", [Response(500), Response(200), Response(200, discord_receipt({"content": ""}))])
def test_undo_leaves_preference_when_discord_cannot_confirm_request(feedback_callback, monkeypatch, undo_response):
    from src import discord_feedback

    click, preferences = feedback_callback
    choice_responses = iter([404, 200, 200])

    def discord(url, *, json, **kwargs):
        if "receipt-602" in url:
            return undo_response
        return Response(next(choice_responses), discord_receipt(json))

    patch = Mock(side_effect=discord)
    monkeypatch.setattr(discord_feedback.requests, "patch", patch)
    monkeypatch.setattr(discord_feedback.time, "sleep", Mock())

    assert click("601", "jobbie:1:more:work:data")[0] == 200
    assert click("602", "jobbie:1:undo:work:data:601", private=True)[0] == 502
    assert preferences() == {("work", "data"): "more"}
    assert patch.call_args.kwargs["json"]["content"].startswith("Undo requested")


@pytest.mark.parametrize("lost_write_reply", [False, True])
def test_failed_final_reply_keeps_undo_after_write(feedback_callback, monkeypatch, lost_write_reply):
    from src import discord_feedback

    click, preferences = feedback_callback
    choice = discord_feedback.FeedbackStore.choose

    def choose(store, *args):
        assert choice(store, *args)
        raise OSError("synthetic commit response lost")

    if lost_write_reply:
        monkeypatch.setattr(discord_feedback.FeedbackStore, "choose", choose)
    visible, failed = {}, []

    def patch(url, *, json, **kwargs):
        if "receipt-601" in url and url in visible:
            failed.append(json)
            return Response(404)
        visible[url] = json
        return Response(200, discord_receipt(json))

    monkeypatch.setattr(discord_feedback.requests, "patch", patch)

    assert click("601", "jobbie:1:more:work:data")[0] == 200
    assert preferences() == {("work", "data"): "more"}
    receipt, = visible.values()
    assert len(failed) == 1
    assert failed[0]["components"] == receipt["components"]
    assert failed[0]["content"].startswith("Jobbie couldn't confirm" if lost_write_reply else "Saved")
    undo_id = receipt["components"][0]["components"][0]["custom_id"]
    assert click("602", undo_id, private=True)[0] == 200
    assert preferences() == {}


@pytest.mark.parametrize("other_id", [None, "601", "603"])
def test_early_undo_cancels_only_its_pending_choice(feedback_callback, monkeypatch, other_id):
    from src import discord_feedback

    click, preferences = feedback_callback
    label = ("work", "data")
    replies = {}

    def patch(url, *, json, **kwargs):
        first_patch = url not in replies
        replies[url] = json
        if first_patch and "receipt-602" in url:
            assert preferences() == {label: "less"}
            undo_id = json["components"][0]["components"][0]["custom_id"]
            assert click("604", undo_id, private=True)[0] == 200
            assert preferences() == {label: "less"}
            if other_id:
                assert click(other_id, "jobbie:1:more:work:data")[0] == 200
        return Response(200, discord_receipt(json))

    monkeypatch.setattr(discord_feedback.requests, "patch", patch)

    assert click("600", "jobbie:1:less:work:data")[0] == 200
    assert click("602", "jobbie:1:more:work:data")[0] == 200
    assert preferences() == {label: "more" if other_id else "less"}
    cancelled = next(reply for url, reply in replies.items() if "receipt-602" in url)
    assert "Saved" not in cancelled["content"]
    if other_id:
        assert click("605", f"jobbie:1:undo:work:data:{other_id}", private=True)[0] == 200
        assert preferences() == {label: "less"}


def test_undo_for_saved_choice_preserves_a_pending_newer_choice(feedback_callback, monkeypatch):
    from src import discord_feedback

    click, preferences = feedback_callback

    def patch(url, *, json, **kwargs):
        if "receipt-602" in url and json["content"].startswith("Requested"):
            assert preferences() == {("work", "data"): "more"}
            assert click("603", "jobbie:1:undo:work:data:601", private=True)[0] == 200
            assert preferences() == {}
        return Response(200, discord_receipt(json))

    monkeypatch.setattr(discord_feedback.requests, "patch", patch)

    assert click("601", "jobbie:1:more:work:data")[0] == 200
    assert click("602", "jobbie:1:less:work:data")[0] == 200
    assert preferences() == {("work", "data"): "less"}
    assert click("601", "jobbie:1:more:work:data")[0] == 200
    assert preferences() == {("work", "data"): "less"}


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
            assert url.startswith("https://discord.com/api/v10/webhooks/123/synthetic-interaction")
            assert url.endswith("/messages/@original")
            replies.append(json)
            return Response(200, discord_receipt(json))
        assert url == "https://discord.com/api/v10/channels/234/messages/501"
        assert "components" not in json
        return Response(200, {"id": "501", "channel_id": "234", "author": {"id": "123"}})

    monkeypatch.setattr(notifier.requests, "post", deliver)
    monkeypatch.setattr(notifier.requests, "patch", patch)

    def scan(expected_preferences=None):
        assert main.do_run(args, database=store, screening=gate) == 0
        if expected_preferences is not None:
            heartbeat = store.load()[0]["last_heartbeat"]
            assert heartbeat["discord_preferences_loaded"] == expected_preferences
        return {item["embeds"][0]["url"].rsplit("/", 1)[1] for item in calls}

    assert scan(0) == {"a"}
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
                 "member": {"user": {"id": user}}, "message": message, "token": f"synthetic-interaction-{interaction_id}",
                 "data": {"component_type": 2, "custom_id": button["custom_id"]}}
        prior = len(replies)
        status, _ = send_interaction(feedback, key, event, **request)
        return status, replies[-1] if len(replies) > prior else None

    def missing(user="345", channel="234", **request):
        event = {"id": "900", "type": 2, "application_id": "123", "channel": {"id": channel},
                 "member": {"user": {"id": user}}, "token": "synthetic-interaction",
                 "data": {"type": 1, "name": "what-did-i-miss"}}
        return send_interaction(feedback, key, event, **request)

    def undo(saved, interaction_id):
        components = saved["components"]
        button = components[0]["components"][0]
        assert button["label"] == "Undo"
        message = {"id": "800", "flags": 64, "author": {"id": "123"}, "components": components}
        return click(button, interaction_id, message=message)[1]["content"]

    assert send_interaction(feedback, key, {"type": 1}) == (200, {"type": 1})
    assert click(more, "601", tampered=True)[0] == 401
    assert click(more, "601", timestamp="100")[0] == 401
    assert missing(tampered=True)[0] == 401
    assert not replies
    assert click(more, "601", user="456")[1]["content"] == "This feedback button is unavailable."
    assert click(more, "601", channel="456")[1]["content"] == "This feedback button is unavailable."
    assert missing(user="456")[0] == 200
    assert replies[-1]["content"] == "This command is unavailable."
    assert missing(channel="456")[0] == 200
    assert replies[-1]["content"] == "This command is unavailable."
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
    assert missing() == (200, {"ok": True})
    assert [embed["url"] for embed in replies[-1]["embeds"]] == ["https://example.com/job/promotable"]
    explanation = replies[-1]["embeds"][0]["description"].casefold()
    assert "profile match" in explanation and "python" in explanation and "postgresql" in explanation
    assert "private test skill" not in str(replies).casefold()
    assert replies[-1]["allowed_mentions"] == {"parse": []}

    private_rows = replies[-1]["components"]
    missed_more, missed_employer = private_rows[0]["components"]
    assert [missed_more["label"], missed_employer["label"]] == ["More software engineering", "More from Other"]
    private_message = {"id": "901", "flags": 64, "author": {"id": "123"}, "components": private_rows}
    assert "unavailable" in click(missed_more, "598", user="456", message=private_message)[1]["content"]
    assert "unavailable" in click(missed_more, "598", message={**private_message, "flags": 0})[1]["content"]
    _, saved_employer = click(missed_employer, "599", message=private_message)
    assert undo(saved_employer, "600") == "Preference undone."

    # The callback can save during the scanner lease. A positive signal can
    # change the selected set even when there was no earlier negative signal.
    store.acquire()
    status, saved = click(missed_more, "601", message=private_message)
    store.release()
    assert status == 200 and saved["content"] == "Saved · more software engineering."
    assert click(missed_more, "601", message=private_message)[1] == saved
    assert "already" in click(more, "602")[1]["content"].lower()
    assert scan(1) == {"a", "promotable"}
    assert undo(saved, "603") == "Preference undone."
    jobs.append(opening("after-positive-undo", "Other"))
    assert scan(0) == {"a", "promotable"}

    # A less signal withholds a future borderline alert. Strong fits of the
    # same type still alert, and the independent company signal can offset it.
    _, saved_less = click(less, "604")
    jobs.extend([
        opening("held", "Acme"), opening("strong", "Acme", fit="Strong"),
        opening("second", "Other"), opening("third", "Other"), opening("fourth", "Other"),
    ])
    assert scan() == {"a", "promotable", "strong"}
    assert missing() == (200, {"ok": True})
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
    assert scan(2) == {"a", "promotable", "strong", "held", "company-offset"}
    assert len(calls) == 5

    from src import discord_feedback
    with monkeypatch.context() as clock:
        future = Mock(wraps=datetime)
        future.now.return_value = datetime.now(timezone.utc) + timedelta(days=1)
        clock.setattr(discord_feedback, "datetime", future)
        assert missing() == (200, {"ok": True})
        assert not replies[-1]["embeds"]

    jobs[:] = [job for job in jobs if job.company == "Acme"]
    scan()
    assert missing() == (200, {"ok": True})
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
