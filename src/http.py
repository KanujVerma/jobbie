from __future__ import annotations
from email.utils import parsedate_to_datetime
from datetime import datetime
import time
import random
import logging
import math
import re
import threading
from urllib.parse import urlsplit

import requests

logger = logging.getLogger(__name__)

_RETRY_DELAYS = [1, 2, 4]
_WORKDAY_PROBE_INTERVAL = 3600
PUBLIC_READ_COOLDOWN_SECONDS = 3600
_RATE_LIMIT_ACTIVE = "Provider rate limit is still active"
_WORKDAY_HOST = re.compile(r"[a-z0-9][a-z0-9.-]*\.myworkdayjobs\.com")
_PUBLIC_LISTING_PATHS = {
    "api.ashbyhq.com": r"/posting-api/job-board/[\w-]+",
    "boards-api.greenhouse.io": r"/v1/boards/[\w-]+/jobs",
    "api.lever.co": r"/v0/postings/[\w-]+",
    "api.smartrecruiters.com": r"/v1/companies/[\w-]+/postings",
    "raw.githubusercontent.com": (
        r"/HeadcountLabs/(?:entry-level-jobs|new-grad-software-engineer-jobs|ai-ml-engineer-jobs)/main/data/jobs\.csv"
    ),
}
_LISTING_TRANSPORT_ERRORS = (
    requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)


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


def _is_public_listing(url, host):
    path = _PUBLIC_LISTING_PATHS.get(host)
    if path is None and re.fullmatch(r"[a-z0-9][a-z0-9-]*\.recruitee\.com", host):
        path = r"/api/feeds/offers\.xml"
    return (path is not None and url.scheme == "https" and url.netloc == host and not url.query and not url.fragment
            and re.fullmatch(path, url.path, re.ASCII) is not None)


class HTTPClient:
    def __init__(self, user_agent: str, timeout: int = 15, max_retries: int = 3):
        # urllib3 DEBUG logs include request paths and query strings. Keep our
        # sanitized source diagnostics even when the application is verbose.
        pool_logger = logging.getLogger('urllib3.connectionpool')
        pool_logger.setLevel(max(pool_logger.getEffectiveLevel(), logging.INFO))
        self._state_lock = threading.RLock()
        self._host_locks_guard = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._host_last_request: dict[str, float] = {}
        self._session_local = threading.local()
        self._worker_sessions: list[requests.Session] = []
        self._main_thread_id = threading.get_ident()
        self._main_session = requests.Session()
        self._main_session.headers["User-Agent"] = user_agent
        self._user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max_retries
        self._rate_state = {}
        self._persist_rate_state = lambda: None
        self._workday_responses = {}
        self._workday_stopped = set()
        self._public_listing_reads = False
        self._listing_stopped = set()
        self.requests_started = 0
        self._request_hosts: set[str] = set()

    @property
    def session(self) -> requests.Session:
        if threading.get_ident() == self._main_thread_id:
            return self._main_session
        local_session = getattr(self._session_local, "session", None)
        if local_session is None:
            local_session = requests.Session()
            local_session.headers.update(self._main_session.headers)
            local_session.auth = self._main_session.auth
            local_session.trust_env = self._main_session.trust_env
            local_session.proxies = dict(self._main_session.proxies)
            local_session.verify = self._main_session.verify
            local_session.cert = self._main_session.cert
            local_session.params = dict(self._main_session.params)
            local_session.max_redirects = self._main_session.max_redirects
            local_session.cookies.update(self._main_session.cookies)
            self._session_local.session = local_session
            with self._state_lock:
                self._worker_sessions.append(local_session)
        return local_session

    @session.setter
    def session(self, value: requests.Session) -> None:
        if threading.get_ident() == self._main_thread_id:
            self._main_session = value
        else:
            self._session_local.session = value
            if hasattr(value, "close"):
                with self._state_lock:
                    if not any(existing is value for existing in self._worker_sessions):
                        self._worker_sessions.append(value)

    @property
    def thread_requests_started(self) -> int:
        return getattr(self._session_local, "requests_started", 0)

    def close_worker_sessions(self) -> None:
        with self._state_lock:
            sessions = self._worker_sessions
            self._worker_sessions = []
        for session in sessions:
            try:
                session.close()
            except Exception:
                logger.warning("Failed closing worker HTTP session", exc_info=True)

    def close(self) -> None:
        self.close_worker_sessions()
        self._main_session.close()

    def _host_lock(self, host: str) -> threading.Lock:
        with self._host_locks_guard:
            lock = self._host_locks.get(host)
            if lock is None:
                lock = threading.Lock()
                self._host_locks[host] = lock
            return lock

    def configure_rate_limit(self, state: dict, persist, *, public_listing_reads=False) -> None:
        with self._state_lock:
            self._rate_state = state
            self._persist_rate_state = persist
            self._public_listing_reads = public_listing_reads

    def _check_provider_cooldown(self, host: str) -> None:
        with self._state_lock:
            reason = provider_hold_reason(self._rate_state, host, time.time())
        if reason is not None:
            raise ProviderHold(reason)

    def _record_provider_cooldown(self, host: str, delay: float | None) -> None:
        # A single cautious probe after an hour is our policy, not a claimed
        # provider deadline; a new 429 starts another cooldown.
        if delay is None and _WORKDAY_HOST.fullmatch(host):
            delay = _WORKDAY_PROBE_INTERVAL
        with self._state_lock:
            self._set_cooldown(host, delay)
            self._finish_provider_request(host)

    def _set_cooldown(self, key, delay):
        with self._state_lock:
            limits = self._rate_state.setdefault("provider_rate_limit_until", {})
            if not isinstance(limits, dict):
                raise requests.RequestException("Invalid provider cooldown state")
            deadline = time.time() + delay if delay is not None else None
            if deadline is None or not math.isfinite(deadline):
                limits[key] = "unknown"
            else:
                prior = limits.get(key)
                if isinstance(prior, (int, float)) and not isinstance(prior, bool) and math.isfinite(prior):
                    deadline = max(prior, deadline)
                limits[key] = deadline

    def _begin_provider_request(self, host: str) -> None:
        key = "provider_requests_pending"
        with self._state_lock:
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
        with self._state_lock:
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
        parsed = urlsplit(url)
        host = parsed.hostname
        if not host:
            raise requests.RequestException("Provider URL has no host")
        host = host.lower()
        workday = bool(_WORKDAY_HOST.fullmatch(host))
        with self._state_lock:
            if workday and host in self._workday_stopped:
                raise requests.RequestException("Workday host stopped after a rate limit")
            if host in self._listing_stopped:
                raise ProviderHold("Public listing host paused for this scan")
        self._check_provider_cooldown(host.lower())
        kwargs.setdefault("timeout", self.timeout)
        # Automatic redirects bypass the destination host's persisted blocker.
        # Fail closed instead of issuing an unchecked follow-up request.
        kwargs["allow_redirects"] = False
        listing = method == "GET" and _is_public_listing(parsed, host)
        with self._state_lock:
            if listing and provider_hold_reason(self._rate_state, url, time.time()) is not None:
                raise ProviderHold("Public listing endpoint refused access")
            public_listing_reads = self._public_listing_reads
        if (public_listing_reads and listing
                and not kwargs.get("auth") and not self.session.auth
                and not any(header.lower() in {"authorization", "cookie"}
                            for header in (kwargs.get("headers") or {}))):
            return self._get_listing(url, host, allow_not_modified, kwargs)
        last_exc: Exception | None = None
        last_resp: requests.Response | None = None

        for attempt in range(self.max_retries + 1):
            try:
                self._begin_provider_request(host.lower())
                resp = self._send(method, url, kwargs)
                if workday:
                    with self._state_lock:
                        self._workday_responses[host] = self._workday_responses.get(host, 0) + 1
                        response_count = self._workday_responses[host]
                    if resp.status_code != 429:
                        logger.info('Workday response host=%s method=%s request=%d status=%d',
                                    host, method, response_count, resp.status_code)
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
                            with self._state_lock:
                                self._workday_stopped.add(host)
                        delay = self._retry_after_delay(resp)
                        self._record_provider_cooldown(host.lower(), delay)
                        if workday:
                            if delay is None:
                                retry = 'missing' if resp.headers.get('Retry-After') is None else 'invalid'
                            else:
                                retry = f'seconds={delay}'
                            logger.warning('Workday response host=%s method=%s request=%d status=429 retry_after=%s',
                                           host, method, response_count, retry)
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

    def _send(self, method, url, kwargs):
        with self._state_lock:
            self.requests_started += 1
        self._session_local.requests_started = getattr(self._session_local, "requests_started", 0) + 1
        host = (urlsplit(url).hostname or "").lower()
        try:
            return self.session.request(method, url, **kwargs)
        finally:
            if host:
                now = time.monotonic()
                with self._host_locks_guard:
                    self._request_hosts.add(host)
                    self._host_last_request[host] = now

    def drain_request_hosts(self) -> set[str]:
        with self._host_locks_guard:
            hosts = self._request_hosts
            self._request_hosts = set()
            return hosts

    def reset_host_pacing(self) -> None:
        with self._host_locks_guard:
            self._request_hosts.clear()
            self._host_last_request.clear()

    def delay_needed_for_host(self, host: str | None, min_s: float, max_s: float) -> float:
        if not host:
            return 0.0
        with self._host_locks_guard:
            last = self._host_last_request.get(host.lower())
        if last is None:
            return 0.0
        target = random.uniform(min_s, max_s)
        return max(0.0, target - (time.monotonic() - last))

    def _stop_listing_host(self, host, delay):
        with self._state_lock:
            self._listing_stopped.add(host)
            self._set_cooldown(host, PUBLIC_READ_COOLDOWN_SECONDS if delay is None else delay)
            self._persist_rate_state()

    def _track_listing_stream(self, response, host):
        read_chunks = response.iter_content

        def tracked_chunks(*args, **kwargs):
            try:
                yield from read_chunks(*args, **kwargs)
            except _LISTING_TRANSPORT_ERRORS:
                response.close()
                self._stop_listing_host(host, None)
                raise

        response.iter_content = tracked_chunks

    def _get_listing(self, url, host, allow_not_modified, kwargs):
        last_attempt = min(self.max_retries, 2)
        for attempt in range(last_attempt + 1):
            try:
                response = self._send("GET", url, {**kwargs, "stream": True})
            except _LISTING_TRANSPORT_ERRORS as error:
                if isinstance(error, requests.ConnectTimeout) and attempt < last_attempt:
                    time.sleep(_RETRY_DELAYS[attempt])
                    continue
                self._stop_listing_host(host, None)
                raise
            status = response.status_code
            if status == 304 and allow_not_modified:
                return response
            if 300 <= status < 400:
                response.close()
                raise requests.HTTPError("Provider redirect requires explicit configuration", response=response)
            if status == 429 or (status == 503 and "Retry-After" in response.headers):
                delay = self._retry_after_delay(response)
                response.close()
                self._stop_listing_host(host, delay)
            elif status in (401, 403):
                response.close()
                with self._state_lock:
                    self._set_cooldown(url, None)
                    self._persist_rate_state()
            elif status >= 500 and attempt < last_attempt:
                response.close()
                time.sleep(_RETRY_DELAYS[attempt])
                continue
            elif status >= 400:
                response.close()
            response.raise_for_status()
            self._track_listing_stream(response, host)
            if not kwargs.get("stream"):
                _ = response.content
            return response

    def polite_delay(self, min_s: float = 2.0, max_s: float = 4.0) -> None:
        """Sleep random seconds between min_s and max_s."""
        time.sleep(random.uniform(min_s, max_s))

    def polite_delay_for_host(self, host: str | None, min_s: float = 2.0, max_s: float = 4.0) -> None:
        """Sleep only the remaining per-host delay since that host's last request."""
        if not host:
            self.polite_delay(min_s, max_s)
            return
        normalized = host.lower()
        lock = self._host_lock(normalized)
        with lock:
            target = random.uniform(min_s, max_s)
            with self._host_locks_guard:
                last = self._host_last_request.get(normalized)
            if last is None:
                self.polite_delay(min_s, max_s)
                return
            remaining = target - (time.monotonic() - last)
            if remaining > 0:
                time.sleep(remaining)
