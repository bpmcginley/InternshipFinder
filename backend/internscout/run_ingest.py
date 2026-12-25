"""CLI: run the ingestion pipeline against live sources.

Usage:
  python -m internscout.run_ingest              # all sources
  python -m internscout.run_ingest --lists      # GitHub lists only (still grows the registry)
  python -m internscout.run_ingest --ats        # registered ATS boards only
  python -m internscout.run_ingest --google     # Google Jobs (SerpApi) only
  python -m internscout.run_ingest --fixture path.json --source vanshb03
"""

from __future__ import annotations
import argparse
import logging
import os
import time
import httpx
from collections import Counter
from datetime import date, datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from .console_log import console, console_exception
from .sources import (
    fetch_github_lists,
    fetch_google_jobs,
    fetch_usajobs,
    fetch_nyc_jobs,
    fetch_uhn,
    fetch_houseai,
    BOARD_FETCHERS,
)
from .sources.base import client
from .sources.common import BoardDeferred, RobotsDisallowed, ScanCounts, failure_cause
from .sources.workday import host_of
from .sources.github_lists import parse_fixture
from .config import (
    GOOGLE_JOBS_QUERIES,
    GOOGLE_JOBS_MAX_SEARCHES,
    FETCH_WORKERS,
    google_jobs_locations,
)
from .config import (
    GOOGLE_JOBS_FOCUS_QUERIES,
    GOOGLE_JOBS_FOCUS_SEARCHES,
    GOOGLE_JOBS_FIXED,
    GOOGLE_JOBS_LOCATIONS,
    canada_searches,
)
from .discover import (
    load_registry,
    save_registry,
    seed_registry,
    discover,
    boards,
    label_boards,
    label_sectors,
    record_result,
    record_closed,
    scan_order,
    record_try,
    record_asked,
    coverage,
    prune,
    refused_count,
)
from .probe import probe_boards
from .geo import save_cache
from .scan_evidence import employers_covered
from .throttle_log import ThrottleLog, throttle_key
from . import pacing
from .pacing import PacedClient, Pacer, retry_after
from .pipeline import run
from .ingest_metrics import IngestMetrics


# A board that fails the way a busy server fails - 429, a 5xx, a timeout, a dropped connection -
# gets one more try after the main pass, a few at a time. The CI run of 2026-09-18 failed 426 of
# 1,186 Workday boards and all 61 Workable ones; ten of those Workday boards sampled the same
# morning from a laptop all answered 200. The failures were the run, not the boards, and at
# MAX_FAILS they would have cost 223 working Workday boards their place in the registry.
RETRY_PAUSE = 15  # seconds between the main pass and the retry
RETRY_WORKERS = 4
RETRY_MAX = 400  # a retry pass is not allowed to double the length of the run
# An ATS that fails on at least half its boards in one run has a problem of its own (a block on the
# runner's address range, an API change), and the registry must not read that as its boards dying.
SYSTEMIC_SHARE = 0.5
SYSTEMIC_MIN_BOARDS = 10
SCAN_EVERY = 6 * 3600  # seconds between scheduled scans (.github/workflows/ingest.yml)
# Platforms that have refused most of their boards in a run, so their boards are read in rotation
# and rows can be more than a day old before a failure arrives.
RATIONED = frozenset({"greenhouse", "workday", "workable"})


def _cause(e: Exception) -> str:
    """A short name for why a board failed, for the run summary: an HTTP status or an error type."""
    return failure_cause(e)


def _transient(e: Exception) -> bool:
    if isinstance(e, httpx.HTTPStatusError):
        s = e.response.status_code
        return s == 429 or s >= 500
    # ConnectError (DNS, refused, TLS) was missing, so a board that could not be reached for a
    # moment was never retried. NetworkError is the parent of ConnectError, ReadError and WriteError.
    return isinstance(
        e,
        (
            httpx.TimeoutException,
            httpx.RemoteProtocolError,
            httpx.ReadError,
            httpx.ConnectError,
            httpx.NetworkError,
        ),
    )


def _can_retry_this_run(error: Exception, now: datetime) -> bool:
    if not isinstance(error, httpx.HTTPStatusError):
        return True
    return retry_after(error.response, now) <= RETRY_PAUSE


class BoardItems(list):
    """List-compatible fetch result with explicit authoritative-scan evidence and page counts."""

    def __init__(self, items, *, complete=False, counts: ScanCounts | None = None):
        super().__init__(items)
        self.complete = complete
        self.counts = counts


def _fetch_board(c, ats, co):
    # The adapter opts in only after validating its entire list response. A plain
    # list (including []) is not enough: paginated adapters may stop at a cap.
    co.pop("_scan_complete", None)
    # A fresh set of page counts per attempt, so a retried board reports only the attempt that
    # counted. The worker thread writes it; the coordinator reads it once the future is done.
    counts = co["_counts"] = ScanCounts()
    try:
        items = BOARD_FETCHERS[ats](c, co)
    except BoardDeferred as e:
        e.started = True
        raise
    except Exception:
        if not getattr(c, "cut", False):
            raise
    if getattr(c, "cut", False):
        # Whatever came back is short of the pages that were not asked for.
        late = BoardDeferred("time")
        late.started = True
        raise late
    return BoardItems(items, complete=co.get("_scan_complete") is True, counts=counts)


def _paced_group(ats: str, token: str) -> str | None:
    """The Workday server group whose queue a board waits in, or None for the shared pool."""
    if ats != "workday":
        return None
    try:
        return throttle_key(httpx.URL(host_of(token)[0]).host)
    except (ValueError, httpx.InvalidURL):
        return None  # a token that is not a Workday board; its own fetch reports that


def _in_turn(todo: list, now: datetime) -> list:
    """The boards with a different platform first each scan. The shared pool takes them in this
    order, so when time runs out it is not the same platforms that go without."""
    platforms = list(dict.fromkeys(ats for ats, _, _ in todo))
    first = int(now.timestamp() // SCAN_EVERY) % max(1, len(platforms))
    place = {ats: i for i, ats in enumerate(platforms[first:] + platforms[:first])}
    return sorted(todo, key=lambda board: place[board[0]])


def _fetch_boards(
    c, jobs: list, workers: int, pacer: Pacer | None = None, retry: bool = False
) -> dict:
    """(ats, token) -> the board's items, or the exception it raised.

    Each Workday server group is read by one thread of its own, in the order given, so a group that
    is waiting or refusing holds up nobody else. Every other board shares one pool.
    """
    pacer = pacer or Pacer()

    def fetch(group, ats, co):
        pacer.check_time(retry)
        if group is None:
            return _fetch_board(pacer.timed(c), ats, co)
        pacer.start_board(group)
        return _fetch_board(PacedClient(c, pacer, group), ats, co)

    groups: dict = {}
    for ats, tok, co in jobs:
        groups.setdefault(_paced_group(ats, tok), []).append((ats, tok, co))
    res, pools, futs = {}, [], {}
    try:
        for group, js in groups.items():
            ex = ThreadPoolExecutor(max_workers=1 if group else workers)
            pools.append(ex)
            for ats, tok, co in js:
                futs[ex.submit(fetch, group, ats, co)] = (ats, tok)
        for f in as_completed(futs):
            try:
                res[futs[f]] = f.result()
            except BoardDeferred as e:
                res[futs[f]] = e
            except Exception as e:
                res[futs[f]] = e
                console_exception("[boards] board fetch failed", type(e).__name__)
    finally:
        for ex in pools:
            ex.shutdown()
    return res


# was: def scan_boards(reg: dict, workers: int = FETCH_WORKERS, verbose: bool = True) -> list[dict]:
def scan_boards(
    reg: dict,
    workers: int = FETCH_WORKERS,
    verbose: bool = True,
    systemic_guard: bool = True,
    completed_boards: set | None = None,
    metrics=None,
    unread_boards: set | None = None,
    started: float | None = None,
) -> list[dict]:
    """Fetch every registered board in parallel; records success/failure in the registry.

    systemic_guard=False is for scripts/verify_registry.py's second look, which is handed only the
    boards that just failed. Every ATS in that set is failing on all of its boards by construction,
    so with the guard on, ten dead boards of one ATS could never be dropped. With it off a failure
    counts unless it is a transient one (429, 5xx, a timeout), which says nothing about the board.

    unread_boards collects the boards whose rows the export should hold for longer: every board
    whose final answer this run was a refusal, every board deferred before it was read
    (BoardDeferred), every board cut short in its job details, and on RATIONED platforms also a
    5xx, timeout or dropped connection. Elsewhere an outage usually takes the employer's job pages
    down with it.

    started is the pacing.time.monotonic() the scan's time limits count from, by default now.
    """
    todo = scan_order([(ats, tok, e) for ats, tok, e in boards(reg) if ats in BOARD_FETCHERS])
    todo = _in_turn(todo, datetime.now(timezone.utc))
    jobs = [
        (
            ats,
            tok,
            {
                "name": e["name"],
                "ats_token": tok,
                "is_quant_target": e.get("quant", False),
                "sector": e.get("sector") or ("quant_finance" if e.get("quant") else None),
                "location": e.get("location"),
            },
        )
        for ats, tok, e in todo
    ]
    out: list[dict] = []
    per_ats, failed, closed = Counter(), Counter(), Counter()
    causes: dict[str, Counter] = {}
    size = Counter(ats for ats, _, _ in jobs)
    t0 = time.monotonic()
    throttle_log = ThrottleLog()
    pacer = Pacer(started=started)
    with client() as c:
        # Some tests stand in a client that has no hooks.
        hooks = getattr(c, "event_hooks", None)
        if hooks is not None:
            c.event_hooks = {**hooks, "response": [*hooks["response"], throttle_log.observe]}
        res = _fetch_boards(c, jobs, workers, pacer=pacer)
        # A deferred board was not asked, so it has no part in how its platform is judged.
        left = Counter(ats for (ats, _), r in res.items() if isinstance(r, BoardDeferred))
        asked = {ats: n - left[ats] for ats, n in size.items()}
        transient = [
            j
            for j in jobs
            if isinstance(res[j[0], j[1]], Exception) and _transient(res[j[0], j[1]])
        ]
        # A widespread outage can cost more time in the smaller retry pool than
        # the entire first pass. Reserve retries for isolated transient failures.
        outages = Counter(ats for ats, _, _ in transient)
        throttled = Counter(ats for ats, tok, _ in transient if _cause(res[ats, tok]) == "429")
        deferred = {
            ats
            for ats, count in outages.items()
            if asked[ats] >= SYSTEMIC_MIN_BOARDS and count >= SYSTEMIC_SHARE * asked[ats]
        }
        now = datetime.now(timezone.utc)
        again = [
            (ats, tok, co)
            for ats, tok, co in transient
            # A paced board was already asked again after each refusal, and gets one turn a scan.
            if ats not in deferred
            and not _paced_group(ats, tok)
            and _can_retry_this_run(res[ats, tok], now)
        ][:RETRY_MAX]
        try:
            pacer.check_time(retry=True)
        except BoardDeferred:
            again = []
        if again:
            time.sleep(RETRY_PAUSE)
            retried = _fetch_boards(c, again, RETRY_WORKERS, pacer=pacer, retry=True)
            # A retry there was no time to start leaves the board with the failure it had.
            res.update(
                {
                    k: r
                    for k, r in retried.items()
                    if not isinstance(r, BoardDeferred) or r.started
                }
            )
            left = Counter(ats for (ats, _), r in res.items() if isinstance(r, BoardDeferred))
    if deferred and verbose:
        console(
            f"[boards] deferred same-run retries for widespread transient failures: {', '.join(sorted(deferred))}",
            level=logging.WARNING,
        )
        if os.environ.get("GITHUB_ACTIONS") == "true":
            for ats in sorted(deferred):
                if throttled[ats] >= SYSTEMIC_SHARE * asked[ats]:
                    title = "Listing provider rate limited"
                    reason = f"{throttled[ats]} of {size[ats]} boards returned HTTP 429"
                else:
                    title = "Listing provider unavailable"
                    reason = f"{outages[ats]} of {size[ats]} boards had transient failures"
                print(
                    f"::warning title={title}::{ats}: {reason}. "
                    "Retries were deferred; coverage is reduced. Check the ingest report before expanding coverage."
                )
    # What follows is judged for each host: a Workday server group, or any other platform whole. One
    # group can refuse or be down while the rest of Workday answers.
    host = {(ats, tok): _paced_group(ats, tok) or ats for ats, tok in res}
    asked_of, failed_of, barred, elsewhere = Counter(), Counter(), Counter(), Counter()
    for (ats, tok), r in res.items():
        if isinstance(r, BoardDeferred):
            continue
        h = host[ats, tok]
        asked_of[h] += 1
        if isinstance(r, RobotsDisallowed):
            closed[ats] += 1
        elif isinstance(r, Exception):
            failed[ats] += 1
            failed_of[h] += 1
            causes.setdefault(ats, Counter())[_cause(r)] += 1
            barred[h] += _cause(r) in ("403", "429")
            elsewhere[h] += _cause(r) == "403" or _transient(r)

    def widespread(h: str, n: int) -> bool:
        """Whether n failures at a host are too many to be about its boards."""
        if not systemic_guard:
            return False
        if asked_of[h] >= SYSTEMIC_MIN_BOARDS:
            return n >= SYSTEMIC_SHARE * asked_of[h]
        # A Workday group can be small, and any host can have run out of time after a few boards.
        # Then it takes every board that was asked failing, in the way a refusal or an outage does.
        few = h not in size or asked_of[h] < size[h]
        return few and asked_of[h] > 1 and n > 0 and elsewhere[h] == asked_of[h]

    systemic = {h for h, n in failed_of.items() if widespread(h, n)}
    # A host that answers 403 or 429 to at least half the boards it was asked for is refusing the
    # caller, so there a 403 says no more about a board than a 429 does. Elsewhere it is an answer.
    barring = {h for h, n in barred.items() if widespread(h, n)}

    def refused(board, r) -> bool:
        return isinstance(r, Exception) and (
            _cause(r) == "429" or (_cause(r) == "403" and host[board] in barring)
        )

    # A timeout or 5xx is a board's turn only if its host was otherwise answering. In an outage
    # stamping them would send every board it hit to the back of the queue. Refusals say nothing
    # either way, so they are left out of the share.
    answered, unanswered = Counter(), Counter()
    for board, r in res.items():
        if isinstance(r, (RobotsDisallowed, BoardDeferred)) or refused(board, r):
            continue
        answered[host[board]] += 1
        if isinstance(r, Exception) and _transient(r):
            unanswered[host[board]] += 1
    down = {a for a, n in unanswered.items() if n >= SYSTEMIC_SHARE * answered[a]}
    # The first board of each Workday group's queue. It always goes to the back (see record_asked).
    first: dict[str, tuple[str, str]] = {}
    for ats, tok, _ in jobs:
        if _paced_group(ats, tok):
            first.setdefault(host[ats, tok], (ats, tok))
    for (ats, tok), r in res.items():
        if isinstance(r, BoardDeferred):
            if metrics is not None:
                metrics.board_result(ats, tok, "deferred")
            if unread_boards is not None:
                unread_boards.add((ats, tok))
            if r.started and first.get(host[ats, tok], (ats, tok)) == (ats, tok):
                record_asked(reg, ats, tok)
            continue
        # A refusal is the board not getting its turn, so it stays near the front for the next run,
        # unless it was the first of its group.
        throttle = refused((ats, tok), r)
        flaky = not throttle and isinstance(r, Exception) and _transient(r)
        outage = host[ats, tok] in down
        if not (throttle or isinstance(r, RobotsDisallowed) or (flaky and outage)):
            record_try(reg, ats, tok)
        elif first.get(host[ats, tok]) == (ats, tok):
            record_asked(reg, ats, tok)
        if isinstance(r, RobotsDisallowed):
            if metrics is not None:
                metrics.board_result(ats, tok, "blocked", cause="robots")
            # Not a failure to report as one, but the board still has to leave the registry, and
            # (was: record_result, four days of asking again) the employer's answer will not change
            # by tomorrow, so it leaves now and stays out (discover.KEEP_OUT).
            record_closed(reg, ats, tok)
        elif isinstance(r, Exception):
            if metrics is not None:
                metrics.board_result(ats, tok, "failed", cause=_cause(r))
            if unread_boards is not None and (throttle or (flaky and ats in RATIONED)):
                unread_boards.add((ats, tok))
            counted = systemic_guard or not _transient(r)
            if host[ats, tok] not in systemic and not throttle and counted:
                record_result(reg, ats, tok, False)
        else:
            counts = getattr(r, "counts", None)
            if unread_boards is not None and counts and counts.stops["detail_throttle"]:
                # Some rows may lack the location that only their detail page gives.
                unread_boards.add((ats, tok))
            if metrics is not None:
                metrics.board_result(
                    ats,
                    tok,
                    "success",
                    count=len(r),
                    complete=getattr(r, "complete", False),
                    scan=counts.as_dict() if counts is not None else None,
                )
            record_result(reg, ats, tok, True)
            if completed_boards is not None and getattr(r, "complete", False):
                completed_boards.add((ats, tok))
            out += r
            per_ats[ats] += len(r)
    health = coverage(reg, datetime.now(timezone.utc))
    if metrics is not None:
        metrics.scan_health(throttle_log.as_dict(), health, pacer.as_dict())
    shut = {h: g["refused"] for h, g in pacer.as_dict().items() if g["stopped"] == "refused"}
    if shut and verbose and os.environ.get("GITHUB_ACTIONS") == "true":
        print(
            f"::warning title=Listing provider rate limited::workday: {left['workday']} of "
            f"{size['workday']} boards left for a later scan; {sum(shut.values())} requests "
            f"refused by {', '.join(shut)}."
        )
    # verify_registry's second look is quiet and holds only the boards that just failed, so its
    # coverage says nothing about the platforms.
    if verbose and os.environ.get("GITHUB_ACTIONS") == "true":
        for ats, seen in sorted(health.items()):
            if seen["degraded"]:
                print(
                    f"::warning title=Listing coverage degraded::{ats}: {seen['fresh_48h']} of "
                    f"{seen['boards']} boards read in the last 48 hours."
                )
    if verbose:
        note = f"; closed by robots.txt {dict(closed)}" if closed else ""
        console(
            f"[boards] {len(todo)} boards in {time.monotonic() - t0:.0f}s "
            f"({len(again)} of {len(transient)} transient failures retried); "
            f"intern postings {dict(per_ats)}; failed boards {dict(failed)}{note}"
        )
        why = {
            a: dict(k.most_common(4))
            for a, k in sorted(causes.items(), key=lambda x: -failed[x[0]])
        }
        console(f"[boards] failure causes {why}")
        if left:
            console(f"[boards] deferred to a later scan {dict(left)}; pacing {pacer.as_dict()}")
        if systemic:
            console(
                f"[boards] not aged this run, failing on half their boards or more: {sorted(systemic)}"
            )
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lists", action="store_true", help="GitHub lists only")
    ap.add_argument("--ats", action="store_true", help="registered ATS boards only")
    ap.add_argument("--google", action="store_true", help="Google Jobs (SerpApi) only")
    ap.add_argument("--public", action="store_true", help="public-sector feeds (USAJOBS, NYC) only")
    ap.add_argument("--fixture", help="parse a local listings.json instead of fetching")
    ap.add_argument("--source", default="vanshb03")
    ap.add_argument("--export", metavar="DIR", help="also write static JSON for GitHub Pages")
    ap.add_argument("--workers", type=int, default=FETCH_WORKERS)
    ap.add_argument(
        "--metrics",
        metavar="PATH",
        help="write ingestion counts (defaults to export directory when exporting)",
    )
    args = ap.parse_args()

    started = pacing.time.monotonic()
    metrics = IngestMetrics()
    raw: list[dict] = []
    completed_boards: set[tuple[str, str]] = set()
    unread_boards: set[tuple[str, str]] = set()
    unread_companies: set[tuple[str, str]] = set()
    read_companies: set[tuple[str, str]] = set()
    if args.fixture:
        raw += parse_fixture(args.fixture, source=args.source)
    else:
        do_all = not (args.lists or args.ats or args.google or args.public)
        reg = load_registry()
        seeded = seed_registry(reg)
        found = 0
        if args.lists or do_all:
            items = fetch_github_lists(report=metrics.source_result)
            found += discover(reg, items)
            raw += items
        if args.google or do_all:
            # The fields UMass majors are worst served in, read from the export this run is about
            # to replace; GOOGLE_JOBS_FOCUS_QUERIES is only the fallback now.
            from .focus import choose as choose_focus

            focus_queries = choose_focus(args.export, GOOGLE_JOBS_FOCUS_QUERIES)
            items = fetch_google_jobs(
                GOOGLE_JOBS_QUERIES,
                google_jobs_locations(),
                max_searches=GOOGLE_JOBS_MAX_SEARCHES,
                focus_queries=focus_queries,
                focus_searches=GOOGLE_JOBS_FOCUS_SEARCHES,
                focus_locations=GOOGLE_JOBS_LOCATIONS,
                # was: fixed=GOOGLE_JOBS_FIXED. Today's Canadian metro search
                # (2026-10-01) runs every day beside it, from the same budget.
                fixed=GOOGLE_JOBS_FIXED + canada_searches(date.today().toordinal()),
                nationwide=True,
                report=metrics.source_result,
            )
            found += discover(reg, items)
            raw += items
        if raw:
            probed = probe_boards(reg, raw)
            found += probed
            console(f"[probe] +{probed} boards guessed from company names", flush=True)
        if args.ats or do_all:
            raw += scan_boards(
                reg,
                args.workers,
                completed_boards=completed_boards,
                metrics=metrics,
                unread_boards=unread_boards,
                started=started,
            )
        if args.public or do_all:  # government feeds: no ATS boards to discover from these
            # was: fetch_usajobs() + fetch_nyc_jobs(). UHN is one employer's own site, read the same way.
            # House AI is likewise one employer's own site (custom careers pages, no ATS).
            raw += (
                fetch_usajobs(report=metrics.source_result)
                + fetch_nyc_jobs(report=metrics.source_result)
                + fetch_uhn(report=metrics.source_result)
                + fetch_houseai(report=metrics.source_result)
            )
        # Boards first, so the listings below can be labelled off them in the same run.
        named = label_boards(reg)
        # Last, so it sees every item from every source in this run.
        labelled = label_sectors(reg, raw)
        # Before prune: a second board that dies this run still counts against "all of them".
        unread_companies = employers_covered(reg, unread_boards)
        read_companies = employers_covered(reg, completed_boards)
        dropped = prune(reg)
        save_registry(reg)
        console(
            f"[registry] +{seeded} seeded, +{found} discovered, -{dropped} dead or closed, "
            f"{refused_count()} recently dropped boards left out, "
            f"+{named} boards labelled by name, "
            f"{labelled} listings labelled from their board; "
            f"{ {a: len(b) for a, b in reg.items()} }"
        )

    run(raw, completed_boards=completed_boards, metrics=metrics)
    save_cache()
    if args.export:
        from .export_static import export

        # The same evidence pipeline.run closed by: CI's database is new every run, so without it
        # the export's carry rules could put a closed posting straight back on the site.
        # The list can confirm a posting whose detail/location enrichment failed.
        # Its missing normalized row must not be mistaken for an absent posting.
        observed_urls = {
            raw_item[key]
            for raw_item in raw
            if raw_item.get("active", True)
            for key in ("apply_url", "url", "source_url")
            if raw_item.get(key)
        }
        exported = export(
            args.export,
            completed_boards=completed_boards,
            observed_urls=observed_urls,
            unread_boards=unread_boards,
            unread_companies=unread_companies,
            completed_companies=read_companies,
        )
        metrics.export_result(exported["total"], open_count=exported["open"], held=exported["held"])
    metrics_path = args.metrics or (
        os.path.join(args.export, "ingest-report.json") if args.export else None
    )
    if metrics_path:
        metrics.write(metrics_path)


if __name__ == "__main__":
    main()
