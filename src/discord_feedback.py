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
from datetime import datetime, timezone
from types import SimpleNamespace

import requests

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from src.adapters.public_board import public_https_url
from src.eligibility import classify_eligibility
from src.freshness import assess_freshness
from src.job_identity import canonical_job_url
from src.storage import record_review_job

logger = logging.getLogger(__name__)
API = "https://discord.com/api/v10"
_PREFIX = "jobbie:1:"
_MISSED_COMMAND = "what-did-i-miss"
_SOFT_MISS = "discord_soft_miss"
# Veto explicit contradictions when extending alert selection. The validated
# screen still owns profile-specific and other semantic eligibility decisions.
_HARD_CONFLICTS = {
    "INTERNSHIP_ROLE", "CO_OP_ROLE", "PART_TIME_ROLE", "CONTRACT_ROLE",
    "EXPERIENCE_EXCEEDS_RANGE", "PHD_REQUIRED", "MASTERS_REQUIRED",
    "US_CITIZEN_REQUIRED", "SECURITY_CLEARANCE_REQUIRED", "NON_US_ONLY", "GRADUATION_OUTSIDE_WINDOW",
}
_WORK_TYPES = {
    "forward-deployed": ("forward-deployed engineering", r"\b(?:forward deployed|fde)\b"),
    "ai-engineering": ("AI engineering", r"\b(?:applied ai|ai engineer(?:ing)?|ml engineer|machine learning|(?:llm|rag|agent) engineer)\b"),
    "solutions": ("implementation engineering", r"\bimplementation engineer(?:ing)?\b"),
    "sales-engineering": ("sales engineering", r"\b(?:sales|pre ?sales) engineer(?:ing)?\b"),
    "product-management": ("product management", r"\b(?:product manage(?:r|ment)|apm)\b"),
    "product-engineering": ("product engineering", r"\bproduct engineer(?:ing)?\b"),
    "full-stack": ("full-stack engineering", r"\bfull ?stack\b"),
    "security": ("security engineering", r"\bsecurity engineer(?:ing)?\b"),
    "data": ("data engineering", r"\bdata engineer(?:ing)?\b"),
    "software": ("software engineering", r"\b(?:software (?:development )?(?:engineer(?:ing)?|developer)|swe|sde|(?:back|front) ?end engineer)\b"),
}


def _snowflake(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


def _work_type(job):
    title = " ".join(re.findall(r"[a-z0-9]+", job.title.casefold()))
    if re.search(r"\bsolutions? (?:engineer(?:ing)?|architect)\b", title):
        duties = " ".join(re.findall(r"[a-z0-9]+", (job.raw_text or "").casefold()))
        selling = re.search(r"\b(?:sales quota|quota carrying|carry a quota|pre ?sales|sales pipeline)\b", duties)
        implementing = re.search(
            r"\b(?:post sales|technical implementation|implement customer integrations|"
            r"production deployments?|deploy to production)\b", duties,
        )
        if bool(selling) == bool(implementing):
            return None
        return "sales-engineering" if selling else "solutions"
    matches = [kind for kind, (_, pattern) in _WORK_TYPES.items() if re.search(pattern, title)]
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


def _preference_buttons(company, work, *, near_miss=False):
    more = "miss-more" if near_miss else "more"
    buttons = []
    if work in _WORK_TYPES:
        label = _WORK_TYPES[work][0]
        buttons.append(_button(f"{more}:work:{work}", f"More {label}", "👍"))
        if not near_miss:
            buttons.append(_button(f"less:work:{work}", f"Less {label}", "👎"))
    employer = " ".join(company.split())
    if len(employer) > 34:
        employer = employer[:33].rstrip() + "…"
    buttons.append(_button(f"{more}:employer:{_employer_key(company)}", f"More from {employer}", "⭐"))
    return buttons


def alert_components(job):
    return [{"type": 1, "components": _preference_buttons(job.company, _work_type(job))}]


@dataclass(frozen=True)
class AlertPreferences:
    directions: dict

    def with_target_roles(self, owner_actions=None):
        defaults = {("work", "forward-deployed"): "more", ("work", "ai-engineering"): "more"}
        signals = {}
        for action in (owner_actions or {}).values():
            signal = action.get("fit_feedback", {})
            company = action.get("opportunity", {}).get("company")
            work, verdict = signal.get("work"), signal.get("verdict")
            if company and work in _WORK_TYPES and verdict in {"apply", "pass"}:
                signals.setdefault(work, {}).setdefault(_employer_key(company), set()).add(verdict)
        for work, employers in signals.items():
            positive = sum(votes == {"apply"} for votes in employers.values())
            negative = sum(votes == {"pass"} for votes in employers.values())
            if abs(positive - negative) >= 2:
                defaults[("work", work)] = "more" if positive > negative else "less"
        return AlertPreferences({**defaults, **self.directions})

    def adjust(self, job, decision, profile, *, preference=None):
        """Return the alert decision and evidence for an eligible soft-fit miss."""
        baseline = decision.route == "alert"
        if (not decision.hard_eligible or decision.profile_fit != "weak"
                or job.description_complete is not True
                or (not baseline and decision.role_category != "priority")):
            return baseline, None
        # A weak fit needs corroboration in the posting before preferences
        # can change the decision. Never infer a partial match from its title.
        skills = _posting_skills(job.raw_text, profile.get("skills", ()))
        if len(skills) < 2 or _hard_conflict(job):
            return baseline, None
        work = _work_type(job)
        work_weight = {"more": 1, "less": -1}.get(self.directions.get(("work", work)), 0)
        employer_weight = int(self.directions.get(("employer", _employer_key(job.company))) == "more")
        score = {"prefer": 1, "avoid": -1}.get(preference, work_weight + employer_weight)
        if score > 0 or (baseline and score >= 0):
            return True, None
        if baseline and preference == "avoid":
            reason = "This job matches a saved preference to see fewer roles like it."
        elif baseline:
            reason = f"You asked to see less {_WORK_TYPES[work][0]}."
        else:
            reason = "Screening found a weak overall profile match."
        return False, {"reason": reason, "skills": skills}


def _posting_skills(text, skills):
    if isinstance(skills, str):
        skills = re.split(r"[,;\n]", skills)
    matched = {}
    spans = []
    for skill in skills:
        skill = " ".join(skill.split())
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .+#/-]{1,39}", skill):
            continue
        match = re.search(r"(?<![\w+#])" + re.escape(skill) + r"(?![\w+#])", text, re.IGNORECASE)
        if match and skill.casefold() not in matched and not any(
            match.start() < end and match.end() > start for start, end in spans
        ):
            matched[skill.casefold()] = match.group()
            spans.append(match.span())
            if len(matched) == 3:
                break
    return list(matched.values())


def _hard_conflict(job):
    if _HARD_CONFLICTS.intersection(classify_eligibility(job).reasons):
        return True
    # Without verified company maturity and upside, a disclosed below-target
    # range cannot support a feedback-only promotion or suggestion.
    annual_usd = [pay for pay in job.compensation if pay.currency == "USD" and pay.interval == "1 YEAR"]
    return bool(annual_usd) and all(pay.maximum is not None and pay.maximum < 100_000 for pay in annual_usd)


def retain_soft_miss(state, job, miss, source, now):
    record_review_job(state, job, [miss["reason"]], now)
    state["review_queue"][job.id][_SOFT_MISS] = {**miss, "source": source, "work_type": _work_type(job)}


def _missed_results(state, now):
    from src.notifier import _safe_text

    sources = state.get("freshness_evidence", {}).get("sources", {})
    blocked = {canonical_job_url(url) for key in ("alerted_urls", "delivery_attempts") for url in state.get(key, {})}
    source_urls = {}
    candidates = []
    for job_id, job in state.get("review_queue", {}).items():
        miss = job.get(_SOFT_MISS)
        company = state.get("companies", {}).get(job.get("company"), {})
        action = state.get("owner_actions", {}).get(job_id, {})
        if (not miss or job.get("reasons") != [miss["reason"]] or company.get("last_error")
                or action.get("skipped") or action.get("submission_recorded_at")):
            continue
        url = public_https_url(job.get("url"))
        canonical = canonical_job_url(url)
        if not canonical or canonical in blocked:
            continue
        source = miss["source"]
        if source not in source_urls:
            source_urls[source] = set(sources.get(source, {}).get("urls", ()))
        if canonical not in source_urls[source] or not assess_freshness(state, SimpleNamespace(url=url), now).fresh:
            continue
        title = f'{_safe_text(job["title"], 160)} · {_safe_text(job["company"], 80)}'
        skills = ", ".join(_safe_text(skill, 44) for skill in miss["skills"])
        description = f'{miss["reason"]} The posting mentions skills in your profile, including {skills}.'
        candidates.append((job["network_priority"], job["last_seen"], canonical,
                           {"title": title, "url": url, "description": description}, job["company"], miss.get("work_type")))
    embeds = []
    rows, offered = [], set()
    for _, _, canonical, embed, employer, work in sorted(candidates, key=lambda row: row[:3], reverse=True):
        if canonical in blocked:
            continue
        embeds.append(embed)
        buttons = [b for b in _preference_buttons(employer, work, near_miss=True) if b["custom_id"] not in offered]
        if buttons:
            rows.append({"type": 1, "components": buttons})
            offered.update(b["custom_id"] for b in buttons)
        blocked.add(canonical)
        if len(embeds) == 3:
            break
    return embeds, rows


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
            SELECT ?, ?, ?, NULL, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM jobbie_discord_preferences WHERE scope = 'cancelled' AND target = ?
            )
            ON CONFLICT(scope, target) DO UPDATE SET
                previous = CASE WHEN direction IS NOT excluded.direction THEN direction ELSE previous END,
                signal_id = CASE WHEN direction IS NOT excluded.direction THEN excluded.signal_id ELSE signal_id END,
                direction = excluded.direction,
                last_interaction_id = excluded.last_interaction_id
            WHERE last_interaction_id < excluded.last_interaction_id
            RETURNING signal_id
        """, (scope, target, direction, interaction_id, choice, interaction_id)).fetchone()
        if row is None:
            row = self.db.execute(
                "SELECT signal_id FROM jobbie_discord_preferences WHERE scope=? AND target=?", (scope, target)
            ).fetchone()
        return row == (interaction_id,)

    def undo(self, scope, target, signal_id, interaction_id):
        # INVARIANT: Undo fences the exact choice and keeps the ordering watermark for other choices. tests/test_discord_feedback.py
        row = self.db.execute("""
            WITH undo(scope, target, signal_id, choice_order, undo_order) AS (VALUES (?, ?, ?, ?, ?))
            INSERT INTO jobbie_discord_preferences
                (scope, target, direction, previous, signal_id, last_interaction_id)
            SELECT undo.scope, undo.target, NULL, NULL, NULL, current.last_interaction_id
            FROM undo JOIN jobbie_discord_preferences AS current USING (scope, target)
            WHERE current.signal_id = undo.signal_id AND current.last_interaction_id < undo.undo_order
            UNION ALL
            SELECT 'cancelled', signal_id, NULL, NULL, NULL, undo_order FROM undo
            WHERE NOT EXISTS (
                SELECT 1 FROM jobbie_discord_preferences AS current
                WHERE current.scope = undo.scope AND current.target = undo.target
                    AND current.last_interaction_id >= undo.choice_order
            )
            ON CONFLICT(scope, target) DO UPDATE SET direction = previous, previous = NULL,
                signal_id = NULL
            WHERE jobbie_discord_preferences.scope <> 'cancelled'
            RETURNING scope
        """, (scope, target, signal_id, signal_id.zfill(20), interaction_id.zfill(20))).fetchone()
        return row is not None


def load_alert_preferences(db):
    try:
        store = FeedbackStore(db)
        store.prepare()
        return store.preferences()
    except Exception as error:
        logger.warning("Discord feedback unavailable (%s)", type(error).__name__)
        return None


def _object(value):
    return value if isinstance(value, dict) else {}


def _edit_reply(config, token, content, components=(), embeds=(), *, pending_ack=False, confirm_receipt=False):
    url = f"{API}/webhooks/{config.application_id}/{token}/messages/@original"
    data = {"content": content, "components": list(components), "embeds": list(embeds),
            "allowed_mentions": {"parse": []}}
    # INVARIANT: Retry a 404 only for the first edit, while Discord may still be registering the ACK. tests/test_discord_feedback.py
    for delay in (0, 0.1, 0.2, 0.4) if pending_ack else (0,):
        if delay:
            time.sleep(delay)
        try:
            response = requests.patch(url, timeout=3, allow_redirects=False, json=data)
        except requests.RequestException as error:
            logger.warning("Discord interaction reply unconfirmed (%s)", type(error).__name__)
            return False
        if response.status_code == 200:
            if not confirm_receipt or _confirmed_receipt(config, response, data):
                return True
            logger.warning("Discord interaction reply did not confirm the private receipt")
            return False
        if response.status_code != 404:
            break
    logger.warning("Discord interaction reply returned HTTP %s", response.status_code)
    return False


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
        if isinstance(buttons, list) and any(
            button.get("type") == 2 and button.get("custom_id") == custom_id and not button.get("disabled")
            for button in map(_object, buttons)
        ):
            return True
    return False


def _confirmed_receipt(config, response, expected):
    try:
        message = _object(response.json())
    except (ValueError, RecursionError):
        return False
    flags = message.get("flags")
    return (config.owns_message(message) and message.get("channel_id") == config.channel_id
            and type(flags) is int and bool(flags & 64) and message.get("content") == expected["content"]
            and all(_contains_button(message, button["custom_id"])
                    for row in expected["components"] for button in row["components"]))


def _is_owner(payload, config):
    user = _object(_object(payload.get("member")).get("user") or payload.get("user"))
    channel = payload.get("channel_id") or _object(payload.get("channel")).get("id")
    return (user.get("id") == config.owner_id and channel == config.channel_id
            and payload.get("application_id") == config.application_id and _snowflake(payload.get("id")))


def _action(payload, config):
    data = _object(payload.get("data"))
    message = payload.get("message")
    custom_id = data.get("custom_id")
    if (payload.get("type") != 3 or data.get("component_type") != 2 or not _is_owner(payload, config)
            or not config.owns_message(message)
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
    if action == "miss-more" and flags & 64 and not tail:
        return "more", scope, target, None
    if (action == "undo" and flags & 64 and len(tail) == 1 and _snowflake(tail[0])
            and int(tail[0]) < int(payload["id"])):
        return action, scope, target, tail[0]
    if not tail and not flags & 64 and (action == "more" or (action == "less" and scope == "work")):
        return action, scope, target, None
    return None


def _finish_feedback(config, token, connect, payload):
    signal = _action(payload, config)
    if signal is None:
        return _edit_reply(config, token, "This feedback button is unavailable.", pending_ack=True)
    action, scope, target, prior = signal
    interaction_id = payload["id"]
    components = []
    if action == "undo":
        pending = "Undo requested. You can use Undo on the original receipt again if needed."
    else:
        label = "more from this employer" if scope == "employer" else f"{action} {_WORK_TYPES[target][0]}"
        undo = _button(f"undo:{scope}:{target}:{interaction_id}", "Undo", "↩️")
        components = [{"type": 1, "components": [undo]}]
        pending = f"Requested · {label}. Use Undo to cancel this choice."
    if not _edit_reply(config, token, pending, components, pending_ack=True, confirm_receipt=True):
        return False
    try:
        with closing(connect()) as db:
            store = FeedbackStore(db)
            if action == "undo":
                changed = store.undo(scope, target, prior, interaction_id)
            else:
                changed = store.choose(scope, target, action, interaction_id)
    except Exception as error:
        logger.warning("Discord feedback persistence unconfirmed (%s)", type(error).__name__)
        content = ("Jobbie couldn't confirm Undo. You can use Undo on the original receipt again."
                   if action == "undo" else "Jobbie couldn't confirm the save. Use Undo to cancel this choice.")
    else:
        if action == "undo":
            content = "Preference undone." if changed else "This choice is already undone or has changed."
        elif changed:
            content = f"Saved · {label}."
        else:
            content = "This preference is already saved or has changed."
            components = []
    _edit_reply(config, token, content, components)
    return True


def _finish_missed_command(config, token, connect, load_snapshot, payload):
    data = _object(payload.get("data"))
    if (data.get("type") != 1 or data.get("name") != _MISSED_COMMAND
            or data.get("options") or not _is_owner(payload, config)):
        return _edit_reply(config, token, "This command is unavailable.", pending_ack=True)
    try:
        with closing(connect()) as db:
            state = load_snapshot(db)
        embeds, components = _missed_results(state, datetime.now(timezone.utc))
        content = "What did I miss?" if embeds else "No recent eligible near matches."
    except Exception as error:
        logger.warning("Discord missed opportunities unavailable (%s)", type(error).__name__)
        content, embeds, components = "Jobbie couldn't load recent near matches. Try again shortly.", [], []
    return _edit_reply(config, token, content, components, embeds, pending_ack=True)


def _handle_interaction(config, connect, load_snapshot, payload):
    kind = payload.get("type")
    if kind == 1 and payload.get("application_id", config.application_id) == config.application_id:
        return 200, {"type": 1}
    token = payload.get("token")
    if (kind not in (2, 3) or payload.get("application_id") != config.application_id
            or not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,512}", token)):
        return 400, {"error": "Invalid interaction"}
    if kind == 2:
        replied = _finish_missed_command(config, token, connect, load_snapshot, payload)
    else:
        replied = _finish_feedback(config, token, connect, payload)
    return (200, {"ok": True}) if replied else (502, {"error": "Discord reply unconfirmed"})


def discord_feedback_app(config, connect, load_snapshot):
    """Receive signed interactions after the Worker defers Discord's reply."""
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                event = await receive()
                await send({"type": event["type"] + ".complete"})
                if event["type"] == "lifespan.shutdown":
                    return
        if scope["type"] != "http":
            return

        if scope["method"] != "PUT":
            status, response = 405, {"error": "Worker relay PUT required"}
        elif config is None:
            status, response = 503, {"error": "Feedback unavailable"}
        else:
            body = bytearray()
            while True:
                event = await receive()
                if event["type"] == "http.disconnect":
                    return
                body.extend(event.get("body", b""))
                if len(body) > 65_536:
                    status, response = 413, {"error": "Interaction too large"}
                    break
                if event.get("more_body"):
                    continue
                try:
                    payload = _verified_payload(config, dict(scope["headers"]), bytes(body))
                except (UnicodeError, ValueError, RecursionError):
                    status, response = 400, {"error": "Invalid interaction"}
                    break
                if payload is None:
                    status, response = 401, {"error": "Invalid signature"}
                else:
                    status, response = await asyncio.to_thread(_handle_interaction, config, connect, load_snapshot, payload)
                break
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(response).encode()})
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


def main(argv=None):
    """Register only the guild-scoped slash command during explicit setup."""
    from argparse import ArgumentParser

    parser = ArgumentParser()
    parser.add_argument("--register-missed-command", metavar="GUILD_ID", required=True)
    guild = parser.parse_args(argv).register_missed_command
    app = os.getenv("DISCORD_APPLICATION_ID", "").strip()
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not (_snowflake(app) and _snowflake(guild) and re.fullmatch(r"[A-Za-z0-9._-]+", token)):
        parser.error("Supply a Discord guild ID, application ID, and configured bot token.")
    url = f"{API}/applications/{app}/guilds/{guild}/commands"
    command = {"name": _MISSED_COMMAND, "type": 1, "description": "See up to three recent eligible near matches."}
    try:
        response = requests.post(url, headers={"Authorization": f"Bot {token}"},
                                 json=command, timeout=10, allow_redirects=False)
    except requests.RequestException:
        parser.exit(1, "Discord command registration could not be confirmed.\n")
    if response.status_code not in {200, 201}:
        parser.exit(1, f"Discord command registration returned HTTP {response.status_code}.\n")
    print(f"Registered /{_MISSED_COMMAND}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
