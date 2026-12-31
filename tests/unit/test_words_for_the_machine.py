"""Platform wording only: real sleep and fan tick methods, simulated jobs and readings."""
import re
from types import SimpleNamespace

import pytest

from loadcap.core import fans, sleep
from loadcap.core.config import HEAT_NODATA_S, HEAT_OVER_S


@pytest.fixture(params=[("Mac", "the Mac", "Mac "), ("Machine", "this machine", "")], ids=["mac", "linux"])
def words(monkeypatch, request):
    machine, the_machine, local = request.param
    for module in (sleep, fans):
        for name, value in (("MACHINE", machine), ("THE_MACHINE", the_machine), ("LOCAL", local)):
            monkeypatch.setattr(module, name, value, raising=False)
    return request.param


class Sleeping(sleep.SleepMixin):
    def __init__(self):
        self.mac_awake = True
        self._heat = {}
        self._stops = {}
        self.guard, self._guard_stopped_at = {}, 0
        self.situation = SimpleNamespace(forget=lambda: None)
        self._guess_first = {}
        self.relay_dirty = set()
        self.events = []
        self.actors = []
        self.jobs = [{"id": 1, "state": "running"}, {"id": 2, "state": "running"}]
        self.db = SimpleNamespace(kv_set=lambda *args: None, q=lambda *args: [{"id": 1}, {"id": 2}])

    def event(self, msg, private=False):
        self.events.append((msg, private))

    def heat_release_all(self, why):
        self.release_reason = why

    def active_jobs(self, cloud):
        return [] if cloud else self.jobs

    def request_pause(self, jid, reason):
        pass

    def request_resume(self, jid, actor):
        self.actors.append(actor)

    def _publishable(self, job_ids):
        return [jid for jid in job_ids if jid == 1]

    def settings(self):
        return {"pause_cloud_on_sleep": False}

    def changed(self):
        pass


def test_sleep_and_wake_messages(words):
    machine, the_machine, local = words
    core = Sleeping()
    assert core.on_sleep() == [1, 2]
    assert core.on_wake() == 2
    assert core.release_reason == f"{the_machine} is going to sleep"
    assert core.actors == [f"{machine} woke up"] * 2
    assert core.events == [
        (f"{machine} is going to sleep: paused 1 {local}job(s)", False),
        (f"{machine} is going to sleep: paused 2 {local}job(s) in all, 1 of them private", True),
        (f"{machine} woke up (wake): resumed 1 sleep-paused job(s); user-paused jobs stay paused", False),
        (f"{machine} woke up (wake): resumed 2 sleep-paused job(s) in all, 1 of them private", True),
    ]
    if machine == "Machine":
        assert all(not re.search(r"\bMac\b", msg) for msg, _private in core.events)
    core.mac_awake = False
    core._asleep_mono = sleep.time.monotonic() - 61
    core.check_awake()
    assert f"no wake notification, but {the_machine} has been awake for a minute" in core.events[-1][0]


class Hot(fans.FansMixin):
    def __init__(self):
        self.heat = {"status": "ok", "level": 0}
        self._heat = {"paused": False, "above": None, "below": None, "atlimit": None, "nodata": None,
                      "suspended": False, "stepped": 0}
        self.cpu_cap = {"limit_pct": 0, "active": False}
        self._throttled = self._tier3 = set()
        self.mac_awake = True
        self.fan_min = None
        self.events = []
        self.fans = None
        self.db = SimpleNamespace(q=lambda *args: [])

    def settings(self):
        return {"fan_limit": "custom", "fan_max_rpm": 3000}

    def event(self, msg, **kwargs):
        self.events.append(msg)

    def changed(self):
        pass

    def _continue_leftovers(self):
        pass

    def cpu_cap_tick(self, t):
        pass

    def limits_tick(self):
        pass

    def _throttle_sync(self, t):
        pass

    def active_jobs(self, cloud):
        return []


def test_fan_tick_messages(words):
    machine, the_machine, local = words
    core = Hot()
    core._heat["above"] = 100
    core.fans = {"at": 100 + HEAT_OVER_S, "fans": [{"rpm": 4000}]}
    core.heat_tick(100 + HEAT_OVER_S)
    assert core.events == [f"Fans over your limit (4000 RPM, limit 3000): slowing the {local}jobs that can be slowed"]
    assert core.heat["action"] == f"{local}jobs run 50% of the time, at background priority"
    core._heat_level(1, 110)
    assert core.heat["action"] == f"{local}jobs moved to background priority"
    core._heat_level(0, 111)
    core.fans = {"at": 112, "fans": [{"rpm": 2000}]}
    core.heat_tick(112)
    assert core.events[-1] == f"Fans are back under your limit: {local}jobs run at full speed"
    core._heat_pause_one(113)
    assert core.heat["action"] == f"every {local}job is slowed or paused; nothing more can be done"
    core._heat_level(1, 114)
    core.mac_awake = False
    core.heat_tick(115)
    assert core.heat["action"] == f"{local}jobs run at full speed ({the_machine} is asleep)"
    core.mac_awake = True
    core.fans = None
    core._heat["nodata"] = 120
    core.heat_tick(120 + HEAT_NODATA_S)
    assert core.events[-1] == (f"Fan readings unavailable for {HEAT_NODATA_S // 60} min; limit suspended: "
                               f"{local}jobs run at full speed, and jobs paused for the fans are resumed, until readings return")
    if machine == "Machine":
        assert all(not re.search(r"\bMac\b", msg) for msg in core.events)
