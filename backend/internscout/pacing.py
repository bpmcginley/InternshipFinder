"""Workday requests, spaced out for each of its server groups.

Workday limits a caller by server group (wd1, wd5, ...), which every employer on that group shares.
The scan used to ask six boards at a time whichever group they were on, and the largest groups
refused nearly all of it. Now each group has its own queue, read by one thread, with a least time
between requests and a most requests per scan (PACES). A refused request is asked again after a
pause, so a board that was half read is not thrown away. REFUSALS_TO_STOP refusals in a row stop
the group for the run: its other boards are deferred (BoardDeferred), which is not a failure.

How to choose real numbers for PACES. They are starting guesses: nobody has measured how many
requests a group accepts. Read "throttle" and "pacing" in the ingest report of at least four scans,
and change one group at a time.
- A group missing from "throttle" was never refused, so its pace is safe. If "pacing" says it
  stopped for "requests" or "time", there is room: raise requests by half, or lower gap by a
  quarter, and look again.
- A group in "throttle" was refused. seconds_to_first_limit / requests_before_first_limit is the
  pace it stopped accepting, so gap has to be longer than that. If requests_before_first_limit is
  about the same in every scan whatever the gap, the limit is a count: set requests just below it.
- answered_after_first_limit near zero means pauses do not help, so the group wants fewer requests.
  A high number means it recovers, and a longer gap is worth trying first.
- retry_after is what the group itself asks for. It is always obeyed.
Two limits on any change. requests must stay below what a scan sent before pacing, about one for
each host and one for each board of the group (tests/test_pacing.py has the counts), and
gap * requests must fit in SCAN_SECONDS.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import threading
import time

import httpx

from .sources.common import BoardDeferred


@dataclass(frozen=True)
class Pace:
    gap: float  # least seconds from the start of one request to the start of the next
    requests: int | None = None  # most requests in one scan; None is no limit but the time


# STARTING NUMBERS, meant to be changed: see "How to choose real numbers" above. These are the
# groups that refused most of their boards in the four scans of December 24 and 25, 2026.
PACES = {
    "wd1.myworkdayjobs.com": Pace(gap=2.0, requests=600),
    "wd5.myworkdayjobs.com": Pace(gap=2.0, requests=600),
    "wd3.myworkdayjobs.com": Pace(gap=2.0, requests=360),
    "wd501.myworkdayjobs.com": Pace(gap=2.0, requests=200),
    "wd503.myworkdayjobs.com": Pace(gap=2.0, requests=200),
    "wd103.myworkdayjobs.com": Pace(gap=2.0, requests=200),
}
# Every other group answered normally with no spacing at all.
DEFAULT_PACE = Pace(gap=0.25)

# The ingest job is stopped at 45 minutes (.github/workflows/ingest.yml), and a stopped job
# publishes nothing. No board starts, and no Workday request is sent, after SCAN_SECONDS; no retry
# starts after RETRY_SECONDS more. The rest of the job took about three minutes in December 2026.
SCAN_SECONDS = 20 * 60
RETRY_SECONDS = 5 * 60

MOST_AT_ONCE = 6  # Workday requests in flight over all groups, as before pacing
REFUSALS_TO_STOP = 5  # refusals in a row before a group is left alone for the run
# Refusals of one request before its board gives up its turn. Fewer than REFUSALS_TO_STOP, or one
# board that refuses everybody would stop its group on every scan from the front of the queue.
REFUSALS_PER_REQUEST = 3
REFUSAL_PAUSE = 15.0  # seconds after a refusal, doubled for each one in a row


def retry_after(response: httpx.Response, now: datetime) -> float:
    """Seconds the Retry-After header asks for: 0 without one, infinity for one we cannot read."""
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return 0.0
    if value.isascii() and value.isdecimal():
        return float(value) if len(value) <= 10 else math.inf
    try:
        at = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return math.inf
    return (at - now).total_seconds() if at.tzinfo is not None else math.inf


class _Group:
    """One server group's progress. Only the thread that reads the group changes it."""

    def __init__(self, pace: Pace):
        self.pace = pace
        self.next_at = 0.0
        self.requests = self.started = self.refusals = 0
        self.stopped: str | None = None  # "refused", "requests" or "time"


class Pacer:
    """The clock of one pass over the boards, and the pace of each Workday group in it."""

    def __init__(self, seconds: float = SCAN_SECONDS, paces: dict[str, Pace] | None = None):
        self._until = time.monotonic() + seconds
        self._paces = PACES if paces is None else paces
        self._groups: dict[str, _Group] = {}
        self._lock = threading.Lock()  # for the dict; each _Group belongs to one thread
        self._slots = threading.BoundedSemaphore(MOST_AT_ONCE)

    def _group(self, name: str) -> _Group:
        with self._lock:
            return self._groups.setdefault(name, _Group(self._paces.get(name, DEFAULT_PACE)))

    def _stop(self, group: _Group, reason: str) -> BoardDeferred:
        group.stopped = reason
        return BoardDeferred(reason)

    def check_time(self) -> None:
        """Raise BoardDeferred when it is too late to start another board."""
        if time.monotonic() >= self._until:
            raise BoardDeferred("time")

    def start_board(self, name: str, most: int) -> None:
        """Raise BoardDeferred unless the group can still take the most requests a board needs.

        A board that does not fit stops its group, so a smaller one never overtakes it.
        """
        group = self._group(name)
        if group.stopped:
            raise BoardDeferred(group.stopped)
        pace = group.pace
        if pace.requests is not None and group.requests + most > pace.requests:
            raise self._stop(group, "requests")
        if max(time.monotonic(), group.next_at) + most * pace.gap > self._until:
            raise self._stop(group, "time")
        group.started += 1

    def send(self, name: str, request) -> httpx.Response:
        """Make one request when the group's turn comes, and again after a pause if refused."""
        group = self._group(name)
        for _ in range(REFUSALS_PER_REQUEST):
            response = self._send_once(group, request)
            if response.status_code != 429:
                group.refusals = 0
                return response
            pause = max(
                REFUSAL_PAUSE * 2**group.refusals,
                retry_after(response, datetime.now(timezone.utc)),
            )
            group.refusals += 1
            group.next_at = max(group.next_at, time.monotonic() + pause)
            if group.refusals >= REFUSALS_TO_STOP or group.next_at >= self._until:
                raise self._stop(group, "refused")
        raise BoardDeferred("refused")

    def _send_once(self, group: _Group, request) -> httpx.Response:
        if group.stopped:
            raise BoardDeferred(group.stopped)
        if group.pace.requests is not None and group.requests >= group.pace.requests:
            raise self._stop(group, "requests")
        if group.next_at >= self._until:
            raise self._stop(group, "time")
        time.sleep(max(0.0, group.next_at - time.monotonic()))
        with self._slots:
            now = time.monotonic()
            if now >= self._until:
                raise self._stop(group, "time")
            group.requests += 1
            group.next_at = now + group.pace.gap
            return request()

    def as_dict(self) -> dict:
        """Each group's pace and how far it got, by shared host name only. For the ingest report."""
        with self._lock:
            return {
                name: {
                    "gap": group.pace.gap,
                    "requests": group.requests,
                    "started": group.started,
                    "stopped": group.stopped,
                }
                for name, group in sorted(self._groups.items())
            }


class PacedClient:
    """The part of httpx.Client the Workday adapter uses, with every request sent by a Pacer."""

    def __init__(self, c, pacer: Pacer, group: str):
        self._c, self._pacer, self._group = c, pacer, group

    def get(self, *args, **kwargs) -> httpx.Response:
        return self._pacer.send(self._group, lambda: self._c.get(*args, **kwargs))

    def post(self, *args, **kwargs) -> httpx.Response:
        return self._pacer.send(self._group, lambda: self._c.post(*args, **kwargs))
