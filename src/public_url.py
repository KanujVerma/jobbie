from __future__ import annotations

import ipaddress
from urllib.parse import parse_qsl, urlsplit, urlunsplit

_SENSITIVE_QUERY = {"token", "access_token", "api_key", "apikey", "authorization", "password"}


def public_https_url(value: object, allowed_hosts: frozenset[str] | None = None) -> str | None:
    """Validate display/provenance URLs; no requests are made to these links."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(ord(c) < 33 or c in "<>\\" for c in value):
        return None
    try:
        p = urlsplit(value)
        host = (p.hostname or "").lower()
        if p.scheme != "https" or not host or p.username or p.password or p.port not in (None, 443):
            return None
        if host in {"localhost", "metadata.google.internal"} or host.endswith((".localhost", ".local", ".internal")):
            return None
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if "." not in host:
                return None
        else:
            return None
        if allowed_hosts is not None and host not in allowed_hosts:
            return None
        if any(k.lower() in _SENSITIVE_QUERY for k, _ in parse_qsl(p.query)):
            return None
        return urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))
    except (TypeError, ValueError):
        return None
