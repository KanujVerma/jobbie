# src/adapters/eightfold_playwright.py
"""Eightfold adapter with Playwright browser bootstrap for JS-rendered SPA auth.

Two-tier auth strategy:
1. Intercept XHR request headers during SPA boot → relay via HTTPClient (fast).
2. If relay returns 401/403 or auth error JSON → fall back to browser.evaluate_fetch().

Pilot adapter for Snowflake (careers.snowflake.com).
Config keys: base_url, api_path, location_country, use_playwright, browser_timeout_seconds.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import datetime, timezone

import requests

from src.adapters.base import BaseAdapter
from src.adapters.eightfold import _LIMIT, parse_eightfold_position
from src.models import Job

logger = logging.getLogger(__name__)


def _is_auth_failure(payload: dict) -> bool:
    """Return True if the JSON payload indicates an authentication/tenant failure."""
    return payload.get("status") == "failure" or bool(payload.get("errorMsg"))


class EightfoldPlaywrightAdapter(BaseAdapter):
    """Eightfold adapter that bootstraps the SPA via Playwright to obtain auth."""

    source_platform = "eightfold_playwright"
    requires_browser = True

    def fetch(self) -> Iterator[Job]:
        if self.browser is None or not self.browser.available:
            logger.warning(
                "EightfoldPlaywrightAdapter[%s]: no BrowserClient available — skipping",
                self.company,
            )
            self.record_fetch_error("BROWSER_UNAVAILABLE")
            return

        base_url = self.config["base_url"].rstrip("/")
        api_path = self.config.get("api_path", "/api/apply/v2/jobs")
        location_country = self.config.get("location_country", "United States")
        domain = self.config.get("domain") or base_url.split("//", 1)[-1].split("/")[0]
        timeout_seconds = int(self.config.get("browser_timeout_seconds", 30))

        # Step 1: Boot SPA, intercept XHR request headers
        try:
            session = self.browser.bootstrap_session(
                base_url,
                company=self.company,
                wait_for_response_url="**/api/apply/v2/jobs**",
                timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            logger.warning(
                "EightfoldPlaywrightAdapter[%s]: browser bootstrap failed: %s",
                self.company, exc,
            )
            self.record_fetch_error(exc)
            return

        api_url = f"{base_url}{api_path}"
        detected_at = datetime.now(tz=timezone.utc)
        offset = 0
        total: int | None = None
        use_fallback = False

        # Prefer captured request headers; fall back to session headers if empty
        relay_headers = session.captured_request_headers or session.headers

        logger.info(
            "EightfoldPlaywrightAdapter[%s]: boot complete — captured_urls=%d, "
            "has_first_response=%s, relay_header_keys=%s, domain=%s",
            self.company, len(session.captured_urls),
            session.captured_first_response is not None,
            sorted(session.captured_request_headers.keys()), domain,
        )

        # Step 2: Paginate (reusing captured_first_response for page 1 when valid)
        captured = session.captured_first_response
        while True:
            if captured:
                raw_captured = captured
                captured = None
                try:
                    payload = json.loads(raw_captured)
                    if not isinstance(payload, dict):
                        raise ValueError("captured_first_response is not a JSON object")
                    if _is_auth_failure(payload):
                        logger.warning(
                            "EightfoldPlaywrightAdapter[%s]: captured_first_response is auth failure "
                            "('%s') — continuing from offset 0",
                            self.company, payload.get("errorMsg", payload.get("status", "unknown")),
                        )
                        offset = 0
                        continue
                    data = payload.get("data") or payload
                    if not isinstance(data, dict):
                        raise ValueError("captured_first_response data is not a JSON object")
                except (ValueError, KeyError) as exc:
                    logger.warning(
                        "EightfoldPlaywrightAdapter[%s]: bad captured_first_response, "
                        "continuing from offset 0: %s",
                        self.company, exc,
                    )
                    offset = 0
                    continue
            else:
                params: dict = {
                    "domain": domain,
                    "limit": _LIMIT,
                    "offset": offset,
                    "json": "true",
                }
                if location_country:
                    params["location_country"] = location_country

                if use_fallback:
                    try:
                        payload = self.browser.evaluate_fetch(api_url, params)
                    except Exception as exc:
                        logger.error(
                            "EightfoldPlaywrightAdapter[%s]: evaluate_fetch failed at offset=%d: %s",
                            self.company, offset, exc,
                        )
                        self.record_fetch_error(exc)
                        self.browser.capture_debug_artifacts(self.company, exc)
                        return
                    if _is_auth_failure(payload):
                        logger.error(
                            "EightfoldPlaywrightAdapter[%s]: evaluate_fetch also returned auth failure "
                            "'%s' — both relay and browser fallback exhausted",
                            self.company, payload.get("errorMsg", payload.get("status", "unknown")),
                        )
                        self.record_fetch_error("AUTH_FAILURE")
                        self.browser.capture_debug_artifacts(
                            self.company,
                            RuntimeError(f"evaluate_fetch auth failure: {payload.get('errorMsg', '')}"),
                        )
                        return
                    logger.info(
                        "EightfoldPlaywrightAdapter[%s]: evaluate_fetch offset=%d → positions=%d",
                        self.company, offset,
                        len((payload.get("data") or payload).get("positions", [])),
                    )
                else:
                    try:
                        resp = self.http.get(
                            api_url,
                            params=params,
                            cookies=session.cookies,
                            headers=relay_headers,
                        )
                    except requests.RequestException as exc:
                        logger.error(
                            "EightfoldPlaywrightAdapter[%s]: request failed at offset=%d: %s",
                            self.company, offset, exc,
                        )
                        self.record_fetch_error(exc)
                        return

                    if resp.status_code in (401, 403):
                        logger.info(
                            "EightfoldPlaywrightAdapter[%s]: HTTP %d — switching to page.evaluate fallback",
                            self.company, resp.status_code,
                        )
                        use_fallback = True
                        continue  # retry this offset with fallback

                    if not resp.ok:
                        logger.error(
                            "EightfoldPlaywrightAdapter[%s]: HTTP %d at offset=%d",
                            self.company, resp.status_code, offset,
                        )
                        self.record_fetch_error(f"HTTP {resp.status_code}")
                        return

                    try:
                        payload = resp.json()
                    except ValueError as exc:
                        logger.error(
                            "EightfoldPlaywrightAdapter[%s]: JSON parse error at offset=%d: %s",
                            self.company, offset, exc,
                        )
                        self.record_fetch_error(exc)
                        return

                    if _is_auth_failure(payload):
                        logger.info(
                            "EightfoldPlaywrightAdapter[%s]: auth error ('%s') — switching to page.evaluate fallback",
                            self.company, payload.get("errorMsg", "unknown"),
                        )
                        use_fallback = True
                        continue  # retry this offset with fallback

                data = payload.get("data") or payload

            positions = data.get("positions", [])
            raw_count = data.get("count")

            if total is None and isinstance(raw_count, int) and not isinstance(raw_count, bool):
                total = raw_count

            if not positions:
                break

            for pos in positions:
                try:
                    job = parse_eightfold_position(
                        pos, self.company, self.source_platform, detected_at
                    )
                    if job is not None:
                        yield job
                except Exception as exc:
                    logger.warning(
                        "EightfoldPlaywrightAdapter[%s]: skipping position %s: %s",
                        self.company, pos.get("id") if isinstance(pos, dict) else "?", exc,
                    )

            offset += len(positions)
            if (total is not None and offset >= total) or (total is None and len(positions) < _LIMIT):
                break

            self.http.polite_delay(1.0, 2.0)
