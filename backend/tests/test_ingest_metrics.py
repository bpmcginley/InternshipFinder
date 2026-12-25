import json
from datetime import datetime, timedelta, timezone

import pytest

from internscout.discover import MAX_FAILS, coverage
from internscout.ingest_metrics import IngestMetrics


def test_complete_funnel_reconciles_filters_duplicates_and_export_carryover():
    m = IngestMetrics()
    m.count("fetched", 8, source="greenhouse")
    m.count("parsed", 6, source="greenhouse")
    m.reject("missing_identity", source="greenhouse")
    m.reject("not_student_opportunity", source="greenhouse")
    m.count("accepted", 4)
    m.reject("term_filter", stage="filter")
    m.reject("outside_region", stage="filter")
    m.count("unique", 3)
    m.count("persisted", 3)
    m.export_result(24, open_count=22, held=21, unplaced=1)
    report = m.as_dict()
    assert report["discrepancies"] == []
    assert report["deduplicated"] == 1
    assert report["export"] == {"total": 24, "open": 22, "held": 21, "unplaced": 1}
    assert report["by_source"]["greenhouse"]["rejected_normalize_missing_identity"] == 1


def test_missing_measurements_remain_unknown_and_dropped_records_surface():
    m = IngestMetrics()
    assert m.as_dict()["funnel"] == {}
    assert m.as_dict()["deduplicated"] is None
    assert m.as_dict()["export"] is None
    m.count("fetched", 7)
    m.count("parsed", 4)
    m.reject("dead_url")
    assert m.as_dict()["discrepancies"] == [{"between": ["fetched", "parsed"], "unaccounted": 2}]


def test_board_retries_replace_failure_and_empty_success_is_explicit(tmp_path):
    m = IngestMetrics()
    m.board_result("workday", "employer", "failed", cause="429")
    m.board_result("workday", "employer", "success", count=3)
    m.board_result("workday", "empty", "success")
    m.board_result("workday", "other", "failed", cause="ReadTimeout")
    m.board_result("workday", "restricted", "blocked", cause="RobotsDisallowed")
    m.board_result("workday", "not-reached", "deferred")
    path = tmp_path / "nested" / "metrics.json"
    m.write(path)
    report = json.loads(path.read_text())
    assert report["boards"]["workday"] == {
        "success": 2,
        "returned": 3,
        "empty_success": 1,
        "failed": 1,
        "blocked": 1,
        "deferred": 1,
    }
    assert len(report["board_failures"]) == 2
    assert {r["cause"] for r in report["board_failures"]} == {"ReadTimeout", "RobotsDisallowed"}


def test_reports_do_not_echo_arbitrary_urls_messages_or_board_tokens():
    m = IngestMetrics()
    secret = "https://user:password@example.com/?token=private"
    m.board_result(secret, secret, "failed", cause=secret)
    m.reject(secret, source=secret)
    m.count("fetched", source=secret)
    serialized = json.dumps(m.as_dict())
    assert "password" not in serialized
    assert "example.com" not in serialized
    assert "private" not in serialized
    assert "unknown" in serialized


@pytest.mark.parametrize("value", [-1, True, 1.5, "2"])
def test_invalid_counts_are_rejected(value):
    with pytest.raises(ValueError):
        IngestMetrics().count("fetched", value)


def test_unknown_stages_and_statuses_are_rejected():
    m = IngestMetrics()
    with pytest.raises(ValueError):
        m.count("fetchd")
    with pytest.raises(ValueError):
        m.reject("reason", stage="other")
    with pytest.raises(ValueError):
        m.board_result("workday", "board", "timed_out")


def test_scan_health_is_reported_and_stays_empty_until_measured():
    m = IngestMetrics()
    assert m.as_dict()["throttle"] == {} and m.as_dict()["coverage"] == {}
    assert m.as_dict()["schema_version"] == 2
    throttle = {"apply.workable.com": {"requests": 5, "limited": 1}}
    coverage = {"workable": {"boards": 61, "fresh_48h": 4, "degraded": True}}
    pacing = {"wd5.myworkdayjobs.com": {"gap": 2.0, "requests": 5, "started": 2, "stopped": None}}
    assert m.as_dict()["pacing"] == {}
    m.scan_health(throttle, coverage, pacing)
    assert m.as_dict()["pacing"] == pacing
    assert m.as_dict()["throttle"] == throttle
    assert m.as_dict()["coverage"] == coverage


NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)


def _boards(total, fresh):
    read = (NOW - timedelta(hours=1)).isoformat()
    return {f"t{i}": {"last_ok": read} if i < fresh else {} for i in range(total)}


@pytest.mark.parametrize(
    "total, fresh, degraded",
    [(864, 177, True), (864, 432, False), (49, 0, False), (50, 0, True)],
)
def test_coverage_is_degraded_below_half_of_a_large_platform(total, fresh, degraded):
    assert coverage({"greenhouse": _boards(total, fresh)}, NOW) == {
        "greenhouse": {"boards": total, "fresh_48h": fresh, "degraded": degraded}
    }


def test_coverage_counts_a_board_as_fresh_for_exactly_48_hours():
    entries = {
        "edge": {"last_ok": (NOW - timedelta(hours=48)).isoformat()},
        "late": {"last_ok": (NOW - timedelta(hours=48, seconds=1)).isoformat()},
        "missing": {},
        "garbage": {"last_ok": "yesterday"},
        "number": {"last_ok": 20261226},
        "tried_only": {"last_try": NOW.isoformat()},
        "going": {"fails": MAX_FAILS, "last_ok": NOW.isoformat()},
    }
    # A board at MAX_FAILS leaves at this run's prune, so it is not counted at all.
    assert coverage({"lever": entries, "ashby": {}}, NOW) == {
        "lever": {"boards": 6, "fresh_48h": 1, "degraded": False}
    }
