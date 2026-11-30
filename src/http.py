from __future__ import annotations
from datetime import timezone
from email.utils import parsedate_to_datetime
import time
import random
import logging
import math
from urllib.parse import urlsplit

import requests

logger = logging.getLogger(__name__)

_RETRY_DELAYS = [1, 2, 4]

# If the provider asks for more time than the scan can spare, fail this request.
# Retrying at the cap would send a request before the provider's deadline.
_MAX_RETRY_AFTER_SECONDS = 30.0


class HTTPClient:
    def __init__(self, user_agent: str, timeout: int = 15, max_retries: int = 3):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.timeout = timeout
        self.max_retries = max_retries
        self._rate_state = {}
        self._persist_rate_state = lambda: None

    def configure_rate_limit(self, state: dict, persist) -> None:
        self._rate_state = state
        self._persist_rate_state = persist

    def _check_provider_cooldown(self, host: str) -> None:
        pending = self._rate_state.get("provider_requests_pending", {})
        if not isinstance(pending, dict) or host in pending:
            raise requests.RequestException("Provider request outcome is unknown")
        limits = self._rate_state.get("provider_rate_limit_until", {})
        if not isinstance(limits, dict):
            raise requests.RequestException("Invalid provider cooldown state")
        until = limits.get(host)
        if until is None:
            return
        if (isinstance(until, bool) or not isinstance(until, (int, float)) or
                not math.isfinite(until) or time.time() < until):
            raise requests.RequestException("Provider rate limit is still active")

    def _record_provider_cooldown(self, host: str, delay: float) -> None:
        limits = self._rate_state.setdefault("provider_rate_limit_until", {})
        if not isinstance(limits, dict):
            raise requests.RequestException("Invalid provider cooldown state")
        deadline = time.time() + delay
        if not math.isfinite(deadline):
            limits[host] = "unknown"
        else:
            prior = limits.get(host)
            if isinstance(prior, (int, float)) and not isinstance(prior, bool) and math.isfinite(prior):
                deadline = max(prior, deadline)
            limits[host] = deadline
        self._finish_provider_request(host)

    def _begin_provider_request(self, host: str) -> None:
        pending = self._rate_state.setdefault("provider_requests_pending", {})
        if not isinstance(pending, dict):
            raise requests.RequestException("Invalid provider request state")
        pending[host] = True
        self._persist_rate_state()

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
    def _retry_after_delay(resp: requests.Response, fallback: float) -> float:
        """Read the provider's delay-seconds or HTTP-date, falling back on invalid input."""
        raw = resp.headers.get("Retry-After")
        if raw is None:
            return fallback
        raw = raw.strip()
        if raw.isascii() and raw.isdecimal():
            return float(raw)
        try:
            retry_at = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return fallback
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, retry_at.timestamp() - time.time())

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        host = urlsplit(url).hostname
        if not host:
            raise requests.RequestException("Provider URL has no host")
        self._check_provider_cooldown(host.lower())
        kwargs.setdefault("timeout", self.timeout)
        last_exc: Exception | None = None
        last_resp: requests.Response | None = None

        for attempt in range(self.max_retries + 1):
            try:
                self._begin_provider_request(host.lower())
                resp = self.session.request(method, url, **kwargs)
                if resp.status_code >= 500 or resp.status_code == 429:
                    last_resp = resp
                    delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                    if resp.status_code == 429:
                        delay = self._retry_after_delay(resp, delay)
                        self._record_provider_cooldown(host.lower(), delay)
                        if delay > _MAX_RETRY_AFTER_SECONDS:
                            logger.warning("Provider returned 429 with Retry-After beyond the wait budget")
                            resp.raise_for_status()
                    else:
                        self._finish_provider_request(host.lower())
                    if attempt < self.max_retries:
                        logger.warning(
                            f"{method} {url} → {resp.status_code}; "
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
