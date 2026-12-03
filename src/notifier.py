from __future__ import annotations
import re
import time
import threading
import logging
import math
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

from src.adapters.public_board import public_https_url
from src.models import Job

logger = logging.getLogger(__name__)


class DeliveryUncertain(Exception):
    """Discord may have accepted a request without returning an acknowledgement."""

class AlertRefreshUnavailable(Exception):
    """The original Discord message is no longer available via its receipt."""


ROLE_TYPE_EMOJI = {
    "internship": "🎓",
    "new-grad": "🆕",
    "entry-level": "📌",
    "unknown": "❓",
}

# Discord's hard limit on an embed title; a longer one is rejected with 400.
_DISCORD_TITLE_MAX = 256

_PT_FORMAT = "PT"
_UTC_FORMAT = "UTC"


def _fmt_ts(dt, zone_label: str) -> str:
    """"2026-05-06 1:05 PM PT" — 12-hour clock, no leading zero on the hour.

    The hour is built explicitly rather than with strftime("%-I"): that flag is
    a glibc/BSD extension, absent on Windows, and this formats user-facing text
    so a silent platform difference would be a real defect. "%I" is portable and
    zero-padded, so strip the pad; midnight formats as "12", which lstrip("0")
    would empty, hence the fallback.
    """
    hour = dt.strftime("%I").lstrip("0") or "12"
    return f"{dt.strftime('%Y-%m-%d')} {hour}:{dt.strftime('%M %p')} {zone_label}"


class TokenBucket:
    """Thread-safe token bucket: rate=4/sec, capacity=8."""

    def __init__(self, rate: float = 4.0, capacity: float = 8.0):
        self._rate = rate
        self._capacity = capacity
        self._tokens = capacity  # start full
        self._last_refill = time.monotonic()
        self._lock = threading.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_refill
        added = elapsed * self._rate
        self._tokens = min(self._capacity, self._tokens + added)
        self._last_refill = now

    def consume(self, tokens: float = 1.0) -> None:
        """Block until a token is available."""
        while True:
            with self._lock:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                # Calculate how long to wait for enough tokens
                deficit = tokens - self._tokens
                wait = deficit / self._rate
            time.sleep(wait)


def sanitize_discord_text(text: str, max_len: int = 1024) -> str:
    """Strip control characters, neutralize disallowed mentions, and truncate safely."""
    if not text:
        return ""
    zwsp = "\u200b"
    clean = re.sub(r"@everyone\b", f"@{zwsp}everyone", text)
    clean = re.sub(r"@here\b", f"@{zwsp}here", clean)
    clean = re.sub(r"<@&?(\d+)>", f"@{zwsp}[\\g<1>]", clean)
    clean = re.sub(r"<@!?(\d+)>", f"@{zwsp}[\\g<1>]", clean)
    # Strip non-printable control chars except \n and \t
    clean = "".join(c for c in clean if c in ("\n", "\t") or (ord(c) >= 32 and ord(c) != 127))
    if len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + "…"
    return clean


def sanitize_url(url: str) -> str:
    """Ensure URL uses http or https, otherwise return placeholder."""
    clean = (url or "").strip()
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    return "https://invalid-url"


def _safe_text(value: object, limit: int) -> str:
    """Escape untrusted Discord markdown and keep within a UTF-16 budget."""
    value = "".join(c for c in str(value or "") if not 0xD800 <= ord(c) <= 0xDFFF)
    value = sanitize_discord_text(value, limit)
    value = re.sub(r"([\\`*_{}\[\]()<>|~])", r"\\\1", value)
    out = ""
    for char in value:
        if len((out + char).encode("utf-16-le", "surrogatepass")) // 2 > limit - 1:
            return out.rstrip() + "…"
        out += char
    return out


def _date_text(value) -> str:
    if value is None or value.tzinfo is None or value.utcoffset() is None:
        return "Unknown"
    try:
        from zoneinfo import ZoneInfo
        local = value.astimezone(ZoneInfo("America/Chicago"))
        return _fmt_ts(local, local.tzname() or "CT")
    except Exception:
        from datetime import timezone
        return _fmt_ts(value.astimezone(timezone.utc), "UTC")


def _base_compensation(job: Job) -> str:
    # Ashby normalizes only explicit Salary components; Greenhouse ranges and
    # legacy strings do not consistently identify base pay or its period.
    from decimal import Decimal
    from src.adapters.public_board import format_pay
    if job.source_platform != "ashby":
        return "Not disclosed"
    ranges = tuple(item for item in job.compensation
                   if item.source_field.startswith("compensation.")
                   and item.interval in {"1 HOUR", "1 MONTH", "1 YEAR"}
                   and re.fullmatch(r"[A-Z]{3}", item.currency or "")
                   and (item.minimum is not None or item.maximum is not None)
                   and all(isinstance(n, Decimal) and n.is_finite() and n >= 0
                           for n in (item.minimum, item.maximum) if n is not None)
                   and (item.minimum is None or item.maximum is None or item.minimum <= item.maximum))
    return (format_pay(ranges) or "Not disclosed").replace("–", "-")



def _display_url(value: object, limit: int) -> str | None:
    from src.adapters.public_board import public_https_url
    is_http = isinstance(value, str) and value.startswith("http://")
    candidate = "https://" + value[7:] if is_http else value
    url = public_https_url(candidate)
    if url and is_http:
        url = "http://" + url[8:]
    if not url or any(c in url for c in "@`|") or any(0xD800 <= ord(c) <= 0xDFFF for c in url):
        return None
    return url if len(url.encode("utf-16-le")) // 2 <= limit else None


def build_job_embed(job: Job, freshness=None) -> dict:
    """Build a bounded source-grounded card without changing delivery behavior."""
    title = _safe_text(job.title or "Untitled job", 185)
    company = _safe_text(job.company or "Unknown company", 65)
    title = f"{title} | {company}"
    location = _safe_text(job.location or "Location unknown", 400)
    network = bool(job.network_priority)
    badge = "⭐ NETWORK PRIORITY | Referral: Unconfirmed" if network else "DISCOVERED"
    # Legacy text can mention full-time in an unrelated context.
    employment = job.employment_type
    if employment == "full_time":
        employment_label = "Full-time"
    elif employment in {"internship", "co_op", "contract", "part_time", "temporary"}:
        employment_label = employment.replace("_", " ").title()
    elif job.role_type == "internship":
        employment_label = "Internship"
    else:
        employment_label = "Full-time: Unknown"
    level = getattr(job.verdict, "career_level", None)
    level = {"new_grad": "New grad", "entry_level": "Entry-level", "junior": "Junior"}.get(level)
    if not level and job.verdict is None:
        level = {"new-grad": "New grad", "entry-level": "Entry-level"}.get(job.role_type)
    level = level or "Career level: Unknown"
    description = f"{badge}\n{location}\n{employment_label} | {level}"

    verdict = job.verdict
    status = getattr(verdict, "status", None)
    screen = {"eligible": "Pass", "needs_review": "Needs review", "excluded": "Excluded"}.get(status, "Not assessed")
    reasons = list(getattr(verdict, "reasons", ()) or ())[:2]
    unknowns = list(getattr(verdict, "unknowns", ()) or ())
    if employment_label == "Full-time: Unknown" and "employment_type" not in unknowns:
        unknowns.append("employment_type")
    if job.description_complete is False and "full_job_description" not in unknowns:
        unknowns.append("full_job_description")
    elif job.description_complete is None and "description_completeness" not in unknowns:
        unknowns.append("description_completeness")
    if reasons:
        screen += " | Reasons: " + ", ".join(str(r).replace("_", " ").lower() for r in reasons)
    if unknowns:
        screen += " | Unknown: " + ", ".join(str(u).replace("_", " ").lower() for u in unknowns)
    screen += " | Deterministic screen, not hiring confirmation"

    source_date = None
    if job.source_posted_date:
        try:
            from datetime import date
            source_date = date.fromisoformat(job.source_posted_date).isoformat()
        except (TypeError, ValueError):
            pass
    if freshness is not None and freshness.basis == "observed":
        date_name, date_value = "First observed by Jobbie", _date_text(freshness.observed_at)
    elif freshness is not None and freshness.basis == "publication":
        date_name, date_value = "First published", _date_text(freshness.basis_at)
    elif job.posted_at is None and source_date:
        date_name, date_value = "Source date (time unknown)", source_date
    elif job.posted_at is not None and job.posted_at_kind in ("first_published", "last_published"):
        date_name = "First published" if job.posted_at_kind == "first_published" else "Last published"
        date_value = _date_text(job.posted_at)
    elif job.posted_at is not None and job.posted_at_kind == "posted" and job.source_platform not in ("workday",):
        # Legacy adapters may turn a date-only source into midnight UTC.
        date_name = "Employer posted date" if job.source_platform in ("apple_jobs", "amazon_jobs") else "Source date"
        date_value = job.posted_at.strftime("%Y-%m-%d")
    else:
        date_name, date_value = "Observed by Jobbie", _date_text(job.detected_at)
    url = _display_url(job.url, 2048)
    trusted_board = bool(url and url.startswith("https://") and job.source_platform in ("greenhouse", "ashby"))
    prefix = "" if trusted_board else "Employer link unverified: "
    if not url:
        link = "Unavailable or unsafe URL"
    elif len((prefix + url).encode("utf-16-le")) // 2 <= 1024:
        link = prefix + url
    else:
        link = "Open job title for posting" + (" (employer link unverified)" if not trusted_board else "")
    footer_parts = [job.source_platform, job.source_board, job.source_job_id]
    footer = " | ".join(_safe_text(p, 100) for p in footer_parts if p)
    fields = [
        {"name": "Base compensation", "value": _safe_text(_base_compensation(job), 500), "inline": False},
        {"name": "Eligibility screen", "value": _safe_text(screen, 900), "inline": False},
        {"name": date_name, "value": date_value, "inline": True},
        {"name": "Employer posting", "value": link, "inline": False},
    ]
    embed = {"title": title, "description": description, "fields": fields,
             "footer": {"text": footer or "Source unknown"},
             "color": 0xFEE75C if network else 0x5865F2}
    role = {"priority": "Priority role", "other_software": "Software role"}.get(job.screening_role)
    fit = {"strong": "Strong fit", "weak": "Weak fit", "unknown": None}.get(job.screening_fit)
    if role:
        parts = [badge, location, role]
        if fit:
            parts.append(fit)
        embed["description"] = "\n".join(parts)
        compact_fields = [{"name": date_name, "value": date_value, "inline": True}]
        compensation = _base_compensation(job)
        if compensation != "Not disclosed":
            compact_fields.append({"name": "Base compensation", "value": _safe_text(compensation, 500), "inline": False})
        if not trusted_board:
            compact_fields.append({"name": "Employer posting", "value": link, "inline": False})
        embed["fields"] = compact_fields
        embed["footer"] = {"text": _safe_text(job.id, 100)}
        if url and url.startswith("https://"):
            embed["url"] = url
    elif url and link.startswith("Open job title"):
        embed["url"] = url
    if job.equity:
        embed["fields"].append({"name": "Equity", "value": _safe_text(job.equity, 250), "inline": False})
    return embed


def build_review_digest(items: list[dict], total: int) -> str:
    """Format bounded, untrusted review entries without changing digest state."""
    lines = [f"Needs review: {total} positions (showing up to {len(items)})."]
    for item in items:
        company = _safe_text(item.get("company"), 45)
        title = _safe_text(item.get("title"), 75)
        entries = [str(r) for r in item.get("reasons", [])]
        eligibility = next((r for r in entries if r.startswith("eligibility: needs_review:")), "")
        codes = [code.strip() for code in eligibility.partition("needs_review:")[2].split(",")]
        review_codes = {
            "COHORT_2027_UNSPECIFIED", "AMBIGUOUS_LEVEL", "EXPERIENCE_UNSPECIFIED",
            "EXPERIENCE_PATHWAY_UNKNOWN", "SOURCE_EMPLOYMENT_UNKNOWN",
            "SOURCE_DESCRIPTION_INCOMPLETE", "LOCATION_UNKNOWN", "WORK_AUTH_UNKNOWN",
            "EXPERIENCE_EXCEEDS_RANGE",
        }
        blockers = [code.replace("_", " ").lower() for code in codes if code in review_codes]
        reasons = _safe_text(", ".join(blockers[:2]) if blockers else eligibility or ", ".join(entries[:2]), 60)
        url = _display_url(item.get("url"), 200) or "Link unavailable or too long"
        lines.append(f"• {company}: {title} | {reasons or 'Review required'}\n{url}")
    return "\n".join(lines)


def _research_fields(research, job_id):
    fields = []
    for topic in ("interview_format", "product"):
        eligible = [note for note in research if note["topic"] == topic
                    and note.get("confidence") == "employer_reported"]
        if eligible:
            note = next((entry for entry in eligible if entry.get("job_id") == job_id), eligible[0])
            label = "Company product" if topic == "product" else (
                "Interview format for this role" if note.get("job_id") else "Company interview format")
            value = _safe_text(note["summary"], 250)
            url = public_https_url(note.get("source_url"))
            if url and len(url.encode("utf-16-le", "surrogatepass")) <= 1000:
                value += f"\n[Source](<{url}>)"
            fields.append({"name": label, "value": value, "inline": False})
    return fields


class Notifier:
    def __init__(self, webhook_url: str):
        url = urlsplit(webhook_url)
        query = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=True) if k != 'wait']
        query.append(('wait', 'true'))
        self._url = url._replace(query=urlencode(query)).geturl() if webhook_url else ""
        hook = re.fullmatch(r"/api/(?:v[0-9]+/)?webhooks/([1-9][0-9]{0,19})/[A-Za-z0-9_-]+", url.path)
        self._webhook_id = hook[1] if hook and url.scheme == "https" and url.netloc == "discord.com" else None
        self._thread_id = dict(query).get("thread_id")
        self._confirmed_id = None
        self.last_alert_receipt = None
        self._feedback = None
        self._bucket = TokenBucket()
        self._rate_state = {}
        self._persist_rate_state = lambda: None

    def configure_rate_limit(self, state: dict, persist) -> None:
        """Share and durably persist a conservative webhook cooldown across runs."""
        self._rate_state = state
        self._persist_rate_state = persist

    def _rate_limited(self) -> bool:
        if "discord_request_pending" in self._rate_state:
            return True
        until = self._rate_state.get("discord_rate_limit_until")
        if until is None:
            return False
        if isinstance(until, bool) or not isinstance(until, (int, float)) or not math.isfinite(until):
            return True
        return time.time() < until

    def _record_rate_limit(self, response) -> float | None:
        candidates = []
        values = [response.headers.get("retry-after")]
        try:
            body = response.json()
            if isinstance(body, dict):
                values.append(body.get("retry_after"))
        except (ValueError, TypeError):
            pass
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                continue
            try:
                delay = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(delay) and delay >= 0:
                candidates.append(delay)
        delay = max(candidates) if candidates else None
        until = time.time() + delay if delay is not None else None
        old = self._rate_state.get("discord_rate_limit_until")
        if until is None or not math.isfinite(until) or old == "unknown":
            self._rate_state["discord_rate_limit_until"] = "unknown"
        else:
            if isinstance(old, (int, float)) and not isinstance(old, bool) and math.isfinite(old):
                until = max(until, old)
            self._rate_state["discord_rate_limit_until"] = until
        self._finish_request()
        return delay

    def _begin_request(self) -> None:
        # An interrupted request may have been rate limited even if no response
        # reached us. Persist the blocker before the external side effect.
        self._rate_state["discord_request_pending"] = True
        self._persist_rate_state()

    def _finish_request(self) -> None:
        self._rate_state.pop("discord_request_pending", None)
        try:
            self._persist_rate_state()
        except Exception:
            # Also fail closed in this process; the last durable state remains
            # pending if the response/deadline could not be persisted.
            self._rate_state["discord_request_pending"] = True
            raise

    def configure_feedback(self, config):
        self._feedback = config

    def _send_app_message(self, request, target, payload, *, guard=None, expected_id=None):
        config = self._feedback
        return self._send_payload(
            request, target, payload, guard=guard, job_delivery=True, expected_id=expected_id,
            authorization=f"Bot {config.token}",
            verify_receipt=lambda message: config.owns_message(message) and message.get("channel_id") == config.channel_id,
        )

    def send_job_alert(self, job: Job, *, guard=None, freshness=None, research=()) -> bool:
        """Send one Discord embed and retain the confirmed message target."""
        embed = build_job_embed(job, freshness=freshness)
        self.last_alert_receipt = None
        fields = _research_fields(research, job.id)
        rendered = {**embed, "fields": [*embed["fields"], *fields]}
        if self._feedback is not None:
            from src.discord_feedback import alert_components

            payload = {"embeds": [rendered], "components": alert_components(job), "allowed_mentions": {"parse": []}}
            sent = self._send_app_message(requests.post, self._feedback.message_url, payload, guard=guard)
            route = {"application_id": self._feedback.application_id, "channel_id": self._feedback.channel_id}
        else:
            sent = self._send_embed(rendered, guard=guard, job_delivery=True)
            route = {"webhook_id": self._webhook_id, "thread_id": self._thread_id} if self._webhook_id else None
        if sent and route and self._confirmed_id:
            self.last_alert_receipt = {**route, "message_id": self._confirmed_id,
                                       "base_embed": embed, "research_fields": fields}
        return sent

    def can_refresh_alert(self, receipt):
        if not isinstance(receipt, dict):
            return False
        message_id = receipt.get("message_id")
        base = receipt.get("base_embed")
        if (not isinstance(message_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", message_id)
                or not isinstance(base, dict) or not isinstance(base.get("fields"), list)
                or not isinstance(receipt.get("research_fields"), list)):
            return False
        if "application_id" in receipt:
            return (self._feedback is not None and receipt["application_id"] == self._feedback.application_id
                    and receipt.get("channel_id") == self._feedback.channel_id)
        return (bool(self._webhook_id) and receipt.get("webhook_id") == self._webhook_id
                and receipt.get("thread_id") == self._thread_id)

    def refresh_alert(self, receipt, job_id, research):
        """Replace the research fields of a confirmed message. No new message is created."""
        if not self.can_refresh_alert(receipt):
            return False
        message_id = receipt["message_id"]
        base = receipt["base_embed"]
        fields = _research_fields(research, job_id)
        if fields == receipt["research_fields"]:
            return True
        embed = {**base, "fields": [*base["fields"], *fields]}
        payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
        if "application_id" in receipt:
            target = f"{self._feedback.message_url}/{message_id}"
            updated = self._send_app_message(requests.patch, target, payload, expected_id=message_id)
        else:
            url = urlsplit(self._url)
            query = urlencode({"thread_id": self._thread_id}) if self._thread_id else ""
            target = url._replace(path=url.path + "/messages/" + message_id, query=query).geturl()
            updated = self._send_payload(requests.patch, target, payload, job_delivery=True, expected_id=message_id)
        if updated:
            receipt["research_fields"] = fields
            return True
        return False

    def send_operations(self, title: str, description: str) -> bool:
        """Require a message receipt before advancing the operations report."""
        return self._send_embed({"title": title, "description": _safe_text(description, 3500)},
                                job_delivery=True)

    def send_summary(self, title: str, description: str) -> bool:
        """Send a plain text summary embed."""
        embed = {"title": title, "description": description, "color": 0x57F287}
        return self._send_embed(embed)

    def _send_embed(self, embed: dict, *, guard=None, job_delivery=False) -> bool:
        """POST once, with one bounded retry and a persisted 429 cooldown."""
        return bool(self._url) and self._send_payload(
            requests.post, self._url, {"embeds": [embed]}, guard=guard, job_delivery=job_delivery,
        )

    def _send_payload(self, request, url, payload, *, guard=None, job_delivery=False, expected_id=None,
                      authorization=None, verify_receipt=None):
        self._confirmed_id = None
        if self._rate_limited():
            return False
        self._bucket.consume()
        headers = {"User-Agent": "DiscordBot (https://github.com/KanujVerma/jobbie, 1.0)"}
        if authorization:
            headers["Authorization"] = authorization
        try:
            for attempt in range(2):
                if guard is not None and not guard():
                    return False
                self._begin_request()
                if guard is not None and not guard():
                    self._finish_request()
                    return False
                resp = request(
                    url, json=payload, timeout=10, allow_redirects=False,
                    headers=headers,
                )
                if resp.status_code == 429:
                    retry_after = self._record_rate_limit(resp)
                    if retry_after is None or retry_after > 30 or attempt:
                        logger.warning("Discord rate limited; deferring delivery")
                        return False
                    logger.warning("Discord rate limited; waiting before one retry")
                    time.sleep(retry_after)
                    continue
                self._finish_request()
                if 200 <= resp.status_code < 300:
                    try:
                        message = resp.json()
                    except ValueError:
                        message = None
                    message_id = message.get("id") if isinstance(message, dict) else None
                    if resp.status_code == 200 and isinstance(message_id, str) and re.fullmatch(r"[1-9][0-9]{0,19}", message_id):
                        if expected_id is not None and message_id != expected_id:
                            raise DeliveryUncertain("Discord returned a different message receipt")
                        if verify_receipt is not None and not verify_receipt(message):
                            raise DeliveryUncertain("Discord returned a different application or channel")
                        self._confirmed_id = message_id
                        logger.info("Discord confirmed webhook message")
                        return True
                    if job_delivery:
                        raise DeliveryUncertain("Discord did not return a message receipt")
                    logger.warning("Discord did not return a message receipt")
                    return False
                if job_delivery and (300 <= resp.status_code < 400 or resp.status_code == 408 or resp.status_code >= 500):
                    raise DeliveryUncertain("Discord response does not establish delivery outcome")
                if expected_id is not None and resp.status_code == 404:
                    raise AlertRefreshUnavailable
                logger.warning("Discord webhook error (HTTP %d)", resp.status_code)
                return False
        except requests.RequestException as e:
            logger.warning("Discord webhook request failed (%s)", type(e).__name__)
            if job_delivery:
                raise DeliveryUncertain("Discord delivery outcome unknown") from None
            return False
        return False
