from __future__ import annotations
import math
from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from src.models import Job
from src.http import HTTPClient, ProviderHold

if TYPE_CHECKING:
    from src.browser import BrowserClient


def parse_timestamp_utc(value: object, *, numeric_divisor: float | None = 1000.0) -> datetime | None:
    """Parse an ISO-8601 string or numeric epoch into a UTC-aware datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if numeric_divisor is None or not value or not math.isfinite(value):
            return None
        try:
            return datetime.fromtimestamp(value / numeric_divisor, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class BaseAdapter(ABC):
    source_platform: str  # class-level constant, e.g. "workday"

    # Declared by the adapter class, not by per-company config. An adapter that
    # touches self.browser must set this True: the config flag it replaces
    # (config.use_playwright) is opt-in per company, so an adapter needing a
    # browser whose config omits the flag silently receives browser=None.
    requires_browser: bool = False
    # Only adapters with audited pagination and invalid-row handling can prove
    # absence. A successful request alone does not establish complete coverage.
    complete_scan_evidence: bool = False

    def __init__(self, company: str, config: dict, http: HTTPClient, browser: "BrowserClient | None" = None):
        self.company = company
        self.config = config
        self.http = http
        self.browser = browser
        # Some legacy adapters make several independent queries. Keep useful
        # partial observations, but never report those scans as healthy.
        self.fetch_errors: list[str] = []

    def record_fetch_error(self, error: Exception | str) -> None:
        """Expose a failed query without retaining response bodies or URLs."""
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None)
        if isinstance(error, ProviderHold):
            label = str(error)
        elif isinstance(status, int):
            label = f"HTTP {status}"
        else:
            label = type(error).__name__ if isinstance(error, Exception) else error
        if label not in self.fetch_errors:
            self.fetch_errors.append(label)

    @abstractmethod
    def fetch(self) -> Iterator[Job]:
        """
        Yield normalized Job objects.
        - Set role_type hint if this is a known intern-only source.
        - Include official job ID if source provides one.
        - Populate raw_text from public source evidence; bounded detail fallbacks allowed.
        - Source failures should propagate to the caller for failed-vs-empty health.
        - Multi-query adapters may record_fetch_error and retain partial results.
        """
