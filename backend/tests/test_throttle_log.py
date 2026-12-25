"""ThrottleLog: how many requests each rate-limit group took before it started refusing."""

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from internscout.throttle_log import ThrottleLog, throttle_key


@pytest.mark.parametrize(
    "host, key",
    [
        ("acme.wd5.myworkdayjobs.com", "wd5.myworkdayjobs.com"),
        ("ACME.WD5.MyWorkdayJobs.com", "wd5.myworkdayjobs.com"),
        ("wd1.myworkdaysite.com", "wd1.myworkdaysite.com"),
        ("boards-api.greenhouse.io", "boards-api.greenhouse.io"),
        ("Boards-API.Greenhouse.IO", "boards-api.greenhouse.io"),
        ("apply.workable.com", "apply.workable.com"),
        ("careers-acme.icims.com", "other"),
        # A look-alike host must not be able to put its own name into the report.
        ("acme.wd5.myworkdayjobs.com.example.test", "other"),
        (None, "other"),
    ],
)
def test_throttle_key(host, key):
    assert throttle_key(host) == key


def _response(status, host="acme.wd5.myworkdayjobs.com", retry_after=None):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    request = httpx.Request("GET", f"https://{host}/jobs")
    return httpx.Response(status, headers=headers, request=request)


class _Clock:
    now = 100.0

    def __call__(self):
        return self.now


def test_counts_up_to_and_after_the_first_refusal():
    clock = _Clock()
    log = ThrottleLog(clock)
    for at, response in (
        (100.0, _response(200)),
        (101.0, _response(200)),
        (102.0, _response(404)),
        (102.55, _response(429, retry_after="30")),
        (103.0, _response(200, host="other-tenant.wd5.myworkdayjobs.com")),
        (104.0, _response(429)),
    ):
        clock.now = at
        log.observe(response)
    log.observe(_response(200, host="apply.workable.com"))

    assert log.as_dict() == {
        "wd5.myworkdayjobs.com": {
            "requests": 6,
            "limited": 2,
            "requests_before_first_limit": 3,
            "seconds_to_first_limit": 2.5,
            "answered_after_first_limit": 1,
            "retry_after": {"30": 1, "none": 1},
        }
    }


def test_retry_after_keeps_only_short_whole_seconds_as_written():
    log = ThrottleLog()
    for value in ("0", "999999", "1000000", "1.5", "Sun, 22 Nov 2026 16:02:00 GMT", "secret-token"):
        log.observe(_response(429, retry_after=value))
    result = log.as_dict()["wd5.myworkdayjobs.com"]
    assert result["retry_after"] == {"0": 1, "999999": 1, "date": 4}
    assert result["requests_before_first_limit"] == 0
    assert result["seconds_to_first_limit"] == 0.0


def test_no_response_is_lost_between_threads():
    log = ThrottleLog()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(log.observe, [_response(429)] * 2000))
    assert log.as_dict()["wd5.myworkdayjobs.com"]["limited"] == 2000
