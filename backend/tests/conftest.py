"""Shared by every backend test."""

import threading

import pytest

from internscout import pacing


class VirtualTime(threading.local):
    """A clock that moves only when somebody sleeps. Each server group is read by one thread, so
    a clock per thread gives every group its own timeline and no test waits for a real one."""

    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0
        self.now += seconds


@pytest.fixture(autouse=True)
def virtual_time(monkeypatch):
    clock = VirtualTime()
    monkeypatch.setattr(pacing, "time", clock)
    return clock
