"""How many requests each rate-limit group answered before it started refusing with HTTP 429.

A group is named only by a shared host, never by a tenant or board, so it is safe to report.
"""

from __future__ import annotations

from collections import Counter
import re
import threading
import time

import httpx

_SHARED_HOSTS = {"boards-api.greenhouse.io", "apply.workable.com"}
# Workday limits by server group (wd1, wd5, ...), which every tenant on that group shares.
_WORKDAY_TENANT = re.compile(r"[^.]+\.(wd\d+\.myworkdayjobs\.com)")
_WORKDAY_SITE = re.compile(r"wd\d+\.myworkdaysite\.com")


def throttle_key(host: str | None) -> str:
    """The rate-limit group a host belongs to, or "other"."""
    host = (host or "").lower()
    tenant = _WORKDAY_TENANT.fullmatch(host)
    if tenant:
        return tenant.group(1)
    if host in _SHARED_HOSTS or _WORKDAY_SITE.fullmatch(host):
        return host
    return "other"


def _retry_after(response: httpx.Response) -> str:
    """Retry-After as a short label. Only small whole numbers are copied from the header."""
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return "none"
    if value.isascii() and value.isdecimal() and len(value) <= 6:
        return value
    return "date"


class ThrottleLog:
    """Counts responses per group. observe() is an httpx response hook, called on worker threads.

    It is attached for the scan, so requests made before it (probe_boards) are not counted.
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._groups: dict[str, dict] = {}

    def observe(self, response: httpx.Response) -> None:
        key = throttle_key(response.request.url.host)
        with self._lock:
            now = self._clock()
            group = self._groups.setdefault(
                key, {"first_at": now, "requests": 0, "limited": 0, "retry_after": Counter()}
            )
            if response.status_code == 429:
                if not group["limited"]:
                    group["requests_before_first_limit"] = group["requests"]
                    group["seconds_to_first_limit"] = round(now - group["first_at"], 1)
                    group["answered_after_first_limit"] = 0
                group["limited"] += 1
                group["retry_after"][_retry_after(response)] += 1
            elif group["limited"]:
                group["answered_after_first_limit"] += 1
            group["requests"] += 1

    def as_dict(self) -> dict:
        """The groups that refused at least one request."""
        with self._lock:
            return {
                key: {
                    "requests": group["requests"],
                    "limited": group["limited"],
                    "requests_before_first_limit": group["requests_before_first_limit"],
                    "seconds_to_first_limit": group["seconds_to_first_limit"],
                    "answered_after_first_limit": group["answered_after_first_limit"],
                    "retry_after": dict(group["retry_after"]),
                }
                for key, group in sorted(self._groups.items())
                if group["limited"]
            }
