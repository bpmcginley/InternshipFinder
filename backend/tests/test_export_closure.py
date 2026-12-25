"""Offline: the published site follows the same scan evidence the database closes by.

CI rebuilds its database every run, so whether a missing posting stays on the site is decided by
export_static's carry rules. These tests drive run_ingest.main end to end (fake Workday API, a new
SQLite database per run, the previous export on disk) and check that a board read to its end loses
its missing roles while a failed or capped board keeps them carried, as before.
"""

import json
import sys
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from internscout import discover, export_static, pipeline, role_index, run_ingest
from internscout.db import Base
from internscout.export_static import carry_open_boards, carry_search_finds, previous_export
from internscout.scan_evidence import employers_covered
from internscout.sources import common

TOKEN = "acme|wd1|Careers"
ROLES = [
    "Software Engineer Intern",
    "Data Science Intern",
    "Mechanical Engineering Intern",
    "Finance Intern",
]


def test_houseai_rows_are_not_carried_without_fresh_eligibility(tmp_path):
    previous = [
        {
            "company_name": "House AI",
            "ats": "direct",
            "stage": ["internship"],
            "title": title,
            "status": "open",
            "apply_url": f"https://www.houseaiapp.com/careers/role-{index}/apply",
            "last_seen": "2026-11-30T20:00:00Z",
            "via_search": True,
        }
        for index, title in enumerate(ROLES)
    ]
    listings = []
    today = date(2026, 12, 1)
    assert carry_open_boards(listings, str(tmp_path), today=today, prev=previous) == 0
    assert carry_search_finds(listings, str(tmp_path), today=today, prev=previous) == 0
    assert listings == []


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    common._ROBOTS.clear()
    monkeypatch.setattr(run_ingest, "RETRY_PAUSE", 0)
    monkeypatch.setattr(sys, "argv", ["run_ingest", "--ats"])
    for name in (
        "seed_registry",
        "discover",
        "probe_boards",
        "label_boards",
        "label_sectors",
        "prune",
        "refused_count",
    ):
        monkeypatch.setattr(run_ingest, name, lambda *a: 0)
    for name in ("save_registry", "save_cache"):
        monkeypatch.setattr(run_ingest, name, lambda *a: None)
    yield
    common._ROBOTS.clear()


def fake_workday(titles, mode="complete"):
    def handle(request):
        if request.method != "POST":
            return httpx.Response(404)  # no robots.txt, no detail pages
        if mode == "failed":
            return httpx.Response(503)
        if mode == "limited":
            return httpx.Response(429)
        body = json.loads(request.content)
        rows = list(titles) if body["searchText"] == "intern" else []
        if mode == "capped" and body["searchText"] == "intern":
            rows += ["Internal Audit Manager"] * 500  # the read stops early, before the total
        off, lim = body["offset"], body["limit"]
        page = [
            {
                "title": t,
                "externalPath": f"/job/Boston/{t.replace(' ', '-')}_R{i}",
                "locationsText": (
                    "2 Locations"
                    if mode == "detail_failed" or (mode == "one_detail_failed" and i == 0)
                    else "Boston, MA"
                ),
            }
            for i, t in enumerate(rows[off : off + lim], off)
        ]
        return httpx.Response(
            200,
            json={"total": len(rows), "jobPostings": page}
            if off == 0
            else {"total": 0, "jobPostings": page},
        )

    return handle


def ingest(
    monkeypatch,
    tmp_path,
    run_no,
    titles,
    mode="complete",
    community=None,
    registry=None,
    handler=None,
):
    """One CI run: a new database, the boards answering as told, then the export.

    The registry is the one Workday board unless a test gives its own, with a handler for it."""
    engine = create_engine(f"sqlite:///{tmp_path / f'run{run_no}.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    for mod in (pipeline, export_static):
        monkeypatch.setattr(mod, "SessionLocal", sessions)
        monkeypatch.setattr(mod, "init_db", lambda: None)
    if registry is None:
        registry = {"workday": {TOKEN: {"name": "Acme", "fails": 0}}}
    monkeypatch.setattr(run_ingest, "load_registry", lambda: registry)
    monkeypatch.setattr(
        run_ingest,
        "client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler or fake_workday(titles, mode))),
    )
    out = tmp_path / "site"
    if community is not None:
        monkeypatch.setattr(run_ingest, "fetch_github_lists", lambda **kw: community)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_ingest", "--lists" if community is not None else "--ats", "--export", str(out)],
    )
    run_ingest.main()
    engine.dispose()
    published = {x["title"]: x for x in previous_export(str(out)) if x.get("status") == "open"}
    report = json.loads((out / "ingest-report.json").read_text(encoding="utf-8"))
    return published, report


def test_a_role_gone_from_a_fully_scanned_workday_board_leaves_the_site(monkeypatch, tmp_path):
    published, _ = ingest(monkeypatch, tmp_path, 1, ROLES)
    assert set(published) == set(ROLES)
    # Three of four roles closed. Before, that read as a collapsed fetch and all three were carried.
    published, report = ingest(monkeypatch, tmp_path, 2, ROLES[:1])
    assert set(published) == {ROLES[0]}
    assert report["export"]["held"] == 0
    assert report["boards"]["workday"]["complete"] == 1


def test_the_same_board_failing_keeps_its_roles_carried(monkeypatch, tmp_path):
    ingest(monkeypatch, tmp_path, 1, ROLES)
    published, report = ingest(monkeypatch, tmp_path, 2, [], mode="failed")
    assert set(published) == set(ROLES)
    assert all(x.get("carried") for x in published.values())
    assert report["export"]["held"] == 4


def test_a_role_closed_while_its_board_was_limited_leaves_on_the_next_read(monkeypatch, tmp_path):
    ingest(monkeypatch, tmp_path, 1, ROLES[:2])
    # Two roles is below the collapse floor, so only the refusal itself can hold them.
    published, report = ingest(monkeypatch, tmp_path, 2, [], mode="limited")
    assert set(published) == set(ROLES[:2])
    assert report["export"]["held"] == 2
    published, _ = ingest(monkeypatch, tmp_path, 3, ROLES[:1])
    assert set(published) == {ROLES[0]}


def test_a_role_stays_while_its_board_is_deferred_and_leaves_when_it_is_read(monkeypatch, tmp_path):
    # Beta has one role, so nothing but the deferral can hold it. In run 2 the group stops
    # answering during Acme's turn, and Beta is never asked.
    beta = "beta|wd1|Jobs"
    asked = []

    def run(run_no, beta_roles, refuse=False):
        def handle(request):
            asked.append((run_no, request.url.host.split(".")[0]))
            if refuse:
                return httpx.Response(429, headers={"Retry-After": "86400"})
            roles = beta_roles if request.url.host.startswith("beta.") else ROLES[:2]
            return fake_workday(roles)(request)

        registry = {
            "workday": {
                TOKEN: {"name": "Acme", "fails": 0},
                beta: {"name": "Beta", "fails": 0},
            }
        }
        return ingest(monkeypatch, tmp_path, run_no, [], registry=registry, handler=handle)

    published, _ = run(1, [ROLES[2]])
    assert set(published) == set(ROLES[:3])
    common._ROBOTS.clear()
    published, report = run(2, [], refuse=True)
    assert [host for n, host in asked if n == 2] == ["acme"]
    assert set(published) == set(ROLES[:3])
    assert report["boards"]["workday"] == {"deferred": 2, "returned": 0}
    assert report["export"]["held"] == 3
    published, _ = run(3, [])
    assert set(published) == set(ROLES[:2])


def test_a_capped_scan_is_not_evidence_and_keeps_the_carry(monkeypatch, tmp_path):
    ingest(monkeypatch, tmp_path, 1, ROLES)
    published, report = ingest(monkeypatch, tmp_path, 2, ROLES[:1], mode="capped")
    assert set(published) == set(ROLES)
    assert {t for t, x in published.items() if x.get("carried")} == set(ROLES[1:])
    assert "complete" not in report["boards"]["workday"]


def test_a_fully_scanned_empty_board_empties_on_the_site(monkeypatch, tmp_path):
    ingest(monkeypatch, tmp_path, 1, ROLES)
    published, _ = ingest(monkeypatch, tmp_path, 2, [])
    assert published == {}


@pytest.mark.parametrize("mode,held", [("detail_failed", 4), ("one_detail_failed", 1)])
def test_observed_postings_survive_detail_failure_even_without_board_collapse(
    monkeypatch, tmp_path, mode, held
):
    before, _ = ingest(monkeypatch, tmp_path, 1, ROLES)
    assert all(row["scan_sources"] == ["workday"] for row in before.values())
    after, report = ingest(monkeypatch, tmp_path, 2, ROLES, mode=mode)
    assert set(after) == set(ROLES)
    assert report["export"]["held"] == held
    assert report["boards"]["workday"]["complete"] == 1
    for title, row in after.items():
        if row.get("carried"):
            assert row["last_seen"] == before[title]["last_seen"]


def test_observed_metadata_failure_does_not_save_genuinely_absent_roles(
    monkeypatch, tmp_path, capsys
):
    ingest(monkeypatch, tmp_path, 1, ROLES)
    after, report = ingest(monkeypatch, tmp_path, 2, ROLES[:2], mode="detail_failed")
    assert set(after) == set(ROLES[:2])
    assert report["export"]["held"] == 2
    assert "[export] 2 listings from the last export left the site" in capsys.readouterr().out


@pytest.mark.parametrize("count", [1, 4])
def test_community_only_roles_survive_keyword_scan_in_fresh_database(monkeypatch, tmp_path, count):
    raw = [
        {
            "company_name": "Acme",
            "title": f"Summer Analyst {i}",
            "locations": ["Boston, MA"],
            "source": "vanshb03",
            "url": f"https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Analyst_R{i}",
        }
        for i in range(count)
    ]
    before, _ = ingest(monkeypatch, tmp_path, 1, [], community=raw)
    assert len(before) == count
    assert all(row["scan_sources"] == [] for row in before.values())
    after, report = ingest(monkeypatch, tmp_path, 2, [])
    assert set(after) == set(before)
    assert report["export"]["held"] == count


def test_a_full_board_scan_still_closes_community_only_finds():
    from datetime import date

    prev = [_row(1, "https://boards.greenhouse.io/acme/jobs/1", ats="greenhouse", scan_sources=[])]
    rows = []
    assert (
        carry_open_boards(
            rows,
            "unused",
            today=date(2026, 10, 18),
            prev=prev,
            completed_boards={("greenhouse", "acme")},
        )
        == 0
    )
    assert export_static.closed_by_scan(rows, prev, {("greenhouse", "acme")}) == 1


def test_scope_unknown_in_legacy_export_is_retained_but_not_counted_closed():
    from datetime import date

    row = _row(1, "https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Intern_R1")
    row.pop("scan_sources")
    rows = []
    evidence = {("workday", TOKEN)}
    assert (
        carry_open_boards(
            rows, "unused", today=date(2026, 10, 18), prev=[row], completed_boards=evidence
        )
        == 1
    )
    assert export_static.closed_by_scan([], [row], evidence) == 0


def test_raw_observations_match_locale_and_tracking_variants():
    from datetime import date

    url = "https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Intern_R1"
    row = _row(1, url)
    observed = {url.replace("/Careers/", "/en-US/Careers/") + "?source=community"}
    evidence = {("workday", TOKEN)}
    assert (
        carry_open_boards(
            [],
            "unused",
            today=date(2026, 10, 18),
            prev=[row],
            completed_boards=evidence,
            observed_urls=observed,
        )
        == 1
    )
    assert export_static.closed_by_scan([], [row], evidence, observed_urls=observed) == 0


# Unit level: the carry rules with and without evidence.


def _row(i, url, **over):
    row = {
        "id": str(i),
        "apply_url": url,
        "ats": "workday",
        "company_name": "Acme",
        "status": "open",
        "first_seen": "2026-10-16T00:00:00+00:00",
        "last_seen": "2026-10-18T00:00:00+00:00",
        "regions": [],
        "state": "MA",
        "title": f"Software Engineer Intern {i}",
        "stage": ["internship"],
        "scan_sources": [] if over.get("via_search") else ["workday"],
    }
    row.update(over)
    return row


def _workday_prev():
    return [
        _row(i, f"https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Intern_R{i}")
        for i in range(5)
    ]


def test_carry_skips_a_board_with_evidence_and_keeps_others():
    from datetime import date

    prev = _workday_prev() + [
        _row(10 + i, f"https://other.wd5.myworkdayjobs.com/Jobs/job/X_R{i}", company_name="Other")
        for i in range(4)
    ]
    listings = [dict(prev[0])]
    held = carry_open_boards(
        listings,
        "unused",
        today=date(2026, 10, 18),
        prev=prev,
        completed_boards={("workday", "ACME|wd1|Careers")},
    )
    assert held == 4  # Other's four, which no complete scan vouched for
    assert {x["company_name"] for x in listings if x.get("carried")} == {"Other"}
    listings = [dict(prev[0])]
    assert carry_open_boards(listings, "unused", today=date(2026, 10, 18), prev=prev) == 8


def test_search_finds_drop_only_on_full_list_evidence():
    from datetime import date

    gh = _row(1, "https://boards.greenhouse.io/acme/jobs/1", ats="greenhouse", via_search=True)
    wd = _row(
        2, "https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Analyst_R2", via_search=True
    )
    evidence = {("greenhouse", "acme"), ("workday", TOKEN)}
    listings = []
    held = carry_search_finds(
        listings, "unused", today=date(2026, 10, 18), prev=[gh, wd], completed_boards=evidence
    )
    # Greenhouse lists the whole board, so the search find is gone. A Workday keyword search may
    # never have asked for the title a search engine found, so that one is still carried.
    assert held == 1 and listings[0]["apply_url"] == wd["apply_url"]


@pytest.mark.parametrize("carry", [carry_open_boards, carry_search_finds])
def test_held_roles_recheck_foreign_locations_and_keep_valid_alternatives(carry):
    prev = _workday_prev()
    foreign = {"loc": "NL - Amsterdam, Netherlands", "kind": "canada", "state": "NL"}
    domestic = {"loc": "Boston, MA", "kind": "new_england", "state": "MA"}
    for row in prev:
        row.update(via_search=True, regions=[foreign], state="NL")
    prev[0]["regions"].append(domestic)
    prev[1]["regions"] = [{"loc": "St. John's, NL, Canada", "kind": "canada", "state": "NL"}]
    listings = []
    assert carry(listings, "unused", today=date(2026, 10, 18), prev=prev) == 2
    assert listings[0]["regions"] == [domestic]
    assert listings[0]["state"] == "MA"
    assert listings[1]["regions"] == prev[1]["regions"]
    assert prev[0]["regions"] == [foreign, domestic]


def _greenhouse_row(last_seen):
    return _row(
        1,
        "https://boards.greenhouse.io/acme/jobs/1",
        ats="greenhouse",
        scan_sources=["greenhouse"],
        last_seen=last_seen,
    )


def _carried(row, limited):
    listings = []
    carry_open_boards(
        listings, "unused", today=date(2026, 10, 18), prev=[row], unread_boards=limited
    )
    return [x["apply_url"] for x in listings]


def test_a_small_board_that_was_rate_limited_keeps_its_roles():
    row = _greenhouse_row("2026-10-17T00:00:00+00:00")
    assert _carried(row, {("greenhouse", "Acme")}) == [row["apply_url"]]
    assert _carried(row, set()) == []
    assert _carried(row, {("greenhouse", "other")}) == []


@pytest.mark.parametrize(
    "last_seen,limited,kept",
    [
        ("2026-10-09", True, True),
        ("2026-10-08", True, False),
        ("2026-10-17", False, True),
        ("2026-10-16", False, False),
    ],
)
def test_rows_on_an_unread_board_are_held_ten_days_and_others_two(last_seen, limited, kept):
    # The day a row was last seen is its first. Five roles, so the collapse rule would hold the
    # board either way and only age decides.
    prev = _workday_prev()
    for row in prev:
        row["last_seen"] = f"{last_seen}T00:00:00+00:00"
    listings = []
    carry_open_boards(
        listings,
        "unused",
        today=date(2026, 10, 18),
        prev=prev,
        unread_boards={("workday", TOKEN)} if limited else set(),
    )
    assert len(listings) == (len(prev) if kept else 0)


def _seen_days_ago(tmp_path, days):
    """Move every published row's last sighting back, as if the scans since had not seen it."""
    then = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    for path in (tmp_path / "site" / "listings").glob("*.json"):
        rows = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(rows, list):
            for row in rows:
                row["last_seen"] = then
            path.write_text(json.dumps(rows), encoding="utf-8")


def _gone(request):
    return httpx.Response(404)


@pytest.mark.parametrize(
    "days,mode,handler,kept",
    [
        (9, "limited", None, ROLES),
        (10, "limited", None, []),
        # The board answered, and the answer was that it is not there.
        (1, "complete", _gone, ROLES),
        (2, "complete", _gone, []),
    ],
    ids=["unread-day-10", "unread-day-11", "dead-day-2", "dead-day-3"],
)
def test_only_a_board_that_was_not_read_gets_the_longer_hold(
    monkeypatch, tmp_path, days, mode, handler, kept
):
    ingest(monkeypatch, tmp_path, 1, ROLES)
    _seen_days_ago(tmp_path, days)
    published, _ = ingest(monkeypatch, tmp_path, 2, [], mode=mode, handler=handler)
    assert set(published) == set(kept)


def test_a_complete_read_closes_a_missing_role_however_long_it_was_held(monkeypatch, tmp_path):
    ingest(monkeypatch, tmp_path, 1, ROLES)
    _seen_days_ago(tmp_path, 8)
    published, _ = ingest(monkeypatch, tmp_path, 2, [], mode="limited")
    assert set(published) == set(ROLES)
    published, _ = ingest(monkeypatch, tmp_path, 3, ROLES[:1])
    assert set(published) == {ROLES[0]}


def _held_nine_days_later(row, listings):
    return carry_open_boards(
        listings, "unused", today=date(2026, 10, 18), prev=[row], unread_boards={("workday", TOKEN)}
    )


def test_a_held_role_still_shows_that_its_deadline_has_passed():
    row = _row(
        1,
        "https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Intern_R1",
        id="0123456789abcdef",
        last_seen="2026-10-09T00:00:00+00:00",
        insights={"deadline": "2026-10-12"},
    )
    listings = []
    assert _held_nine_days_later(row, listings) == 1
    # The dashboard marks and filters a passed deadline from this field.
    assert listings[0]["insights"] == {"deadline": "2026-10-12"}
    assert not role_index.qualifies(listings[0], "2026-10-18")
    listings[0]["insights"] = {"deadline": "2026-10-18"}
    assert role_index.qualifies(listings[0], "2026-10-18")


def test_a_role_another_source_marks_closed_is_not_held_open():
    # A community list can say a role is closed while its board is still unread.
    row = _row(
        1,
        "https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Intern_R1",
        last_seen="2026-10-09T00:00:00+00:00",
    )
    listings = [{**row, "status": "closed", "last_seen": "2026-10-18T00:00:00+00:00"}]
    assert _held_nine_days_later(row, listings) == 0
    assert [x["status"] for x in listings] == ["closed"]
    # Closed in the last export, and not listed at all this time.
    listings = []
    assert _held_nine_days_later({**row, "status": "closed"}, listings) == 0


UNTIED = "https://careers.acme.test/jobs?gh_jid=1"


def _acme_boards(*tokens, ats="greenhouse"):
    return {ats: {t: {"name": "Acme, Inc."} for t in tokens}}


def _refused_3_days_ago(limited, reg, url=UNTIED, **over):
    row = _row(1, url, ats="greenhouse", last_seen="2026-10-15T00:00:00+00:00", **over)
    listings = []
    carry_open_boards(
        listings,
        "unused",
        today=date(2026, 10, 18),
        prev=[row],
        unread_boards=limited,
        unread_companies=employers_covered(reg, limited),
    )
    return [x["apply_url"] for x in listings]


def test_employers_covered_needs_every_board_of_the_employer_refused():
    reg = {
        "greenhouse": {"Acme": {"name": "Acme, Inc."}, "acme2": {"name": "ACME"}},
        "lever": {"acme": {"name": "Acme"}, "nameless": {"name": ""}, "bare": {}},
    }
    every = {(ats, token) for ats, entries in reg.items() for token in entries}
    assert employers_covered(reg, every) == {("greenhouse", "acme"), ("lever", "acme")}
    assert employers_covered(reg, every - {("greenhouse", "acme2")}) == {("lever", "acme")}
    assert employers_covered(reg, set()) == set()


def test_a_row_that_names_no_board_is_held_when_its_employer_was_refused():
    assert _refused_3_days_ago({("greenhouse", "acme")}, _acme_boards("acme")) == [UNTIED]


def test_a_row_that_names_no_board_is_not_held_when_another_board_was_read():
    reg = _acme_boards("acme", "acmecampus")
    assert _refused_3_days_ago({("greenhouse", "acme")}, reg) == []


def test_a_row_that_names_no_board_is_not_held_for_a_refusal_on_another_platform():
    reg = _acme_boards("acme", ats="lever")
    assert _refused_3_days_ago({("lever", "acme")}, reg) == []


def test_a_row_that_names_a_board_never_matches_by_employer():
    url = "https://boards.greenhouse.io/acmecampus/jobs/1"
    limited = {("greenhouse", "acme")}
    assert _refused_3_days_ago(limited, _acme_boards("acme"), url=url) == []


@pytest.mark.parametrize(
    "over",
    [
        {"regions": [{"loc": "Amsterdam, Netherlands", "kind": "canada", "state": "NL"}]},
        {"title": "Senior Software Engineer", "stage": []},
    ],
)
@pytest.mark.parametrize("url", [UNTIED, "https://boards.greenhouse.io/acme/jobs/1"])
def test_a_refused_row_still_has_to_qualify(url, over):
    limited = {("greenhouse", "acme")}
    assert _refused_3_days_ago(limited, _acme_boards("acme"), url=url) == [url]
    assert _refused_3_days_ago(limited, _acme_boards("acme"), url=url, **over) == []


def fake_greenhouse(refused, titles=ROLES[:2], down=False):
    def handle(request):
        path = request.url.path
        if path == "/v1/boards/acmeold/jobs":
            return httpx.Response(404)
        if path != "/v1/boards/acme/jobs":
            return httpx.Response(404)  # no robots.txt, no detail pages
        if refused:
            return httpx.Response(429)
        if down:
            raise httpx.ReadTimeout("slow", request=request)
        jobs = [
            {
                "id": i,
                "title": title,
                "absolute_url": f"https://careers.acme.test/jobs?gh_jid={i}",
                "location": {"name": "Boston, MA"},
            }
            for i, title in enumerate(titles, 1)
        ]
        return httpx.Response(200, json={"jobs": jobs})

    return handle


def test_the_run_matches_employers_before_dead_boards_are_pruned(monkeypatch, tmp_path):
    # acmeold fails for the last time in run 2. Pruned first, it would make Acme look
    # wholly refused.
    monkeypatch.setattr(run_ingest, "prune", discover.prune)
    monkeypatch.setattr(discover, "_DROPPED", {})
    refused_only = _acme_boards("acme")["greenhouse"]
    with_dead = {**refused_only, "acmeold": {"name": "Acme", "fails": discover.MAX_FAILS - 1}}
    for folder, others, expected in (("all", refused_only, ROLES[:2]), ("one", with_dead, [])):
        out = tmp_path / folder
        out.mkdir()
        ingest(
            monkeypatch,
            out,
            1,
            [],
            registry={"greenhouse": dict(refused_only)},
            handler=fake_greenhouse(refused=False),
        )
        published, _ = ingest(
            monkeypatch,
            out,
            2,
            [],
            registry={"greenhouse": {k: dict(v) for k, v in others.items()}},
            handler=fake_greenhouse(refused=True),
        )
        assert set(published) == set(expected)


def _greenhouse_run(monkeypatch, out, run_no, registry, **board):
    published, _ = ingest(
        monkeypatch,
        out,
        run_no,
        [],
        registry={"greenhouse": {k: dict(v) for k, v in registry.items()}},
        handler=fake_greenhouse(**board),
    )
    return set(published)


def test_employer_site_roles_leave_when_their_board_is_read_without_them(monkeypatch, tmp_path):
    reg = _acme_boards("acme")["greenhouse"]
    run = _greenhouse_run
    assert run(monkeypatch, tmp_path, 1, reg, refused=False, titles=ROLES[:3]) == set(ROLES[:3])
    assert run(monkeypatch, tmp_path, 2, reg, refused=False, titles=[]) == set()
    assert run(monkeypatch, tmp_path, 3, reg, refused=True) == set()


def test_employer_site_roles_stay_while_a_second_board_was_not_read(monkeypatch, tmp_path):
    # acmeold fails for the last time in run 2. Pruned first, it would make Acme look wholly read.
    monkeypatch.setattr(run_ingest, "prune", discover.prune)
    monkeypatch.setattr(discover, "_DROPPED", {})
    reg = _acme_boards("acme")["greenhouse"]
    both = {**reg, "acmeold": {"name": "Acme", "fails": discover.MAX_FAILS - 1}}
    run = _greenhouse_run
    run(monkeypatch, tmp_path, 1, reg, refused=False, titles=ROLES[:3])
    assert run(monkeypatch, tmp_path, 2, both, refused=False, titles=[]) == set(ROLES[:3])


def _after_a_complete_read(row, observed=(), carry=carry_open_boards):
    prev = [{**row, "id": str(i), "title": f"Intern {i}"} for i in range(3)]
    for i, x in enumerate(prev):
        x["apply_url"] = x["apply_url"].replace("JOB", str(i))
    listings = []
    carry(
        listings,
        "unused",
        today=date(2026, 10, 18),
        prev=prev,
        completed_boards={("greenhouse", "acme")},
        completed_companies={("greenhouse", "acme")},
        observed_urls=observed,
    )
    return [x["apply_url"] for x in listings]


def _site_row(**over):
    url = "https://careers.acme.test/jobs?gh_jid=JOB"
    return _row(1, url, **{"ats": "greenhouse", "scan_sources": [], **over})


def test_an_observed_employer_site_role_is_still_kept():
    seen = "https://careers.acme.test/jobs?gh_jid=1"
    assert _after_a_complete_read(_site_row(), observed={seen}) == [seen]


def test_only_full_list_platforms_close_a_role_by_employer():
    assert len(_after_a_complete_read(_site_row(ats="successfactors"))) == 3


def test_a_search_find_closed_by_employer_is_not_put_back():
    row = _site_row(via_search=True)
    assert _after_a_complete_read(row, carry=carry_search_finds) == []


def test_roles_closed_by_employer_are_counted():
    prev = [_row(1, "https://careers.acme.test/jobs?gh_jid=1", ats="greenhouse")]
    evidence = {("greenhouse", "acme")}
    closed = export_static.closed_by_scan(
        [], prev, evidence, completed_companies={("greenhouse", "acme")}
    )
    assert closed == 1


def _last_seen_days_ago(tmp_path, days):
    stamp = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    for path in (tmp_path / "site" / "listings").glob("*.json"):
        if path.name == "index.json" or path.name.endswith(".desc.json"):
            continue
        rows = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps([{**x, "last_seen": stamp} for x in rows]), encoding="utf-8")


def test_a_rotated_greenhouse_row_survives_a_timeout(monkeypatch, tmp_path):
    reg = _acme_boards("acme")["greenhouse"]
    _greenhouse_run(monkeypatch, tmp_path, 1, reg, refused=False)
    _last_seen_days_ago(tmp_path, 2)
    assert _greenhouse_run(monkeypatch, tmp_path, 2, reg, refused=False, down=True) == set(
        ROLES[:2]
    )
