"""Explicit private feedback from Jobbie's own Discord alert buttons."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from contextlib import closing
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

logger = logging.getLogger(__name__)
API = "https://discord.com/api/v10"
_PREFIX = "jobbie:1:"
_WORK_TYPES = {
    "forward-deployed": ("forward-deployed engineering", r"\b(?:forward deployed|fde)\b"),
    "ai-engineering": ("AI engineering", r"\b(?:applied ai|ai engineer(?:ing)?|ml engineer|machine learning|(?:llm|rag|agent) engineer)\b"),
    "solutions": ("solutions engineering", r"\b(?:solutions|implementation) engineer(?:ing)?\b"),
    "product-management": ("product management", r"\b(?:product manage(?:r|ment)|apm)\b"),
    "product-engineering": ("product engineering", r"\bproduct engineer(?:ing)?\b"),
    "full-stack": ("full-stack engineering", r"\bfull ?stack\b"),
    "security": ("security engineering", r"\bsecurity engineer(?:ing)?\b"),
    "data": ("data engineering", r"\bdata engineer(?:ing)?\b"),
    "software": ("software engineering", r"\b(?:software (?:development )?(?:engineer(?:ing)?|developer)|swe|sde|(?:back|front) ?end engineer)\b"),
}


def _snowflake(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


def _work_type(title):
    clean = " ".join(re.findall(r"[a-z0-9]+", title.casefold()))
    matches = [kind for kind, (_, pattern) in _WORK_TYPES.items() if re.search(pattern, clean)]
    specific = [kind for kind in matches if kind != "software"]
    if len(specific) == 1:
        return specific[0]
    return "software" if matches == ["software"] else None


def _employer_key(company):
    return hashlib.sha256(" ".join(company.casefold().split()).encode()).hexdigest()[:32]


@dataclass(frozen=True)
class FeedbackConfig:
    application_id: str
    channel_id: str
    owner_id: str
    public_key: Ed25519PublicKey
    token: str = field(repr=False)

    @classmethod
    def from_environment(cls, *, endpoint=False):
        if not endpoint and os.getenv("JOBBIE_DISCORD_FEEDBACK_READY") != "true":
            return None
        app, channel, owner = (os.getenv(name, "").strip() for name in (
            "DISCORD_APPLICATION_ID", "DISCORD_ALERT_CHANNEL_ID", "DISCORD_OWNER_ID"))
        key = os.getenv("DISCORD_PUBLIC_KEY", "").strip()
        token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
        if (not all(_snowflake(value) for value in (app, channel, owner))
                or not re.fullmatch(r"[a-fA-F0-9]{64}", key)
                or (not endpoint and not re.fullmatch(r"[A-Za-z0-9._-]+", token))):
            return None
        return cls(app, channel, owner, Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)), token)

    @property
    def message_url(self):
        return f"{API}/channels/{self.channel_id}/messages"

    def owns_message(self, message):
        return (isinstance(message, dict) and isinstance(message.get("author"), dict)
                and message["author"].get("id") == self.application_id and _snowflake(message.get("id")))


def _button(action, label, emoji):
    return {"type": 2, "style": 2, "custom_id": _PREFIX + action, "label": label, "emoji": {"name": emoji}}


def alert_components(job):
    work = _work_type(job.title)
    buttons = []
    if work:
        label = _WORK_TYPES[work][0]
        buttons.extend((_button(f"more:work:{work}", f"More {label}", "👍"),
                        _button(f"less:work:{work}", f"Less {label}", "👎")))
    buttons.append(_button(f"more:employer:{_employer_key(job.company)}", "More from this employer", "🏢"))
    return [{"type": 1, "components": buttons}]


@dataclass(frozen=True)
class AlertPreferences:
    directions: dict

    def priority(self, job):
        return self.directions.get(("employer", _employer_key(job.company))) == "more" or (
            self.directions.get(("work", _work_type(job.title))) == "more")

    def suppresses(self, job):
        return not self.priority(job) and self.directions.get(("work", _work_type(job.title))) == "less"


class FeedbackStore:
    """Independent rows in the private ledger, writable during a scan's lease."""

    def __init__(self, db):
        self.db = db

    def prepare(self):
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS jobbie_discord_preferences (
                scope TEXT NOT NULL,
                target TEXT NOT NULL,
                direction TEXT CHECK (direction IN ('more', 'less')),
                previous TEXT CHECK (previous IN ('more', 'less')),
                signal_id TEXT,
                last_interaction_id TEXT NOT NULL,
                PRIMARY KEY (scope, target)
            )
        """)

    def preferences(self):
        rows = self.db.execute(
            "SELECT scope, target, direction FROM jobbie_discord_preferences WHERE direction IS NOT NULL"
        ).fetchall()
        return AlertPreferences({(scope, target): direction for scope, target, direction in rows})

    def choose(self, scope, target, direction, interaction_id):
        # Padded snowflakes sort by Discord's event order, including on replay.
        choice = interaction_id.zfill(20)
        row = self.db.execute("""
            INSERT INTO jobbie_discord_preferences
                (scope, target, direction, previous, signal_id, last_interaction_id)
            VALUES (?, ?, ?, NULL, ?, ?)
            ON CONFLICT(scope, target) DO UPDATE SET
                previous = CASE WHEN direction IS NOT excluded.direction THEN direction ELSE previous END,
                signal_id = CASE WHEN direction IS NOT excluded.direction THEN excluded.signal_id ELSE signal_id END,
                direction = excluded.direction,
                last_interaction_id = excluded.last_interaction_id
            WHERE last_interaction_id < excluded.last_interaction_id
            RETURNING signal_id
        """, (scope, target, direction, interaction_id, choice)).fetchone()
        if row is None:
            row = self.db.execute(
                "SELECT signal_id FROM jobbie_discord_preferences WHERE scope=? AND target=?", (scope, target)
            ).fetchone()
        return row == (interaction_id,)

    def undo(self, scope, target, signal_id, interaction_id):
        row = self.db.execute("""
            UPDATE jobbie_discord_preferences
            SET direction = previous, previous = NULL, signal_id = NULL, last_interaction_id = ?
            WHERE scope = ? AND target = ? AND signal_id = ? AND last_interaction_id < ?
            RETURNING scope
        """, (interaction_id.zfill(20), scope, target, signal_id, interaction_id.zfill(20))).fetchone()
        return row == (scope,)


def load_alert_feedback(db):
    config = FeedbackConfig.from_environment()
    if config is None:
        return None, None
    try:
        store = FeedbackStore(db)
        store.prepare()
        return config, store.preferences()
    except Exception as error:
        logger.warning("Discord feedback unavailable (%s); using ordinary alert delivery", type(error).__name__)
        return None, None


def _object(value):
    return value if isinstance(value, dict) else {}


def _private(content, button=None):
    data = {"content": content, "flags": 64, "allowed_mentions": {"parse": []}}
    if button:
        data["components"] = [{"type": 1, "components": [button]}]
    return 200, {"type": 4, "data": data}


def _verified_payload(config, headers, body):
    timestamp = headers.get(b"x-signature-timestamp", b"")
    signature = headers.get(b"x-signature-ed25519", b"")
    if (not re.fullmatch(rb"[0-9]{1,12}", timestamp) or not re.fullmatch(rb"[a-fA-F0-9]{128}", signature)
            or abs(time.time() - int(timestamp)) > 300):
        return None
    try:
        config.public_key.verify(bytes.fromhex(signature.decode()), timestamp + body)
    except InvalidSignature:
        return None
    return _object(json.loads(body))


def _contains_button(message, custom_id):
    rows = message.get("components")
    if not isinstance(rows, list):
        return False
    for row in rows:
        buttons = _object(row).get("components")
        if isinstance(buttons, list) and any(_object(button).get("custom_id") == custom_id for button in buttons):
            return True
    return False


def _action(payload, config):
    data = _object(payload.get("data"))
    user = _object(_object(payload.get("member")).get("user") or payload.get("user"))
    message = payload.get("message")
    custom_id = data.get("custom_id")
    interaction_id = payload.get("id")
    if (payload.get("type") != 3 or data.get("component_type") != 2 or not _snowflake(interaction_id)
            or user.get("id") != config.owner_id or payload.get("channel_id") != config.channel_id
            or payload.get("application_id") != config.application_id or not config.owns_message(message)
            or not isinstance(custom_id, str) or not custom_id.startswith(_PREFIX)
            or not _contains_button(message, custom_id)):
        return None
    parts = custom_id.removeprefix(_PREFIX).split(":")
    if len(parts) not in (3, 4):
        return None
    action, scope, target, *tail = parts
    flags = message.get("flags", 0)
    if type(flags) is not int:
        return None
    if not ((scope == "work" and target in _WORK_TYPES)
            or (scope == "employer" and re.fullmatch(r"[a-f0-9]{32}", target))):
        return None
    if action == "undo" and flags & 64 and len(tail) == 1 and _snowflake(tail[0]):
        return action, scope, target, tail[0]
    if not tail and not flags & 64 and (action == "more" or (action == "less" and scope == "work")):
        return action, scope, target, None
    return None


def _handle_interaction(config, connect, headers, body):
    if config is None:
        return 503, {"error": "Feedback unavailable"}
    try:
        payload = _verified_payload(config, headers, body)
    except (UnicodeError, ValueError, RecursionError):
        return 400, {"error": "Invalid interaction"}
    if payload is None:
        return 401, {"error": "Invalid signature"}
    if payload.get("type") == 1 and payload.get("application_id", config.application_id) == config.application_id:
        return 200, {"type": 1}
    signal = _action(payload, config)
    if signal is None:
        return _private("This feedback button is unavailable.")
    action, scope, target, prior = signal
    interaction_id = payload["id"]
    try:
        with closing(connect()) as db:
            store = FeedbackStore(db)
            if action == "undo":
                changed = store.undo(scope, target, prior, interaction_id)
                return _private("Preference undone." if changed else "This choice is already undone or has changed.")
            if not store.choose(scope, target, action, interaction_id):
                return _private("This preference is already saved or has changed.")
    except Exception as error:
        logger.warning("Discord feedback persistence unconfirmed (%s)", type(error).__name__)
        return _private("Jobbie couldn't confirm that preference. Tap the original button to try again.")
    label = "more from this employer" if scope == "employer" else f"{action} {_WORK_TYPES[target][0]}"
    undo = _button(f"undo:{scope}:{target}:{interaction_id}", "Undo", "↩️")
    return _private(f"Saved · {label}.", undo)


def discord_feedback_app(config, connect):
    """ASGI entry point for Discord's HTTPS interaction endpoint."""
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                event = await receive()
                await send({"type": event["type"] + ".complete"})
                if event["type"] == "lifespan.shutdown":
                    return
        if scope["type"] != "http":
            return
        if scope["method"] != "POST":
            status, payload = 405, {"error": "POST required"}
        else:
            body = bytearray()
            while True:
                event = await receive()
                if event["type"] == "http.disconnect":
                    return
                body.extend(event.get("body", b""))
                if len(body) > 65_536:
                    status, payload = 413, {"error": "Interaction too large"}
                    break
                if not event.get("more_body"):
                    status, payload = await asyncio.to_thread(
                        _handle_interaction, config, connect, dict(scope["headers"]), bytes(body))
                    break
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(payload).encode()})

    return app


def open_feedback_ledger():
    # The scheduled scanner initializes the dedicated rows on its authoritative
    # ledger before posting buttons. The callback never creates a database.
    import libsql
    from src.turso_runtime import _validate_url

    url = os.getenv("TURSO_DATABASE_URL", "")
    _validate_url(url)
    token = os.getenv("TURSO_AUTH_TOKEN", "")
    if not token:
        raise ValueError("Turso credential required")
    return libsql.connect(database=url, auth_token=token, isolation_level=None)
