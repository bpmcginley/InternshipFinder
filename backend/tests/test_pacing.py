"""Pacing of Workday requests: a queue, a gap and an allowance for each server group.

Everything here runs on the virtual clock in conftest.py and on fake transports.
"""

import json
import threading
from collections import Counter, defaultdict

import httpx
import pytest

from internscout import pacing, run_ingest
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


def _paced(clock, answers, takes=0.0, seconds=10_000, pace=Pace(2.0)):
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
    assert raw.at[-1] == 47, "an answer ends the pauses"


def test_retry_after_is_honoured_when_it_is_longer_than_our_own_pause(virtual_time):
    _, raw, c = _paced(virtual_time, [_answer(429, "90"), _answer(429, "1"), _answer(200)])
    c.get("/")
    assert raw.at == [0, 90, 120]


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


def test_a_board_that_cannot_be_finished_is_not_started(virtual_time):
    pacer, raw, c = _paced(virtual_time, [], pace=Pace(1.0, requests=10))
    pacer.start_board(GROUP, 6)
    for _ in range(5):
        c.get("/")
    with pytest.raises(BoardDeferred):
        pacer.start_board(GROUP, 6)
    # Boards stay in order: a smaller one further back does not take the turn.
    with pytest.raises(BoardDeferred):
        pacer.start_board(GROUP, 1)
    assert pacer.as_dict() == {
        GROUP: {"gap": 1.0, "requests": 5, "started": 1, "stopped": "requests"}
    }


def test_a_board_is_not_started_without_time_to_finish_it(virtual_time):
    pacer, _, _ = _paced(virtual_time, [], seconds=100, pace=Pace(2.0))
    pacer.start_board(GROUP, 50)
    virtual_time.now = 1.0
    with pytest.raises(BoardDeferred):
        pacer.start_board(GROUP, 50)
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
    assert report["pacing"]["wd5.myworkdayjobs.com"]["stopped"] == "refused"
    assert report["pacing"]["wd12.myworkdayjobs.com"]["stopped"] is None
    assert fake.times["wd12.myworkdayjobs.com"][-1] < 60, "nobody waited for wd5"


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


def test_a_group_is_read_over_a_few_scans_without_starving_a_board(monkeypatch, virtual_time):
    # One board always refuses. It must not keep the rest of its group from being read.
    fake = FakeWorkday(virtual_time)
    answer = fake.handle

    def handle(request):
        response = answer(request)
        return httpx.Response(429) if request.url.host.startswith("t0.") else response

    fake.handle = handle
    reg = _registry(wd103=60)
    for _ in range(6):
        virtual_time.now = 0.0
        common._ROBOTS.clear()
        _scan(monkeypatch, fake, reg)
    unread = [t for t, e in reg["workday"].items() if "last_ok" not in e]
    assert unread == ["t0|wd103|wd103-0"]


# Boards and boards plus hosts in each group, December 25, 2026. Before pacing, a scan asked every
# board whatever the group had answered: one robots.txt for each host and one search for each board.
MEASURED = {
    "wd1": (556, 1048),
    "wd5": (425, 811),
    "wd3": (204, 377),
    "wd12": (64, 124),
    "wd108": (38, 75),
    "wd501": (26, 49),
    "wd503": (24, 45),
    "wd103": (17, 33),
}
LARGE = ("wd1", "wd5", "wd3")
RATIONED_GROUPS = (*LARGE, "wd501", "wd503", "wd103")


def test_allowances_are_below_what_a_fully_refused_scan_used_to_send():
    allowed = {g: pacing.PACES[f"{g}.myworkdayjobs.com"].requests for g in RATIONED_GROUPS}
    for group in LARGE:
        assert allowed[group] < MEASURED[group][1]
    assert sum(allowed.values()) < sum(MEASURED[g][1] for g in RATIONED_GROUPS)


def _bucket(size, per_second):
    """A limit that lets a burst through and then so many requests a second."""
    level = {}

    def refuse(group, now, earlier):
        if group.split(".")[0] not in RATIONED_GROUPS:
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
    reg = _registry(**{group: MEASURED[group][0] for group in (*RATIONED_GROUPS, "wd12")})
    _, report, unread = _scan(monkeypatch, fake, reg)

    for group in RATIONED_GROUPS:
        host = f"{group}.myworkdayjobs.com"
        times, pace = fake.times[host], pacing.PACES[host]
        assert len(times) <= pace.requests
        assert all(b - a >= pace.gap - 1e-6 for a, b in zip(times, times[1:]))
    assert max(t[-1] for t in fake.times.values()) < pacing.SCAN_SECONDS
    counts = report["boards"]["workday"]
    assert counts.get("success", 0) + counts.get("deferred", 0) == len(reg["workday"])
    assert all(e["fails"] == 0 for e in reg["workday"].values())
    assert {t for t, e in reg["workday"].items() if "last_ok" not in e} <= unread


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


def test_a_retry_with_no_time_left_keeps_the_first_failure(monkeypatch, virtual_time):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    monkeypatch.setattr(run_ingest, "RETRY_WORKERS", 1)
    calls = Counter()

    def fetch(c, co):
        token = co["ats_token"]
        calls[token] += 1
        if token in ("t0", "t1"):
            if calls[token] == 2:
                virtual_time.now += pacing.RETRY_SECONDS
            raise httpx.ReadTimeout("slow")
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = {"fakeats": {f"t{i}": {"name": f"Co {i}", "fails": 0} for i in range(12)}}
    metrics = IngestMetrics()
    run_ingest.scan_boards(reg, workers=1, verbose=False, metrics=metrics)
    assert calls["t0"] == 2 and calls["t1"] == 1
    assert metrics.as_dict()["boards"]["fakeats"] == {
        "failed": 2,
        "success": 10,
        "returned": 0,
        "empty_success": 10,
    }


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


def test_the_most_a_board_can_cost_is_known(monkeypatch, virtual_time):
    monkeypatch.setattr(workday, "is_internship", lambda title: True)
    sent = []

    class Big:
        def post(self, url, headers=None, json=None):
            sent.append(url)
            rows = [
                {
                    "title": "Intern",
                    "externalPath": f"/{json['searchText']}/{i}",
                    "locationsText": "Boston, MA" if i < workday.MAX_DETAIL else "2 Locations",
                }
                for i in range(json["offset"], json["offset"] + json["limit"])
            ]
            return httpx.Response(
                200, json={"total": 9999, "jobPostings": rows}, request=httpx.Request("POST", url)
            )

        def get(self, url, headers=None, timeout=None):
            sent.append(url)
            return httpx.Response(404)

    co = {"name": "Big", "ats_token": "big|wd1|Big", "sector": "health"}
    workday.fetch_workday_board(Big(), co)
    assert len(sent) == workday.most_requests(co) == 121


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
