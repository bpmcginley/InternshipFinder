"""Pacing of Workday requests: a queue, a gap and an allowance for each server group.

Everything here runs on the virtual clock in conftest.py and on fake transports.
"""

import json
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from internscout import discover, pacing, run_ingest
from internscout.config import PROFILE
from internscout.ingest_metrics import IngestMetrics
from internscout.normalize import normalize, term_ok
from internscout.pacing import Pace, PacedClient, Pacer
from internscout.region import place_bare_cities
from internscout.sources import common, workday
from internscout.sources.common import BoardDeferred

GROUP = "wd5.myworkdayjobs.com"


@pytest.fixture(autouse=True)
def fresh_robots():
    common._ROBOTS.clear()
    yield
    common._ROBOTS.clear()


def _answer(status, retry_after=None):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return httpx.Response(status, headers=headers, request=httpx.Request("GET", "https://x.test/"))


class _Client:
    """Answers from a list, and notes when each request was made."""

    def __init__(self, clock, answers, takes=0.0):
        self.clock, self.answers, self.takes, self.at = clock, list(answers), takes, []

    def get(self, url, **kw):
        self.at.append(self.clock.now)
        self.clock.now += self.takes
        answer = self.answers.pop(0) if self.answers else _answer(200)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _paced(clock, answers, takes=0.0, seconds=10_000, pace=Pace(2.0, requests=1000)):
    pacer = Pacer(seconds, paces={GROUP: pace})
    raw = _Client(clock, answers, takes)
    return pacer, raw, PacedClient(raw, pacer, GROUP)


def test_requests_to_a_group_start_at_least_its_gap_apart(virtual_time):
    _, raw, c = _paced(virtual_time, [])
    for _ in range(4):
        c.get("/")
    assert raw.at == [0, 2, 4, 6]


def test_a_slow_answer_is_not_followed_by_a_second_wait(virtual_time):
    _, raw, c = _paced(virtual_time, [], takes=5.0)
    for _ in range(3):
        c.get("/")
    assert raw.at == [0, 5, 10]


def test_a_refused_request_is_asked_again_after_a_growing_pause(virtual_time):
    _, raw, c = _paced(virtual_time, [_answer(429), _answer(429), _answer(200)])
    assert c.get("/").status_code == 200
    assert raw.at == [0, 15, 45]
    c.get("/")
    assert raw.at[-1] == 45 + 2 * 1.5 * 1.5, "an answer ends the pauses, not the longer gap"


def test_retry_after_is_honoured_when_it_is_longer_than_our_own_pause(virtual_time):
    _, raw, c = _paced(virtual_time, [_answer(429, "90"), _answer(429, "1"), _answer(200)])
    c.get("/")
    assert raw.at == [0, 90, 120]


def test_each_refusal_lengthens_the_gap_for_the_rest_of_the_scan(virtual_time):
    pacer, raw, c = _paced(virtual_time, [_answer(429), _answer(200)] * 8, pace=Pace(3.0, 1000))
    c.get("/")
    c.get("/")
    c.get("/")
    assert pacer.as_dict()[GROUP]["final_gap"] == pytest.approx(3.0 * 1.5**3, abs=0.01)
    for _ in range(6):
        c.get("/")
    before = raw.at[-1]
    c.get("/")
    assert raw.at[-1] - before == pacing.LONGEST_GAP == 30
    assert pacer.as_dict()[GROUP] == {
        "gap": 3.0,
        "final_gap": 30.0,
        "requests": 18,
        "refused": 8,
        "started": 0,
        "stopped": None,
    }


def test_a_busy_server_is_left_alone_for_as_long_as_it_asks(virtual_time):
    _, raw, c = _paced(virtual_time, [_answer(503, "100"), _answer(503)])
    assert c.get("/").status_code == 503, "a 503 is not asked again for the same board"
    for _ in range(2):
        c.get("/")
    assert raw.at == [0, 100, 102]
    pacer, raw, c = _paced(virtual_time, [_answer(503, "99999")])
    assert c.get("/").status_code == 503
    with pytest.raises(BoardDeferred):
        c.get("/")
    assert len(raw.at) == 1 and pacer.as_dict()[GROUP]["stopped"] == "refused"


@pytest.mark.parametrize("value", ["5000", "99999999999", "soon", "Sun, 22 Nov 2099 16:02:00 GMT"])
def test_a_retry_after_the_scan_cannot_wait_for_stops_the_group(virtual_time, value):
    pacer, raw, c = _paced(virtual_time, [_answer(429, value)], seconds=1200)
    with pytest.raises(BoardDeferred):
        c.get("/")
    with pytest.raises(BoardDeferred):
        c.get("/")
    assert len(raw.at) == 1
    assert pacer.as_dict()[GROUP]["stopped"] == "refused"


def test_five_refusals_in_a_row_stop_the_group_for_the_run(virtual_time):
    pacer, raw, c = _paced(virtual_time, [_answer(429)] * 50)
    for _ in range(10):
        with pytest.raises(BoardDeferred):
            c.get("/")
    assert len(raw.at) == 5
    assert pacer.as_dict()[GROUP]["stopped"] == "refused"


def test_one_board_cannot_use_up_all_the_refusals(virtual_time):
    # A board that refuses everybody would otherwise hold the front of the queue and stop its
    # group on every scan.
    pacer, raw, c = _paced(virtual_time, [_answer(429)] * 3)
    with pytest.raises(BoardDeferred):
        c.get("/refuses-everybody")
    assert c.get("/next-board").status_code == 200
    assert len(raw.at) == 4
    assert pacer.as_dict()[GROUP]["stopped"] is None


def test_an_error_is_neither_a_refusal_nor_an_answer(virtual_time):
    slow = httpx.ReadTimeout("slow")
    answers = [_answer(429), _answer(429), _answer(429), slow, _answer(429), _answer(429)]
    pacer, raw, c = _paced(virtual_time, answers)
    with pytest.raises(BoardDeferred):
        c.get("/")
    with pytest.raises(httpx.ReadTimeout):
        c.get("/")
    with pytest.raises(BoardDeferred):
        c.get("/")
    assert len(raw.at) == 6 and pacer.as_dict()[GROUP]["stopped"] == "refused"


def test_a_board_is_not_started_without_room_for_a_usual_one(virtual_time):
    pacer, raw, c = _paced(virtual_time, [], pace=Pace(1.0, requests=pacing.BOARD_REQUESTS + 4))
    pacer.start_board(GROUP)
    for _ in range(5):
        c.get("/")
    for _ in range(2):
        with pytest.raises(BoardDeferred):
            pacer.start_board(GROUP)
    group = pacer.as_dict()[GROUP]
    assert (group["requests"], group["started"], group["stopped"]) == (5, 1, "requests")


def test_a_board_found_to_be_too_long_is_given_up_at_once(virtual_time):
    pacer, raw, c = _paced(virtual_time, [], pace=Pace(1.0, requests=30))
    pacer.start_board(GROUP)
    c.get("/")
    c.expect(29)
    with pytest.raises(BoardDeferred):
        c.expect(30)
    with pytest.raises(BoardDeferred):
        c.get("/")
    assert len(raw.at) == 1


def test_a_board_is_not_started_without_time_to_finish_it(virtual_time):
    pacer, _, _ = _paced(virtual_time, [], seconds=2 * pacing.BOARD_REQUESTS, pace=Pace(2.0))
    pacer.start_board(GROUP)
    virtual_time.now = 1.0
    with pytest.raises(BoardDeferred):
        pacer.start_board(GROUP)
    assert pacer.as_dict()[GROUP]["stopped"] == "time"


def test_no_request_is_sent_past_the_allowance_or_the_deadline(virtual_time):
    _, raw, c = _paced(virtual_time, [], pace=Pace(1.0, requests=3))
    for _ in range(3):
        c.get("/")
    with pytest.raises(BoardDeferred):
        c.get("/")
    assert len(raw.at) == 3
    _, raw, c = _paced(virtual_time, [], seconds=5, pace=Pace(2.0))
    for _ in range(3):
        c.get("/")
    with pytest.raises(BoardDeferred):
        c.get("/")
    assert len(raw.at) == 3


# ------------------------------------------------------------------ whole scans
class FakeWorkday:
    """Every Workday host at once. refuse(group, now, earlier) says whether to answer 429."""

    def __init__(self, clock, refuse=lambda group, now, earlier: False, rows=2, latency=0.24):
        self.clock, self.refuse, self.rows, self.latency = clock, refuse, rows, latency
        self.lock = threading.Lock()
        self.times = defaultdict(list)
        self.searched = defaultdict(list)
        self.live, self.peak = 0, 0

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        group = run_ingest.throttle_key(request.url.host)
        with self.lock:
            refused = self.refuse(group, self.clock.now, self.times[group])
            self.times[group].append(self.clock.now)
        self.clock.now += self.latency
        if refused:
            return httpx.Response(429)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.method == "GET":
            return httpx.Response(200, json={"jobPostingInfo": {"location": "Boston, MA"}})
        body = json.loads(request.content)
        site = request.url.path.split("/")[-2]
        if site not in self.searched[group]:
            self.searched[group].append(site)
        page = [
            {
                "title": "Software Intern",
                "externalPath": f"/job/{i}",
                "locationsText": "Boston, MA",
            }
            for i in range(body["offset"], min(self.rows, body["offset"] + body["limit"]))
        ]
        return httpx.Response(200, json={"total": self.rows, "jobPostings": page})


def _registry(**groups):
    return {
        "workday": {
            f"t{i}|{wd}|{wd}-{i}": {"name": f"Co {wd} {i}", "fails": 0}
            for wd, n in groups.items()
            for i in range(n)
        }
    }


def _scan(monkeypatch, fake, reg):
    monkeypatch.setattr(run_ingest, "client", fake.client)
    metrics, unread, completed = IngestMetrics(), set(), set()
    items = run_ingest.scan_boards(
        reg, verbose=False, metrics=metrics, unread_boards=unread, completed_boards=completed
    )
    return items, metrics.as_dict(), {token for _, token in unread}


def test_a_blocked_group_is_deferred_and_the_others_finish(monkeypatch, virtual_time):
    fake = FakeWorkday(virtual_time, refuse=lambda group, now, earlier: group.startswith("wd5."))
    reg = _registry(wd5=40, wd12=30)
    items, report, unread = _scan(monkeypatch, fake, reg)

    assert len(fake.times["wd5.myworkdayjobs.com"]) == 5
    blocked = {t for t in reg["workday"] if "|wd5|" in t}
    assert unread == blocked
    assert len(items) == 60
    for token, entry in reg["workday"].items():
        assert entry["fails"] == 0 and "last_fail" not in entry
        assert ("last_try" in entry) == (token not in blocked)
        assert ("last_ok" in entry) == (token not in blocked)
    assert report["boards"]["workday"]["deferred"] == 40
    assert report["boards"]["workday"]["success"] == 30
    assert "failed" not in report["boards"]["workday"]
    assert report["board_failures"] == []
    # Two boards were started, and only the first of the scan goes to the back.
    assert [t.split("|")[0] for t in blocked if "last_asked" in reg["workday"][t]] == ["t0"]
    assert report["pacing"]["wd5.myworkdayjobs.com"]["stopped"] == "refused"
    assert report["pacing"]["wd12.myworkdayjobs.com"]["stopped"] is None
    assert fake.times["wd12.myworkdayjobs.com"][-1] < 121, "nobody waited for wd5"


def test_a_group_is_read_in_scan_order(monkeypatch, virtual_time):
    fake = FakeWorkday(virtual_time)
    reg = _registry(wd12=5)
    for day, entry in enumerate(reversed(reg["workday"].values()), 1):
        entry["last_try"] = f"2026-12-{day:02}T00:00:00+00:00"
    _scan(monkeypatch, fake, reg)
    assert fake.searched["wd12.myworkdayjobs.com"] == [f"wd12-{i}" for i in (4, 3, 2, 1, 0)]


def test_a_group_has_one_request_in_flight(monkeypatch, virtual_time):
    live, peak, lock = Counter(), Counter(), threading.Lock()

    def fetch(c, co):
        group = co["ats_token"].split("|")[1]
        with lock:
            live[group] += 1
            peak[group] = max(peak[group], live[group])
        threading.Event().wait(0.01)
        with lock:
            live[group] -= 1
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "workday", fetch)
    _scan(monkeypatch, FakeWorkday(virtual_time), _registry(wd12=6, wd108=6))
    assert peak == {"wd12": 1, "wd108": 1}


def _days(monkeypatch, fake, reg, scans, virtual_time):
    """Scans six hours apart, with the registry's stamps and dates to match."""
    now = [datetime(2026, 12, 26, tzinfo=timezone.utc)]

    class Today(date):
        @classmethod
        def today(cls):
            return now[0].date()

    monkeypatch.setattr(discover, "date", Today)
    monkeypatch.setattr(discover, "_stamp", lambda when=None: now[0].isoformat(timespec="seconds"))
    unread = []
    for _ in range(scans):
        virtual_time.now = 0.0
        common._ROBOTS.clear()
        fake.times.clear()
        unread.append(_scan(monkeypatch, fake, reg)[2])
        now[0] += timedelta(hours=6)
    return unread


def _never_read(reg):
    return [t.split("|")[0] for t, e in reg["workday"].items() if "last_ok" not in e]


@pytest.mark.parametrize("refusers", [1, 2, 3])
def test_boards_that_always_refuse_do_not_block_their_group(monkeypatch, virtual_time, refusers):
    names = [f"t{i}" for i in range(refusers)]
    fake = FakeWorkday(virtual_time)
    answer = fake.handle

    def handle(request):
        response = answer(request)
        return httpx.Response(429) if request.url.host.split(".")[0] in names else response

    fake.handle = handle
    reg = _registry(wd103=17)
    _days(monkeypatch, fake, reg, 12, virtual_time)
    assert _never_read(reg) == names
    assert not any("last_try" in reg["workday"][f"{n}|wd103|wd103-{n[1:]}"] for n in names)


def test_a_front_board_longer_than_the_burst_does_not_block_its_group(monkeypatch, virtual_time):
    # Eight requests a scan are answered, and the front board needs more than that.
    fake = FakeWorkday(virtual_time, refuse=lambda group, now, earlier: len(earlier) >= 8)
    answer = fake.handle

    def handle(request):
        fake.rows = 200 if request.url.host.startswith("t0.") else 2
        return answer(request)

    fake.handle = handle
    reg = _registry(wd103=9)
    _days(monkeypatch, fake, reg, 8, virtual_time)
    assert _never_read(reg) == ["t0"]


@pytest.mark.parametrize("status", [403, 503])
def test_one_group_failing_for_days_loses_no_board(monkeypatch, virtual_time, status):
    fake = FakeWorkday(virtual_time)
    answer = fake.handle

    def handle(request):
        return httpx.Response(status) if ".wd3." in request.url.host else answer(request)

    fake.handle = handle
    # wd115 is too small for the ten-board minimum, but all of it fails.
    reg = _registry(wd3=12, wd115=4, wd12=20)
    failing = {t for t in reg["workday"] if "|wd12|" not in t}

    def both(request):
        host = request.url.host
        return httpx.Response(status) if ".wd115." in host else handle(request)

    fake.handle = both
    unread = _days(monkeypatch, fake, reg, 17, virtual_time)
    assert all(rows == failing for rows in unread)
    for token in failing:
        entry = reg["workday"][token]
        assert entry["fails"] == 0 and "last_fail" not in entry and "last_try" not in entry


def test_a_dead_board_in_a_working_group_still_ages(monkeypatch, virtual_time):
    fake = FakeWorkday(virtual_time)
    answer = fake.handle

    def handle(request):
        dead = request.url.host.startswith("t0.") and request.method == "POST"
        return httpx.Response(404) if dead else answer(request)

    fake.handle = handle
    reg = _registry(wd12=12, wd115=4)
    _scan(monkeypatch, fake, reg)
    assert [t for t, e in reg["workday"].items() if e["fails"]] == ["t0|wd12|wd12-0", "t0|wd115|wd115-0"]


@pytest.mark.parametrize("statuses, fails", [((404, 200), 1), ((503, 503), 0), ((403, 403), 0)])
def test_a_platform_is_judged_by_the_boards_it_was_asked_for(
    monkeypatch, virtual_time, statuses, fails
):
    # Twelve boards, and time for two of them.
    left = list(statuses)

    def fetch(c, co):
        virtual_time.now += pacing.SCAN_SECONDS / 2
        status = left.pop(0)
        if status != 200:
            raise httpx.HTTPStatusError("", request=None, response=httpx.Response(status))
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    monkeypatch.setattr(run_ingest, "RETRY_MAX", 0)
    reg = {"fakeats": {f"t{i}": {"name": f"Co {i}", "fails": 0} for i in range(12)}}
    run_ingest.scan_boards(reg, workers=1, verbose=False)
    assert not left
    assert reg["fakeats"]["t0"]["fails"] == fails


def _sent_before_pacing(reg, answer):
    """Requests the same boards took when a refusal just ended the board, as answered by answer."""
    sent = Counter()

    def handle(request):
        sent["n"] += 1
        return answer(sent["n"], request)

    common._ROBOTS.clear()
    with httpx.Client(transport=httpx.MockTransport(handle)) as c:
        for token, entry in reg["workday"].items():
            try:
                workday.fetch_workday_board(c, {"name": entry["name"], "ats_token": token})
            except httpx.HTTPStatusError:
                pass
    return sent["n"]


@pytest.mark.parametrize("group", ["wd12", "wd115"])
@pytest.mark.parametrize(
    "refuse",
    [
        lambda n: False,
        lambda n: n % 2 == 0,
        lambda n: n % 3 == 0,
        lambda n: n % 3 != 0,
        lambda n: n > 2,
        lambda n: n == 7,
        lambda n: n % 11 == 0,
    ],
    ids=["none", "2nd", "3rd", "2-of-3", "after-2", "one", "11th"],
)
def test_a_group_with_no_ceiling_of_its_own_is_not_sent_more_than_before(
    monkeypatch, virtual_time, group, refuse
):
    page = FakeWorkday(virtual_time, rows=2)

    def answer(n, request):
        return httpx.Response(429) if refuse(n) else page.handle(request)

    reg = _registry(**{group: 6})
    before = _sent_before_pacing(reg, answer)
    common._ROBOTS.clear()
    fake, sent = FakeWorkday(virtual_time), Counter()

    def handle(request):
        sent["n"] += 1
        return answer(sent["n"], request)

    fake.handle = handle
    _scan(monkeypatch, fake, reg)
    assert sent["n"] <= before


# Boards in each group, and the requests it was sent by the last scan before pacing, December 25,
# 2026 ("throttle" in its ingest report).
MEASURED = {
    "wd1": (557, 1116),
    "wd5": (425, 856),
    "wd3": (204, 408),
    "wd501": (26, 74),
    "wd503": (24, 59),
    "wd103": (17, 39),
}


# What the same scan would have sent if every request had been refused: the least it could send.
LEAST = {"wd1": 1094, "wd5": 843, "wd3": 397, "wd501": 51, "wd503": 45, "wd103": 33}


def test_no_group_may_be_sent_more_than_before_pacing():
    for group, (_, sent) in MEASURED.items():
        pace = pacing.PACES[f"{group}.myworkdayjobs.com"]
        assert pace.requests <= LEAST[group] < sent
        assert pace.requests * pace.gap <= pacing.SCAN_SECONDS


def _bucket(size, per_second):
    """A limit that lets a burst through and then so many requests a second."""
    level = {}

    def refuse(group, now, earlier):
        if group.split(".")[0] not in MEASURED:
            return False
        left, then = level.get(group, (size, 0.0))
        left = min(size, left + (now - then) * per_second)
        level[group] = (left - 1 if left >= 1 else left, now)
        return left < 1

    return refuse


@pytest.mark.parametrize(
    "refuse",
    [
        lambda group, now, earlier: False,
        lambda group, now, earlier: True,
        _bucket(60, 0.1),
        _bucket(60, 1.0),
        lambda group, now, earlier: len(earlier) % 2 == 0,
    ],
    ids=["open", "blocked", "slow-refill", "fast-refill", "every-other"],
)
def test_a_full_scan_stays_inside_its_time_and_its_requests(monkeypatch, virtual_time, refuse):
    # 100 rows a board: robots.txt, five pages and forty details, well over the usual board.
    fake = FakeWorkday(virtual_time, refuse=refuse, rows=100)
    reg = _registry(wd12=20, **{group: boards for group, (boards, _) in MEASURED.items()})
    _, report, unread = _scan(monkeypatch, fake, reg)

    for group in MEASURED:
        host = f"{group}.myworkdayjobs.com"
        times, pace = fake.times[host], pacing.PACES[host]
        assert len(times) <= pace.requests
        assert all(b - a >= pace.gap - 1e-6 for a, b in zip(times, times[1:]))
    assert max(t[-1] for t in fake.times.values()) < pacing.SCAN_SECONDS
    counts = report["boards"]["workday"]
    assert counts.get("success", 0) + counts.get("deferred", 0) == len(reg["workday"])
    assert all(e["fails"] == 0 for e in reg["workday"].values())
    assert {t for t, e in reg["workday"].items() if "last_ok" not in e} <= unread


def test_boards_longer_than_the_allowance_do_not_hold_up_their_group(monkeypatch, virtual_time):
    monkeypatch.setitem(pacing.PACES, "wd103.myworkdayjobs.com", Pace(3.0, requests=15))
    fake = FakeWorkday(virtual_time)
    answer = fake.handle

    def handle(request):
        fake.rows = 400 if request.url.host.startswith("t0.") else 2
        return answer(request)

    fake.handle = handle
    reg = _registry(wd103=3)
    _days(monkeypatch, fake, reg, 3, virtual_time)
    assert _never_read(reg) == ["t0"]


def test_a_long_board_that_was_not_first_gets_a_whole_allowance_next_time(
    monkeypatch, virtual_time
):
    monkeypatch.setitem(pacing.PACES, "wd103.myworkdayjobs.com", Pace(3.0, requests=33))
    fake = FakeWorkday(virtual_time)
    answer = fake.handle

    def handle(request):
        fake.rows = 300 if request.url.host.startswith("t5.") else 2
        return answer(request)

    fake.handle = handle
    reg = _registry(wd103=9)
    _days(monkeypatch, fake, reg, 1, virtual_time)
    assert "last_ok" not in reg["workday"]["t5|wd103|wd103-5"]
    _days(monkeypatch, fake, reg, 1, virtual_time)
    assert "last_ok" in reg["workday"]["t5|wd103|wd103-5"]


def test_equal_boards_share_a_group_that_answers_only_a_few_of_them(monkeypatch, virtual_time):
    # Eight requests a board and 18 answers a scan: two boards are read, and the third is refused
    # only because of them.
    fake = FakeWorkday(virtual_time, refuse=lambda group, now, earlier: len(earlier) >= 18, rows=6)
    reg = _registry(wd103=16)
    _days(monkeypatch, fake, reg, 10, virtual_time)
    assert _never_read(reg) == []


@pytest.mark.parametrize("dead", [1, 2, 3])
def test_failing_boards_ahead_of_one_that_never_fits_do_not_block_their_group(
    monkeypatch, virtual_time, dead
):
    monkeypatch.setitem(pacing.PACES, "wd103.myworkdayjobs.com", Pace(3.0, requests=16))
    fake = FakeWorkday(virtual_time)
    answer = fake.handle
    down = [f"t{i}" for i in range(dead)]

    def handle(request):
        name = request.url.host.split(".")[0]
        fake.rows = 400 if name == f"t{dead}" else 2
        response = answer(request)
        return httpx.Response(503) if name in down else response

    fake.handle = handle
    reg = _registry(wd103=8)
    _days(monkeypatch, fake, reg, 12, virtual_time)
    assert _never_read(reg) == [*down, f"t{dead}"]


def test_a_scan_of_dead_connections_ends_in_time(monkeypatch, virtual_time):
    fake = FakeWorkday(virtual_time)

    def handle(request):
        fake.times["all"].append(virtual_time.now)
        virtual_time.now += 25
        raise httpx.ConnectTimeout("slow")

    fake.handle = handle
    reg = _registry(**{group: boards for group, (boards, _) in MEASURED.items()})
    _, report, _ = _scan(monkeypatch, fake, reg)
    assert max(fake.times["all"]) < pacing.SCAN_SECONDS
    # Most boards were never reached, so an outage among those asked must not age them.
    assert all(e["fails"] == 0 for e in reg["workday"].values())


def test_an_outage_of_one_group_takes_no_board_its_turn(monkeypatch, virtual_time):
    fake = FakeWorkday(virtual_time)
    answer = fake.handle

    def handle(request):
        if ".wd5." in request.url.host:
            raise httpx.ConnectError("down")
        return answer(request)

    fake.handle = handle
    reg = _registry(wd5=4, wd12=20)
    _, _, unread = _scan(monkeypatch, fake, reg)
    assert unread == {t for t in reg["workday"] if "|wd5|" in t}
    assert all(("last_try" in e) == ("|wd12|" in t) for t, e in reg["workday"].items())


def test_a_board_with_no_time_left_is_deferred_on_any_platform(monkeypatch, virtual_time):
    asked = []

    def fetch(c, co):
        asked.append(co["ats_token"])
        virtual_time.now += pacing.SCAN_SECONDS / 2
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = {"fakeats": {f"t{i}": {"name": f"Co {i}", "fails": 0} for i in range(5)}}
    unread, metrics = set(), IngestMetrics()
    run_ingest.scan_boards(reg, workers=1, verbose=False, unread_boards=unread, metrics=metrics)
    assert asked == ["t0", "t1"]
    assert unread == {("fakeats", f"t{i}") for i in (2, 3, 4)}
    assert metrics.as_dict()["boards"]["fakeats"]["deferred"] == 3
    assert "last_try" not in reg["fakeats"]["t2"]


class SharedTime:
    """One clock for every thread, for scans of the shared pool with one worker."""

    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _flaky_scan(monkeypatch, first_pass, retry):
    """Twelve boards, of which t0 and t1 time out. The passes take the seconds given per failure."""
    clock = SharedTime()
    monkeypatch.setattr(pacing, "time", clock)
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    monkeypatch.setattr(run_ingest, "RETRY_WORKERS", 1)
    calls = Counter()

    def fetch(c, co):
        token = co["ats_token"]
        calls[token] += 1
        if token in ("t0", "t1"):
            clock.now += retry if calls[token] == 2 else first_pass
            raise httpx.ReadTimeout("slow")
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    # Last, so the time they take cannot leave the others without theirs.
    reg = {"fakeats": {f"t{i}": {"name": f"Co {i}", "fails": 0} for i in reversed(range(12))}}
    metrics = IngestMetrics()
    run_ingest.scan_boards(reg, workers=1, verbose=False, metrics=metrics)
    return calls, metrics.as_dict()["boards"]["fakeats"]


def test_a_retry_with_no_time_left_keeps_the_first_failure(monkeypatch):
    calls, counts = _flaky_scan(monkeypatch, first_pass=1, retry=pacing.CUTOFF_SECONDS)
    assert calls["t1"] == 2 and calls["t0"] == 1
    assert counts["failed"] == 2 and counts["success"] == 10 and "deferred" not in counts


def test_a_retry_cut_at_the_deadline_replaces_the_first_failure(monkeypatch):
    clock, calls = SharedTime(), Counter()
    monkeypatch.setattr(pacing, "time", clock)
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    monkeypatch.setattr(run_ingest, "client", lambda: httpx.Client(transport=transport))

    def fetch(c, co):
        calls[co["ats_token"]] += 1
        if co["ats_token"] != "t0":
            return []
        if calls["t0"] == 1:
            raise httpx.ReadTimeout("slow")
        c.get("https://x.test/list")
        clock.now = pacing.CUTOFF_SECONDS
        c.get("https://x.test/job")

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = {"fakeats": {f"t{i}": {"name": f"Co {i}", "fails": 0} for i in range(12)}}
    unread, metrics = set(), IngestMetrics()
    run_ingest.scan_boards(reg, workers=1, verbose=False, unread_boards=unread, metrics=metrics)
    assert calls["t0"] == 2
    assert unread == {("fakeats", "t0")}
    counts = metrics.as_dict()["boards"]["fakeats"]
    assert counts["deferred"] == 1 and "failed" not in counts
    entry = reg["fakeats"]["t0"]
    assert entry["fails"] == 0 and "last_try" not in entry and "last_asked" in entry


def test_no_retry_after_a_main_pass_that_overran(monkeypatch):
    calls, counts = _flaky_scan(
        monkeypatch, first_pass=pacing.CUTOFF_SECONDS - pacing.SCAN_SECONDS / 2, retry=1
    )
    assert calls["t1"] == 1 and calls["t0"] == 1
    assert counts["failed"] == 2


@pytest.mark.parametrize("workers", [1, 4])
def test_a_slow_board_on_any_platform_is_cut_off_and_not_called_complete(
    monkeypatch, virtual_time, workers
):
    # Every list is read whole, and then each job page hangs until it times out. The adapter
    # swallows those, and would have returned a complete board without its details.
    sent, lock = [], threading.Lock()

    def handle(request):
        with lock:
            sent.append(virtual_time.now)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if "Details" in request.url.path:
            virtual_time.now += 100
            raise httpx.ReadTimeout("slow")
        rows = [
            {
                "Id": str(i),
                "Title": "Software Intern",
                "PrimaryLocation": "Boston, MA, United States",
                "PrimaryLocationCountry": "US",
            }
            for i in range(40)
        ]
        return httpx.Response(
            200, json={"items": [{"TotalJobsCount": 40, "requisitionList": rows}]}
        )

    monkeypatch.setattr(
        run_ingest, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    reg = {"oracle": {f"h{i}.test|CX": {"name": f"Co {i}", "fails": 0} for i in range(4)}}
    unread, completed, metrics = set(), set(), IngestMetrics()
    items = run_ingest.scan_boards(
        reg,
        workers=workers,
        verbose=False,
        unread_boards=unread,
        completed_boards=completed,
        metrics=metrics,
    )
    assert max(sent) < pacing.CUTOFF_SECONDS
    assert items == [] and completed == set()
    assert unread == {("oracle", token) for token in reg["oracle"]}
    assert metrics.as_dict()["boards"]["oracle"]["deferred"] == 4
    assert all(e["fails"] == 0 and "last_try" not in e for e in reg["oracle"].values())
    asked = [t for t, e in reg["oracle"].items() if "last_asked" in e]
    # One thread's clock is not another's here, so how many boards were started can differ.
    assert 1 <= len(asked) <= workers, "only the boards that were started go to the back"


def test_the_time_before_the_scan_counts(monkeypatch, virtual_time):
    asked = []
    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", lambda c, co: asked.append(co) or [])
    reg = {"fakeats": {"t0": {"name": "Co", "fails": 0}}}
    run_ingest.scan_boards(reg, verbose=False, started=-pacing.SCAN_SECONDS)
    assert asked == []
    run_ingest.scan_boards(reg, verbose=False, started=1 - pacing.SCAN_SECONDS)
    assert len(asked) == 1


def test_a_real_clock_and_many_groups_end_on_time(monkeypatch):
    monkeypatch.setattr(pacing, "time", time)
    monkeypatch.setattr(pacing, "SCAN_SECONDS", 1.0)
    monkeypatch.setattr(pacing, "DEFAULT_PACE", Pace(0.01))
    monkeypatch.setattr(pacing, "BOARD_REQUESTS", 2)
    live, peak, lock = Counter(), Counter(), threading.Lock()

    def handle(request):
        group = run_ingest.throttle_key(request.url.host)
        with lock:
            for key in (group, "all"):
                live[key] += 1
                peak[key] = max(peak[key], live[key])
        time.sleep(0.05)
        with lock:
            live[group] -= 1
            live["all"] -= 1
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, json={"total": 0, "jobPostings": []})

    monkeypatch.setattr(
        run_ingest, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    reg = _registry(**{f"wd{g}": 30 for g in range(200, 212)})
    unread = set()
    began = time.monotonic()
    run_ingest.scan_boards(reg, verbose=False, unread_boards=unread)
    assert time.monotonic() - began < 4
    assert peak.pop("all") <= pacing.MOST_AT_ONCE
    assert len(peak) == 12 and set(peak.values()) == {1}
    read = {t for t, e in reg["workday"].items() if "last_ok" in e}
    assert read and unread and len(read) + len(unread) == 360


def test_the_shared_pool_starts_with_a_different_platform_each_scan(monkeypatch):
    order = []
    now = [datetime(2026, 12, 26, tzinfo=timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(run_ingest, "datetime", Clock)
    reg = {}
    for ats in ("a-ats", "b-ats", "c-ats"):
        monkeypatch.setitem(
            run_ingest.BOARD_FETCHERS, ats, lambda c, co, ats=ats: order.append(ats) or []
        )
        reg[ats] = {f"t{i}": {"name": f"Co {i}", "fails": 0} for i in range(2)}
    firsts = []
    for _ in range(3):
        order.clear()
        run_ingest.scan_boards(reg, workers=1, verbose=False)
        assert len(order) == 6 and [order[i] == order[i + 1] for i in (0, 2, 4)] == [True] * 3
        firsts.append(order[0])
        now[0] += timedelta(hours=6)
    assert set(firsts) == {"a-ats", "b-ats", "c-ats"}


def test_a_refused_workday_still_warns(monkeypatch, virtual_time, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    fake = FakeWorkday(virtual_time, refuse=lambda group, now, earlier: group.startswith("wd5."))
    monkeypatch.setattr(run_ingest, "client", fake.client)
    run_ingest.scan_boards(_registry(wd5=40, wd12=30))
    warnings = [x for x in capsys.readouterr().out.splitlines() if "rate limited" in x]
    assert warnings == [
        "::warning title=Listing provider rate limited::workday: 40 of 70 boards left for a later "
        "scan; 5 requests refused by wd5.myworkdayjobs.com."
    ]


def test_a_workday_board_is_asked_once_a_scan(monkeypatch, virtual_time):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    calls = Counter()

    def fetch(c, co):
        calls[co["ats_token"]] += 1
        raise httpx.ReadTimeout("slow")

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "workday", fetch)
    _scan(monkeypatch, FakeWorkday(virtual_time), _registry(wd12=1))
    assert set(calls.values()) == {1}


# ------------------------------------------------------------------ inside one board
def test_a_robots_file_we_never_got_to_ask_for_is_not_remembered_as_permission(virtual_time):
    pacer = Pacer(0)
    c = PacedClient(_Client(virtual_time, []), pacer, GROUP)
    with pytest.raises(BoardDeferred):
        workday.robots_allows(c, "acme|wd5|Careers")
    assert common._ROBOTS == {}


def test_a_board_cut_short_in_its_details_keeps_its_rows_and_counts_as_unread(
    monkeypatch, virtual_time
):
    # robots.txt, one search, one detail, and then refusals.
    fake = FakeWorkday(virtual_time, refuse=lambda group, now, earlier: len(earlier) >= 3, rows=4)
    reg = _registry(wd12=1)
    items, report, unread = _scan(monkeypatch, fake, reg)
    assert len(items) == 4
    assert unread == set(reg["workday"])
    assert "last_try" in reg["workday"]["t0|wd12|wd12-0"]
    assert report["boards"]["workday"] == {"success": 1, "returned": 4}
    assert report["board_scans"]["workday"]["stops"] == {"detail_throttle": 1}


class _TermBoard:
    """More in-region postings than the detail budget, a third of them for a term long over."""

    def __init__(self):
        year = max(year for _, year in PROFILE.terms)
        titles = [f"Data Intern, Summer {year}", "Finance Intern - Summer 2024", "Lab Intern"]
        places = ["Boston, MA", "Boston, MA", "Boston, MA", "2 Locations"]
        self.rows = [
            {
                "title": f"{titles[i % 3]} (Team {i})",
                "externalPath": f"/job/{i}",
                "locationsText": places[i % 4],
            }
            for i in range(3 * workday.MAX_DETAIL)
        ]
        self.rows.append({"title": "Art Intern", "locationsText": "Boston, MA"})
        self.details = []

    def post(self, url, headers=None, json=None):
        page = self.rows[json["offset"] : json["offset"] + json["limit"]]
        return httpx.Response(
            200,
            json={"total": len(self.rows), "jobPostings": page},
            request=httpx.Request("POST", url),
        )

    def get(self, url, headers=None, timeout=None):
        if url.endswith("robots.txt"):
            return httpx.Response(404)
        self.details.append(url)
        i = int(url.rsplit("/", 1)[1]) if "/job/" in url else 0
        info = {"location": "Boston, MA", "jobDescription": f"Pays $20 an hour. Team {i}."}
        if i % 4 == 3:
            info["additionalLocations"] = ["Hartford, CT"]
        return httpx.Response(200, json={"jobPostingInfo": info} if "/job/" in url else {})


def _accepted(items):
    place_bare_cities(items)
    rows = [normalize(item) for item in items]
    return [
        r
        for r in rows
        if r and term_ok(r["season"], r["year"]) and r["geo"]["in_region"]
    ]


def test_postings_no_detail_page_could_save_cost_no_request(monkeypatch):
    co = {"name": "Acme", "ats_token": "acme|wd12|Jobs", "sector": None}
    now = _TermBoard()
    rows = _accepted(workday.fetch_workday_board(now, co))

    monkeypatch.setattr(workday, "title_term_is_over", lambda title: False)
    before = _TermBoard()
    assert _accepted(workday.fetch_workday_board(before, dict(co))) == rows
    assert any("Hartford, CT" in r["locations"] for r in rows)
    assert not any("2024" in r["title"] for r in rows)
    assert set(now.details) < set(before.details)
    assert len(before.details) - len(now.details) >= 10
    # A posting without a path has no detail page to ask for.
    assert all("/job/" in url for url in now.details)
