"""scan_boards: which failures age a board toward MAX_FAILS, and which get a second try."""

import json
from contextlib import nullcontext

import httpx
import pytest
from datetime import datetime, timezone
from internscout import discover, run_ingest
from internscout.discover import MAX_FAILS, record_result, scan_order
from internscout.ingest_metrics import IngestMetrics
from internscout.sources.common import RobotsDisallowed


def _status(code):
    req = httpx.Request("GET", "https://example.test/")
    return httpx.HTTPStatusError(str(code), request=req, response=httpx.Response(code, request=req))


def _reg(ats, n):
    return {ats: {f"t{i}": {"name": f"Co {i}", "fails": 0} for i in range(n)}}


def test_transient_failure_is_retried_and_counts_as_success(monkeypatch):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    calls = {}

    def fetch(c, co):
        tok = co["ats_token"]
        calls[tok] = calls.get(tok, 0) + 1
        if tok == "t0" and calls[tok] == 1:
            raise _status(429)
        return [{"title": f"Intern {tok}"}]

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 3)
    out = run_ingest.scan_boards(reg, workers=2, verbose=False)
    assert calls["t0"] == 2 and calls["t1"] == 1
    assert len(out) == 3
    assert all(e["fails"] == 0 for e in reg["fakeats"].values())


def test_a_dead_board_still_ages(monkeypatch):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    calls = {}

    def fetch(c, co):
        tok = co["ats_token"]
        calls[tok] = calls.get(tok, 0) + 1
        if tok == "t0":
            raise _status(404)  # not transient: no retry, and it ages
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 12)
    run_ingest.scan_boards(reg, workers=4, verbose=False)
    assert calls["t0"] == 1
    assert reg["fakeats"]["t0"]["fails"] == 1
    assert reg["fakeats"]["t1"]["fails"] == 0


def test_systemic_throttle_leaves_retry_budget_for_other_providers(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(run_ingest, "RETRY_MAX", 1)
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    def fetch(c, jobs, workers, **_):
        calls.append([ats for ats, _, _ in jobs])
        return {(ats, token): _status(429) if len(calls) == 1 else [] for ats, token, _ in jobs}

    monkeypatch.setattr(run_ingest, "_fetch_boards", fetch)
    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "a-throttled", None)
    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "z-transient", None)
    reg = _reg("a-throttled", 12) | _reg("z-transient", 1)
    run_ingest.scan_boards(reg)

    assert calls[1:] == [["z-transient"]]
    assert all(entry["fails"] == 0 for entry in reg["a-throttled"].values())
    assert "::warning title=Listing provider rate limited::a-throttled: 12 of 12" in capsys.readouterr().out


def test_provider_outages_do_not_repeat_or_displace_isolated_retries(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    def fetch(c, jobs, workers, **_):
        calls.append([ats for ats, _, _ in jobs])
        results = {}
        for ats, token, _ in jobs:
            if ats == "icims":
                results[ats, token] = _status(504)
            elif ats == "icims_site" and int(token[1:]) < 6:
                results[ats, token] = httpx.ConnectTimeout("slow")
            elif ats == "lever" and len(calls) == 1:
                results[ats, token] = httpx.ReadTimeout("slow")
            else:
                results[ats, token] = run_ingest.BoardItems([], complete=True)
        return results

    monkeypatch.setattr(run_ingest, "_fetch_boards", fetch)
    reg = _reg("icims", 12) | _reg("icims_site", 12) | _reg("lever", 1)
    completed = set()
    run_ingest.scan_boards(reg, completed_boards=completed)
    assert calls[1:] == [["lever"]]
    assert completed == {("icims_site", f"t{i}") for i in range(6, 12)} | {("lever", "t0")}
    assert all(entry["fails"] == 0 for boards in reg.values() for entry in boards.values())
    assert "icims_site: 6 of 12 boards had transient failures" in capsys.readouterr().out


def test_retry_after_only_allows_a_retry_within_the_existing_delay():
    now = datetime(2026, 11, 22, 16, 0, tzinfo=timezone.utc)
    error = _status(429)
    for value in ("120", "Sun, 22 Nov 2026 16:02:00 GMT", "invalid"):
        error.response.headers["Retry-After"] = value
        assert not run_ingest._can_retry_this_run(error, now)
    for value in ("10", "Sun, 22 Nov 2026 16:00:10 GMT"):
        error.response.headers["Retry-After"] = value
        assert run_ingest._can_retry_this_run(error, now)


def test_isolated_throttle_with_long_retry_after_does_not_age_the_board(monkeypatch):
    error = _status(429)
    error.response.headers["Retry-After"] = "120"
    calls = []

    def fetch(c, co):
        calls.append(co["ats_token"])
        raise error

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "isolated", fetch)
    reg = _reg("isolated", 1)
    run_ingest.scan_boards(reg, workers=1, verbose=False)
    assert calls == ["t0"]
    assert reg["isolated"]["t0"]["fails"] == 0


def test_an_ats_failing_on_most_boards_does_not_age_them(monkeypatch):
    """Workable failed 61 of 61 in CI while answering 200 from a laptop: that is a block, not 61 deaths."""
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)

    def fetch(c, co):
        if co["ats_token"] in ("t0", "t1"):
            return []
        raise _status(403)

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 12)
    run_ingest.scan_boards(reg, workers=4, verbose=False)
    assert all(e["fails"] == 0 for e in reg["fakeats"].values())


def test_robots_closed_boards_age_even_when_the_ats_is_systemic(monkeypatch):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)

    def fetch(c, co):
        raise RobotsDisallowed(co["ats_token"])

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 12)
    run_ingest.scan_boards(reg, workers=4, verbose=False)
    # was: every board at fails == 1, to be asked again on three more days. A robots.txt "no" is
    # final for now, so the board is marked to go at this run's prune (and kept out after it).
    assert all(e["fails"] == MAX_FAILS and e["closed"] for e in reg["fakeats"].values())


def test_the_second_look_counts_dead_boards_but_not_throttled_ones(monkeypatch):
    # verify_registry's second pass: every board it is handed failed, so the guard must be off.
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)

    def fetch(c, co):
        raise _status(429 if co["ats_token"] == "t0" else 404)

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 12)
    run_ingest.scan_boards(reg, workers=4, verbose=False, systemic_guard=False)
    assert reg["fakeats"]["t0"]["fails"] == 0, "a throttle says nothing about the board"
    assert all(e["fails"] == 1 for t, e in reg["fakeats"].items() if t != "t0")


def test_cause_names_status_or_error_type():
    assert run_ingest._cause(_status(429)) == "429"
    assert run_ingest._cause(httpx.ReadTimeout("slow")) == "ReadTimeout"
    assert run_ingest._transient(_status(503)) and run_ingest._transient(httpx.ReadTimeout("x"))
    assert not run_ingest._transient(_status(404)) and not run_ingest._transient(ValueError())


def test_success_records_last_ok():
    reg = _reg("greenhouse", 1)
    now = datetime(2026, 12, 26, 1, 35, 2, 987654, tzinfo=timezone.utc)
    record_result(reg, "greenhouse", "t0", True, now=now)
    assert reg["greenhouse"]["t0"]["last_ok"] == "2026-12-26T01:35:02+00:00"
    record_result(reg, "greenhouse", "t0", False)
    assert reg["greenhouse"]["t0"]["last_ok"] == "2026-12-26T01:35:02+00:00"


def test_scan_order_puts_unread_then_oldest_first():
    todo = [
        ("workday", "w", {"last_try": "2026-12-25T00:00:00+00:00"}),
        ("greenhouse", "a", {"last_try": "2026-12-25T13:00:00+00:00"}),
        ("greenhouse", "b", {}),
        ("greenhouse", "c", {"last_try": "2026-12-24T13:00:00+00:00"}),
        ("greenhouse", "d", {"last_try": "garbage"}),
        ("greenhouse", "e", {"fails": 2, "last_try": "2026-12-25T01:00:00+00:00"}),
    ]
    assert [tok for _, tok, _ in scan_order(todo)] == ["w", "b", "d", "c", "e", "a"]


def test_scan_order_puts_a_board_asked_since_behind_the_others():
    todo = [
        ("greenhouse", "given-up", {"last_asked": "2026-12-26T00:00:00+00:00"}),
        (
            "greenhouse",
            "both",
            {"last_try": "2026-12-20T00:00:00+00:00", "last_asked": "2026-12-25T06:00:00+00:00"},
        ),
        ("greenhouse", "read", {"last_try": "2026-12-25T00:00:00+00:00"}),
        ("greenhouse", "old-registry", {}),
        ("greenhouse", "broken", {"last_asked": 7}),
    ]
    order = [tok for _, tok, _ in scan_order(todo)]
    assert order == ["old-registry", "broken", "read", "both", "given-up"]


def test_scan_order_survives_a_last_try_of_the_wrong_shape():
    # A hand edit or a bad merge can leave a number, or a time with no zone on it.
    todo = [
        ("greenhouse", "zoned", {"last_try": "2026-12-25T00:00:00+00:00"}),
        ("greenhouse", "bare", {"last_try": "2026-12-24T00:00:00"}),
        ("greenhouse", "number", {"last_try": 20261223}),
    ]
    assert [tok for _, tok, _ in scan_order(todo)] == ["number", "bare", "zoned"]


def test_every_board_is_read_within_a_few_limited_runs(monkeypatch):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    run, calls = [0], [0]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 26, run[0], tzinfo=tz)

    monkeypatch.setattr(discover, "datetime", Clock)

    def fetch(c, co):
        calls[0] += 1
        if calls[0] > 3:
            raise _status(429)
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 10)
    for run[0] in range(4):
        calls[0] = 0
        run_ingest.scan_boards(reg, workers=1, verbose=False)
    assert all(e.get("last_ok") for e in reg["fakeats"].values())
    assert all(e["fails"] == 0 for e in reg["fakeats"].values())


def test_a_failed_board_is_tried_again_in_turn(monkeypatch):
    # Nine refusals in twelve mark the whole ATS as failing, so the 404 is never counted
    # against its board. It must still give up its place at the front.
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    run, calls, dead_answers = [0], [0], [0]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1 + run[0], 12, tzinfo=tz)

    monkeypatch.setattr(discover, "datetime", Clock)

    def fetch(c, co):
        calls[0] += 1
        if calls[0] > 3:
            raise _status(429)
        if co["ats_token"] == "t0":
            dead_answers[0] += 1
            raise _status(404)
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 12)
    for run[0] in range(8):
        calls[0] = 0
        run_ingest.scan_boards(reg, workers=1, verbose=False)
    assert 2 <= dead_answers[0] <= 3
    assert all(e.get("last_ok") for t, e in reg["fakeats"].items() if t != "t0")
    dead = reg["fakeats"]["t0"]
    assert dead["fails"] == 0 and "last_fail" not in dead and "last_ok" not in dead


def test_only_final_429s_are_reported_as_limited(monkeypatch):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    calls = {}

    def fetch(c, co):
        tok = co["ats_token"]
        calls[tok] = calls.get(tok, 0) + 1
        if tok == "t1" or (tok == "t0" and calls[tok] == 1):
            raise _status(429)
        if tok == "t2":
            raise _status(404)
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 4)
    limited = set()
    run_ingest.scan_boards(reg, workers=1, verbose=False, unread_boards=limited)
    assert calls["t0"] == 2 and calls["t1"] == 2
    assert limited == {("fakeats", "t1")}
    assert reg["fakeats"]["t0"].get("last_try")
    assert "last_try" not in reg["fakeats"]["t1"]


def test_scan_reports_throttling_and_coverage_without_naming_a_board(monkeypatch):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    seen = []

    def answer(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(429, headers={"Retry-After": "120"})

    monkeypatch.setattr(
        run_ingest,
        "client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(answer),
            event_hooks={"response": [lambda r: seen.append(r.status_code)]},
        ),
    )

    def fetch(c, co):
        base = "https://secret-tenant.wd5.myworkdayjobs.com"
        c.get(f"{base}/robots.txt")
        c.get(f"{base}/{co['ats_token']}").raise_for_status()

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    metrics = IngestMetrics()
    reg = {"fakeats": {"secret-token": {"name": "Secret Employer", "fails": 0}}}
    run_ingest.scan_boards(reg, workers=1, verbose=False, metrics=metrics)

    report = metrics.as_dict()
    group = report["throttle"]["wd5.myworkdayjobs.com"]
    assert group["requests"] == 2 and group["limited"] == 1
    assert group["retry_after"] == {"120": 1}
    assert report["coverage"] == {"fakeats": {"boards": 1, "fresh_48h": 0, "degraded": False}}
    assert seen == [404, 429], "a hook the client already had still runs"
    serialized = json.dumps(report)
    for private in ("secret-token", "secret-tenant", "Secret Employer"):
        assert private not in serialized


def test_scan_works_with_a_client_that_has_no_hooks(monkeypatch):
    monkeypatch.setattr(run_ingest, "client", lambda: nullcontext(object()))
    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", lambda c, co: [])
    metrics = IngestMetrics()
    run_ingest.scan_boards(_reg("fakeats", 1), workers=1, verbose=False, metrics=metrics)
    assert metrics.as_dict()["throttle"] == {}
    assert metrics.as_dict()["coverage"]["fakeats"]["fresh_48h"] == 1


def test_only_a_degraded_platform_gets_a_coverage_warning(monkeypatch, capsys):
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    def refused(c, co):
        raise _status(429)

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "a-refused", refused)
    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "z-healthy", lambda c, co: [])
    reg = _reg("a-refused", 60) | _reg("z-healthy", 60)
    run_ingest.scan_boards(reg, workers=4)

    warnings = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("::warning title=Listing coverage degraded::")
    ]
    assert warnings == [
        "::warning title=Listing coverage degraded::"
        "a-refused: 0 of 60 boards read in the last 48 hours."
    ]


def _scan_answering(monkeypatch, ats, n, answer):
    """Scan n boards where board i raises answer(i), or succeeds when that is None."""
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)

    def fetch(c, co):
        error = answer(int(co["ats_token"][1:]))
        if error:
            raise error
        return []

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, ats, fetch)
    reg, unread = _reg(ats, n), set()
    run_ingest.scan_boards(reg, workers=1, verbose=False, unread_boards=unread)
    stamped = {token for token, entry in reg[ats].items() if "last_try" in entry}
    return stamped, {token for _, token in unread}


def test_an_outage_takes_no_board_its_turn(monkeypatch):
    stamped, unread = _scan_answering(
        monkeypatch, "greenhouse", 12, lambda i: httpx.ReadTimeout("slow")
    )
    assert stamped == set()
    assert unread == {f"t{i}" for i in range(12)}


@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), _status(503)])
def test_one_failure_among_answers_is_a_turn_and_still_unread(monkeypatch, error):
    stamped, unread = _scan_answering(
        monkeypatch, "greenhouse", 12, lambda i: error if i == 0 else None
    )
    assert stamped == {f"t{i}" for i in range(12)}
    assert unread == {"t0"}


@pytest.mark.parametrize("timeouts,stamped_timeouts", [(1, True), (3, False)])
def test_refusals_do_not_count_as_the_platform_answering(monkeypatch, timeouts, stamped_timeouts):
    # Eight boards refused, then timeouts, one 404 and successes make up the other four or more.
    def answer(i):
        if i < 8:
            return _status(429)
        if i < 8 + timeouts:
            return httpx.ReadTimeout("slow")
        return _status(404) if i == 11 else None

    stamped, unread = _scan_answering(monkeypatch, "greenhouse", 12, answer)
    others = {f"t{i}" for i in range(8 + timeouts, 12)}
    slow = {f"t{i}" for i in range(8, 8 + timeouts)}
    assert stamped == others | (slow if stamped_timeouts else set())
    assert unread == {f"t{i}" for i in range(8)} | slow


@pytest.mark.parametrize("ats", ["greenhouse", "icims"])
def test_a_platform_that_forbids_most_boards_is_refusing_them(monkeypatch, ats):
    # Seven 403s and a 429 of twelve: a block on the caller, so no board had its turn.
    def answer(i):
        return _status(403) if i < 7 else _status(429) if i == 7 else None

    stamped, unread = _scan_answering(monkeypatch, ats, 12, answer)
    assert unread == {f"t{i}" for i in range(8)}
    assert stamped == {f"t{i}" for i in range(8, 12)}


def test_one_forbidden_board_is_still_a_failed_board(monkeypatch):
    stamped, unread = _scan_answering(
        monkeypatch, "greenhouse", 12, lambda i: _status(403) if i == 0 else None
    )
    assert stamped == {f"t{i}" for i in range(12)}
    assert unread == set()


def test_the_second_look_still_counts_forbidden_boards(monkeypatch):
    # Every board handed to it has failed, so their share says nothing about the platform.
    def fetch(c, co):
        raise _status(403)

    monkeypatch.setitem(run_ingest.BOARD_FETCHERS, "fakeats", fetch)
    reg = _reg("fakeats", 12)
    run_ingest.scan_boards(reg, workers=1, verbose=False, systemic_guard=False)
    assert all(e["fails"] == 1 for e in reg["fakeats"].values())


def test_an_outage_is_not_held_longer_outside_rationed_platforms(monkeypatch):
    def answer(i):
        return _status(429) if i == 0 else httpx.ReadTimeout("slow") if i == 1 else None

    _, unread = _scan_answering(monkeypatch, "icims", 12, answer)
    assert unread == {"t0"}
