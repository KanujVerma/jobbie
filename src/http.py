from __future__ import annotations
from email.utils import parsedate_to_datetime
from datetime import datetime
import time
import random
import logging
import math
import re
from urllib.parse import urlsplit

import requests

logger = logging.getLogger(__name__)

_RETRY_DELAYS = [1, 2, 4]
_WORKDAY_PROBE_INTERVAL = 3600
_RATE_LIMIT_ACTIVE = "Provider rate limit is still active"
_WORKDAY_HOST = re.compile(r"[a-z0-9][a-z0-9.-]*\.myworkdayjobs\.com")


class ProviderHold(requests.RequestException):
    """A local provider safety decision made before sending a request."""


def recover_workday_probe_deadlines(state, companies, now):
    """Schedule a cautious probe for recorded 429s, not uncertain requests."""
    limits = state.get('provider_rate_limit_until', {})
    pending = state.get('provider_requests_pending', {})
    saved = state.get('companies', {})
    if not isinstance(limits, dict) or not isinstance(pending, dict) or not isinstance(saved, dict):
        return 0
    candidates = {}
    for company in companies:
        if not isinstance(company, dict) or company.get('adapter') != 'workday':
            continue
        info = saved.get(company.get('name'), {})
        config = company.get('config', {})
        if (not isinstance(info, dict) or not isinstance(config, dict)
                or info.get('last_error') not in ('HTTP 429', 'RequestException', _RATE_LIMIT_ACTIVE)):
            continue
        try:
            parsed = urlsplit(config.get('base_url', ''))
            host = parsed.hostname or ''
            stamp = datetime.fromisoformat(info.get('last_error_at', ''))
            if (parsed.scheme != 'https' or parsed.username or parsed.password or not _WORKDAY_HOST.fullmatch(host)
                    or stamp.tzinfo is None or stamp.utcoffset() is None or stamp > now
                    or limits.get(host) != 'unknown' or host in pending):
                continue
            deadline = stamp.timestamp() + _WORKDAY_PROBE_INTERVAL
            candidates[host] = max(candidates.get(host, 0), deadline)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
    limits.update(candidates)
    return len(candidates)

# If the provider asks for more time than the scan can spare, fail this request.
# Retrying at the cap would send a request before the provider's deadline.
_MAX_RETRY_AFTER_SECONDS = 30.0


def provider_hold_reason(state: dict, host: str, now: float) -> str | None:
    pending = state.get("provider_requests_pending", {})
    if not isinstance(pending, dict) or host in pending:
        return "Provider request outcome is unknown"
    limits = state.get("provider_rate_limit_until", {})
    if not isinstance(limits, dict):
        return "Invalid provider cooldown state"
    until = limits.get(host)
    if until is not None and (isinstance(until, bool) or not isinstance(until, (int, float))
                              or not math.isfinite(until) or now < until):
        return _RATE_LIMIT_ACTIVE
    return None


class HTTPClient:
    def __init__(self, user_agent: str, timeout: int = 15, max_retries: int = 3):
        # urllib3 DEBUG logs include request paths and query strings. Keep our
        # sanitized source diagnostics even when the application is verbose.
        pool_logger = logging.getLogger('urllib3.connectionpool')
        pool_logger.setLevel(max(pool_logger.getEffectiveLevel(), logging.INFO))
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.timeout = timeout
        self.max_retries = max_retries
        self._rate_state = {}
        self._persist_rate_state = lambda: None
        self._workday_responses = {}
        self._workday_stopped = set()

    def configure_rate_limit(self, state: dict, persist) -> None:
        self._rate_state = state
        self._persist_rate_state = persist

    def _check_provider_cooldown(self, host: str) -> None:
        reason = provider_hold_reason(self._rate_state, host, time.time())
        if reason is not None:
            raise ProviderHold(reason)

    def _record_provider_cooldown(self, host: str, delay: float | None) -> None:
        limits = self._rate_state.setdefault("provider_rate_limit_until", {})
        if not isinstance(limits, dict):
            raise requests.RequestException("Invalid provider cooldown state")
        # A single cautious probe after an hour is our policy, not a claimed
        # provider deadline; a new 429 starts another cooldown.
        if delay is None and _WORKDAY_HOST.fullmatch(host):
            delay = _WORKDAY_PROBE_INTERVAL
        deadline = time.time() + delay if delay is not None else None
        if deadline is None or not math.isfinite(deadline):
            limits[host] = "unknown"
        else:
            prior = limits.get(host)
            if isinstance(prior, (int, float)) and not isinstance(prior, bool) and math.isfinite(prior):
                deadline = max(prior, deadline)
            limits[host] = deadline
        self._finish_provider_request(host)

    def _begin_provider_request(self, host: str) -> None:
        key = "provider_requests_pending"
        pending = self._rate_state.get(key, {})
        if not isinstance(pending, dict):
            raise requests.RequestException("Invalid provider request state")
        had_pending = key in self._rate_state
        try:
            self._rate_state[key] = {**pending, host: True}
            self._persist_rate_state()
        except BaseException:
            if had_pending:
                self._rate_state[key] = pending
            else:
                self._rate_state.pop(key, None)
            raise

    def _finish_provider_request(self, host: str) -> None:
        pending = self._rate_state.get("provider_requests_pending", {})
        pending.pop(host, None)
        if not pending:
            self._rate_state.pop("provider_requests_pending", None)
        try:
            self._persist_rate_state()
        except Exception:
            self._rate_state.setdefault("provider_requests_pending", {})[host] = True
            raise

    def get(self, url: str, **kwargs) -> requests.Response:
        """GET with exponential backoff on 5xx and 429."""
        return self._request("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> requests.Response:
        """POST with exponential backoff on 5xx and 429."""
        return self._request("POST", url, **kwargs)

    @staticmethod
    def _retry_after_delay(resp: requests.Response) -> float | None:
        """Return a verified delay, or None when the provider's deadline is unknown."""
        raw = resp.headers.get("Retry-After")
        if not isinstance(raw, str):
            return None
        raw = raw.strip()
        try:
            if raw.isascii() and raw.isdecimal():
                delay = float(raw)
                return delay if math.isfinite(delay) else None
            retry_at = parsedate_to_datetime(raw)
            if retry_at.tzinfo is None or retry_at.utcoffset() is None:
                return None
            return max(0.0, retry_at.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        allow_not_modified = kwargs.pop('allow_not_modified', False) is True
        host = urlsplit(url).hostname
        if not host:
            raise requests.RequestException("Provider URL has no host")
        host = host.lower()
        workday = bool(_WORKDAY_HOST.fullmatch(host))
        if workday and host in self._workday_stopped:
            raise requests.RequestException("Workday host stopped after a rate limit")
        self._check_provider_cooldown(host.lower())
        kwargs.setdefault("timeout", self.timeout)
        # Automatic redirects bypass the destination host's persisted blocker.
        # Fail closed instead of issuing an unchecked follow-up request.
        kwargs["allow_redirects"] = False
        last_exc: Exception | None = None
        last_resp: requests.Response | None = None

        for attempt in range(self.max_retries + 1):
            try:
                self._begin_provider_request(host.lower())
                resp = self.session.request(method, url, **kwargs)
                if workday:
                    self._workday_responses[host] = self._workday_responses.get(host, 0) + 1
                    if resp.status_code != 429:
                        logger.info('Workday response host=%s method=%s request=%d status=%d',
                                    host, method, self._workday_responses[host], resp.status_code)
                if resp.status_code == 304 and method == 'GET' and allow_not_modified:
                    self._finish_provider_request(host.lower())
                    return resp
                if 300 <= resp.status_code < 400:
                    self._finish_provider_request(host.lower())
                    raise requests.HTTPError("Provider redirect requires explicit configuration", response=resp)
                if resp.status_code >= 500 or resp.status_code == 429:
                    last_resp = resp
                    delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                    if resp.status_code == 429:
                        if workday:
                            self._workday_stopped.add(host)
                        delay = self._retry_after_delay(resp)
                        self._record_provider_cooldown(host.lower(), delay)
                        if workday:
                            if delay is None:
                                retry = 'missing' if resp.headers.get('Retry-After') is None else 'invalid'
                            else:
                                retry = f'seconds={delay}'
                            logger.warning('Workday response host=%s method=%s request=%d status=429 retry_after=%s',
                                           host, method, self._workday_responses[host], retry)
                            resp.raise_for_status()
                        if delay is None or delay > _MAX_RETRY_AFTER_SECONDS:
                            logger.warning("Provider returned 429 without a usable bounded retry deadline")
                            resp.raise_for_status()
                    else:
                        self._finish_provider_request(host.lower())
                    if attempt < self.max_retries:
                        if workday:
                            logger.warning('Workday host=%s method=%s status=%d retrying in %ss (attempt %d/%d)',
                                           host, method, resp.status_code, delay, attempt + 1, self.max_retries)
                        else:
                            logger.warning(
                                f"{method} {host} → {resp.status_code}; "
                                f"retrying in {delay}s (attempt {attempt + 1}/{self.max_retries})"
                            )
                        time.sleep(delay)
                        continue
                    # Final attempt still 5xx / 429
                    resp.raise_for_status()
                else:
                    self._finish_provider_request(host.lower())
                    resp.raise_for_status()
                    return resp
            except requests.HTTPError:
                raise
            except requests.RequestException as e:
                last_exc = e
                # The remote response may have been lost, including a 429.
                # Leave the pre-request marker intact until reconciliation.
                raise

        if last_resp is not None:
            last_resp.raise_for_status()
        raise last_exc or requests.RequestException(f"All retries failed for {url}")

    def polite_delay(self, min_s: float = 2.0, max_s: float = 4.0) -> None:
        """Sleep random seconds between min_s and max_s."""
        time.sleep(random.uniform(min_s, max_s))
