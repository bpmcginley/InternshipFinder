"""Workday requests, spaced out for each of its server groups.

Workday limits a caller by server group (wd1, wd5, ...), which every employer on that group shares.
The scan used to ask six boards at a time whichever group they were on, and the largest groups
refused nearly all of it. Now each group has its own queue, read by one thread, with a least time
between requests and, for the groups that refuse, a most requests per scan (PACES). Every refusal
is followed by a pause and makes the group's gap longer for the rest of the scan. REFUSALS_TO_STOP
refusals in a row stop the group for the run: its other boards are deferred (BoardDeferred), which
is not a failure.

No group is sent more than it was before pacing. A group with a most requests has one no higher
than the least a scan could have sent it, so there a refused request can be asked again and a board
that was half read is not thrown away. Any other group is sent each request once, so it gets at
most one reading of each of its boards.

How to choose real numbers for PACES. The ones here come from a single scan, the last before pacing
(December 25, 2026), so they are still guesses. It did not space its requests at all, and no
group sent a Retry-After. The three largest groups refused within 0 to 7 requests and one second,
then let 27 to 93 more through over the rest of the scan. wd503 refused after 10 requests in 25
seconds, so 2.5 seconds apart was already too fast for it. The scan does not show what a group
accepts when it is asked slowly, or whether the limit is a rate or a count.

Read "throttle" and "pacing" in the ingest reports of at least four paced scans, and change one
group at a time.
- A group missing from "throttle" was never refused, so its pace is safe. If "pacing" says it
  stopped for "requests" or "time", there is room for a gap a quarter shorter.
- final_gap in "pacing" is the gap the scan ended with. If it is about the same in every scan, and
  few requests were refused after it was reached, it is close to a gap the group accepts.
- A group in "throttle" was refused. seconds_to_first_limit / requests_before_first_limit is a
  gap it did not accept, so gap has to be longer than that. If requests_before_first_limit is
  about the same in every scan whatever the gap, the limit is a count: set requests just below it.
- answered_after_first_limit near zero means pauses do not help, so the group wants fewer requests.
  A high number means it recovers, and a longer gap is worth trying first.
- retry_after is what the group itself asks for. It is always obeyed.
Two limits on any change. requests must stay below what a scan sent the group before pacing
(tests/test_pacing.py has the counts), and gap * requests must fit in SCAN_SECONDS.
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
    # Most requests in one scan. None is no number of its own: each request is sent only once.
    requests: int | None = None


# STARTING NUMBERS, meant to be changed: see "How to choose real numbers" above.
# The first six refused most of their boards in every scan measured. A scan before pacing sent them
# 1094, 843, 397, 51, 45 and 33 requests when every one was refused, which is the least it could
# send. The last three are small and were refused in one scan of five, so they are only slowed down.
PACES = {
    "wd1.myworkdayjobs.com": Pace(gap=3.0, requests=400),
    "wd5.myworkdayjobs.com": Pace(gap=3.0, requests=400),
    "wd3.myworkdayjobs.com": Pace(gap=3.0, requests=390),
    "wd501.myworkdayjobs.com": Pace(gap=3.0, requests=50),
    "wd503.myworkdayjobs.com": Pace(gap=3.0, requests=45),
    "wd103.myworkdayjobs.com": Pace(gap=3.0, requests=33),
    "wd115.myworkdayjobs.com": Pace(gap=3.0),
    "wd502.myworkdayjobs.com": Pace(gap=3.0),
    "wd504.myworkdayjobs.com": Pace(gap=3.0),
}
# Every other group answered every request with no spacing at all.
DEFAULT_PACE = Pace(gap=1.0)
# About what one board takes: robots.txt, three or four pages of results and five job pages, on
# average over the 195 boards that scan read. A board is not started with less room than this.
BOARD_REQUESTS = 10

# The ingest job is stopped at 45 minutes (.github/workflows/ingest.yml), and a stopped job
# publishes nothing. Both limits count from the start of the ingest process. No board starts, and no
# Workday request is sent, after SCAN_SECONDS. No board of any platform is retried or sent another
# request after CUTOFF_SECONDS. The rest of the job took about three minutes in December 2026.
SCAN_SECONDS = 20 * 60
CUTOFF_SECONDS = 25 * 60

MOST_AT_ONCE = 6  # Workday requests in flight over all groups, as before pacing
REFUSALS_TO_STOP = 5  # refusals in a row before a group is left alone for the run
# Refusals of one request before its board gives up its turn, in a group with a most requests. Fewer
# than REFUSALS_TO_STOP, or one board that refuses everybody would stop its whole group.
REFUSALS_PER_REQUEST = 3
REFUSAL_PAUSE = 15.0  # seconds after a refusal, doubled for each one in a row
SLOWER = 1.5  # what each refusal multiplies the group's gap by, for the rest of the scan
LONGEST_GAP = 30.0  # seconds, and as long as that gets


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
        self.gap = pace.gap
        self.next_at = 0.0
        self.requests = self.started = self.refused = 0
        self.refusals = 0  # in a row
        self.stopped: str | None = None  # "refused", "requests" or "time"


class Pacer:
    """The clock of one scan, retries included, and the pace of each Workday group in it.

    started is the time.monotonic() the limits count from, by default now.
    """

    def __init__(
        self,
        seconds: float | None = None,
        paces: dict[str, Pace] | None = None,
        started: float | None = None,
    ):
        started = time.monotonic() if started is None else started
        self._until = started + (SCAN_SECONDS if seconds is None else seconds)
        self._cutoff = started + CUTOFF_SECONDS
        self._paces = PACES if paces is None else paces
        self._groups: dict[str, _Group] = {}
        self._lock = threading.Lock()  # for the dict; each _Group belongs to one thread
        self._slots = threading.BoundedSemaphore(MOST_AT_ONCE)

    def _group(self, name: str) -> _Group:
        with self._lock:
            return self._groups.setdefault(name, _Group(self._paces.get(name, DEFAULT_PACE)))

    def _stop(self, group: _Group, reason: str) -> BoardDeferred:
        """Stop the group. A board there was too little left for keeps its place, unless it was the
        first of the scan: it will be nearer the front next time, and have more left for it."""
        group.stopped = reason
        late = BoardDeferred(reason)
        late.keeps_place = reason != "refused" and group.started > 1
        return late

    def _lacks(self, group: _Group, requests: int) -> str | None:
        """What the group is too short of to send this many more requests, if anything."""
        pace = group.pace
        if pace.requests is not None and group.requests + requests > pace.requests:
            return "requests"
        if max(time.monotonic(), group.next_at) + requests * group.gap > self._until:
            return "time"
        return None

    def check_time(self, retry: bool = False) -> None:
        """Raise BoardDeferred when it is too late to start another board, or to retry one."""
        if time.monotonic() >= (self._cutoff if retry else self._until):
            raise BoardDeferred("time")

    def timed(self, c) -> TimedClient:
        """The client for one board outside the Workday queues."""
        return TimedClient(c, self._cutoff)

    def start_board(self, name: str) -> None:
        """Raise BoardDeferred unless the group has room for one more board of the usual size."""
        group = self._group(name)
        if group.stopped:
            raise BoardDeferred(group.stopped)
        short = self._lacks(group, BOARD_REQUESTS)
        if short:
            raise self._stop(group, short)
        group.started += 1

    def expect(self, name: str, requests: int) -> None:
        """Raise BoardDeferred if the board being read is known to need more than there is left."""
        group = self._group(name)
        short = self._lacks(group, requests)
        if short:
            raise self._stop(group, short)

    def send(self, name: str, request) -> httpx.Response:
        """Make one request when the group's turn comes. In a group with a most requests, make it
        again after a pause if it is refused."""
        group = self._group(name)
        for _ in range(1 if group.pace.requests is None else REFUSALS_PER_REQUEST):
            response = self._send_once(group, request)
            asked_for = retry_after(response, datetime.now(timezone.utc))
            if response.status_code != 429:
                group.refusals = 0
                if response.status_code == 503 and asked_for > 0:
                    # The server is busy, and says for how long. The answer still ends the board.
                    group.refused += 1
                    group.next_at = max(group.next_at, time.monotonic() + asked_for)
                    if group.next_at >= self._until:
                        group.stopped = "refused"
                return response
            pause = max(REFUSAL_PAUSE * 2**group.refusals, asked_for)
            group.refused += 1
            group.refusals += 1
            group.gap = min(LONGEST_GAP, group.gap * SLOWER)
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
            group.next_at = now + group.gap
            return request()

    def as_dict(self) -> dict:
        """Each group's pace and how far it got, by shared host name only. For the ingest report."""
        with self._lock:
            return {
                name: {
                    "gap": group.pace.gap,
                    "final_gap": round(group.gap, 2),
                    "requests": group.requests,
                    "refused": group.refused,
                    "started": group.started,
                    "stopped": group.stopped,
                }
                for name, group in sorted(self._groups.items())
            }


class TimedClient:
    """The part of httpx.Client the adapters use, for one board: it sends nothing after the cutoff.

    Adapters go on without a job page they could not get, so a board can come back looking whole
    after it was cut. cut says that it was (see run_ingest._fetch_board).
    """

    def __init__(self, c, cutoff: float):
        self._c, self._cutoff, self.cut = c, cutoff, False

    def _check(self) -> None:
        if time.monotonic() >= self._cutoff:
            self.cut = True
            raise BoardDeferred("time")

    def get(self, *args, **kwargs) -> httpx.Response:
        self._check()
        return self._c.get(*args, **kwargs)

    def post(self, *args, **kwargs) -> httpx.Response:
        self._check()
        return self._c.post(*args, **kwargs)


class PacedClient:
    """The part of httpx.Client the Workday adapter uses, with every request sent by a Pacer.

    expect() is extra: the adapter calls it when it learns how many more requests a board needs.
    """

    def __init__(self, c, pacer: Pacer, group: str):
        self._c, self._pacer, self._group = c, pacer, group

    def get(self, *args, **kwargs) -> httpx.Response:
        return self._pacer.send(self._group, lambda: self._c.get(*args, **kwargs))

    def expect(self, requests: int) -> None:
        self._pacer.expect(self._group, requests)

    def post(self, *args, **kwargs) -> httpx.Response:
        return self._pacer.send(self._group, lambda: self._c.post(*args, **kwargs))
