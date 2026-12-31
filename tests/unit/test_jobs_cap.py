"""The live CPU target that counts loadcap's jobs alone (core/fans.py, core/throttle.py), with a pretended machine and clock."""
import subprocess
import sys

import pytest

from loadcap import system
from loadcap.core import Core, base, fans, throttle
from loadcap.core.config import CPU_DUTY_FLOOR, HEAT_SLICE_S
from loadcap.db import DB

CORES = 10


@pytest.fixture
def core(tmp_path, monkeypatch):
    monkeypatch.setattr(system, "limit_cpu", None)          # (Windows holds a share instead: test_cap_by_rate.py)
    c = Core(DB(str(tmp_path / "j.db")))
    c.peer_on, c.external_cap_path = False, None
    c.mac = dict(c.mac, cores=CORES, cpu_pct=100.0)
    return c


def run(core, monkeypatch, demand, seconds, tick=1.03, others=None):
    """A job that would use `demand` percent of the machine, in the slices of throttle_cycle, and the ticks of the fast loop.
    others: what other programs use, in percent (or a function of the time). -> what the job got in the second half, in percent"""
    used = {"s": 0.0, "half": 0.0}
    monkeypatch.setattr(core, "_controlled_times", lambda: {"j": (0.0, {7: (used["s"], 0.0)})})
    t, due, stop, end, last = 1000.0, 1000.0, 0.0, 0.0, (999.0, 0.0)
    for i in range(int(seconds * 100)):
        if t >= due:
            if others is not None:
                core.mac = dict(core.mac, cpu_pct=(others(t) if callable(others) else others) + 100.0 * (used["s"] - last[1]) / (t - last[0]) / CORES)
                last = t, used["s"]
            core.cpu_cap_tick(t)
            due += tick
        duty = core._effective_throttle()[1]
        if t >= end and duty < 0.99:
            stop, end = t + HEAT_SLICE_S * (1 - duty), t + HEAT_SLICE_S
        if t >= stop:
            used["s"] += 0.01 * CORES * demand / 100.0
        if i == int(seconds * 50):
            used["half"] = used["s"]
        t += 0.01
    return 100.0 * (used["s"] - used["half"]) / CORES / (seconds / 2.0)


@pytest.mark.parametrize("demand, limit, gets", [(100, 50, 50), (60, 30, 30), (90, 70, 70), (30, 40, 30), (100, 10, 100 * CPU_DUTY_FLOOR)])
def test_the_jobs_get_their_share_on_a_full_machine(core, monkeypatch, demand, limit, gets):
    core.cpu_cap["others_pct"] = 95.0
    core.update_settings({"jobs_cap_pct": limit})
    assert run(core, monkeypatch, demand, 60) == pytest.approx(gets, abs=5)
    says = core.cpu_cap["jobs"]["action"]
    assert ("holding the jobs at" if gets <= limit < demand else ": they aren't slowed" if demand < limit
            else ", although they are slowed as far as loadcap goes") in says


@pytest.mark.parametrize("demand, others, limit, gets", [(100, 5, 50, 45), (100, 5, 80, 75), (60, 10, 50, 40), (100, 30, 40, 100 * CPU_DUTY_FLOOR),
                                                         (30, 10, 60, 30)])
def test_a_target_for_the_whole_machine_leaves_the_jobs_all_that_is_under_it(core, monkeypatch, demand, others, limit, gets):
    """It cut for every second in which the job ran, and never looked at the one in which it stood: the job got half."""
    core.update_settings({"cpu_cap_pct": limit})
    assert run(core, monkeypatch, demand, 120, others=others) == pytest.approx(gets, abs=4)


def test_with_two_targets_each_says_what_is_true(core, monkeypatch):
    core.update_settings({"jobs_cap_pct": 40, "limit_rules": {"00:00-23:59": {"cpu_cap_pct": 20}, "23:59-00:00": {"cpu_cap_pct": 20}}})
    assert run(core, monkeypatch, 100, 60, others=5) == pytest.approx(20, abs=4)
    assert "jobs run 20% of the time" in core.cpu_cap["action"]
    assert core.cpu_cap["jobs"]["action"].endswith("so this target doesn't slow them (another limit does)")
    core.update_settings({"limit_rules": None})
    assert run(core, monkeypatch, 100, 60, others=5) == pytest.approx(40, abs=4)        # (the stricter one has ended)


def test_a_target_for_the_whole_machine_is_held_steadily(core, monkeypatch):
    """Other programs use now 5, now 25%. After each cut it waited 5 s for every step up, so the jobs got what the worst moment had left."""
    core.update_settings({"cpu_cap_pct": 50})
    assert run(core, monkeypatch, 100, 120, others=lambda t: 25 if t // 6 % 2 else 5) == pytest.approx(35, abs=3)


def test_the_first_look_is_never_too_strict(core, monkeypatch):
    """Right after a start nobody knows what the jobs use."""
    monkeypatch.setattr(core, "_controlled_times", lambda: {"j": (0.0, {7: (5.0, 0.0)})})
    core.mac = dict(core.mac, cpu_pct=60.0)
    core.update_settings({"cpu_cap_pct": 50})
    core.cpu_cap_tick(1000.0)
    assert core.cpu_cap["duty"] == pytest.approx(50 / 60.0, abs=0.01)


@pytest.fixture
def group(core, monkeypatch):
    """group({pid: its CPU times, or an error}): the processes of the one job there is"""
    pids = {}

    def times(pid):
        if isinstance(pids[pid], Exception):
            raise pids[pid]
        return pids[pid]
    monkeypatch.setattr(core, "active_jobs", lambda cloud=False: [{"id": "j", "max_cpu": None}])
    monkeypatch.setattr(core, "_throttle_ok", lambda j: True)
    monkeypatch.setattr(core, "_authority", lambda j: ("group", 4242, 1.0))
    monkeypatch.setattr(fans, "group_members", lambda pgid: list(pids))
    monkeypatch.setattr(fans, "cpu_times", times)
    return pids.update


def test_one_process_that_cannot_be_read_does_not_hide_the_others(core, group):
    group({1: (0.0, 0.0), 2: PermissionError("sudo")})
    core._controlled_pct(1000.0, CORES)
    group({1: (5.0, 0.0)})
    assert core._controlled_pct(1001.0, CORES) == pytest.approx(50)


def test_it_says_so_when_the_jobs_cannot_be_read_at_all(core, group):
    """macOS gives them in a unit that is not known here."""
    group({1: OSError("the CPU times of other processes cannot be read")})
    core.update_settings({"jobs_cap_pct": 30})
    for t in (1000.0, 1001.0):
        core.cpu_cap_tick(t)
    assert core.cpu_cap["jobs"]["action"] == "loadcap can't read here what the jobs use, so this target does nothing"


def test_it_ends_with_the_target(core, monkeypatch):
    core.update_settings({"jobs_cap_pct": 30})
    run(core, monkeypatch, 100, 10)
    assert core.throttle_active() and core._effective_throttle()[1] < 0.6
    core.update_settings({"cpu_cap_pct": 0})
    core.cpu_cap_tick(2000.0)
    assert core._effective_throttle() == (False, 1.0, 0) and not core.throttle_active() and core.cpu_cap["jobs"]["limit_pct"] == 0


def test_processes_that_live_for_less_than_a_second_count(core, monkeypatch):
    """A build: its compilers come and go between two looks. make gets their CPU time when they end."""
    make = {"kids": 0.0}
    monkeypatch.setattr(core, "_controlled_times", lambda: {"j": (0.0, {7: (0.0, make["kids"])})})
    core._controlled_pct(1000.0, CORES)
    make["kids"] = 6.0
    assert core._controlled_pct(1001.0, CORES) == pytest.approx(60)


def test_only_a_job_that_has_just_started_counts_from_its_beginning(core, monkeypatch):
    jobs = {}
    monkeypatch.setattr(core, "_controlled_times", lambda: jobs)
    assert core._controlled_pct(1000.0, CORES) is None
    jobs["new"] = (1000.5, {7: (2.0, 0.0)})
    jobs["resumed"] = (500.0, {8: (900.0, 0.0)})
    assert core._controlled_pct(1001.0, CORES) == pytest.approx(20)


def test_background_priority_is_for_the_fans_alone(core, monkeypatch):
    """On the efficiency cores a build got 3 of the 6 cores that `cap 50` had left it."""
    calls = []
    job = {"id": "j", "max_cpu": None}
    monkeypatch.setattr(core, "active_jobs", lambda cloud=False: [job])
    monkeypatch.setattr(core, "_throttle_ok", lambda j: True)
    monkeypatch.setattr(core, "_authority", lambda j: ("group", 4242, 1.0))
    monkeypatch.setattr(core, "_stopped_by_other", lambda kind, pid: False)
    monkeypatch.setattr(core, "_bg_apply", lambda rec: calls.append("on") or rec["bg"].append((4242, 1.0)))
    monkeypatch.setattr(core, "_bg_undo", lambda owners, keep=False: calls.append(owners))
    core.cpu_cap["jobs"].update(limit_pct=40, active=True, duty=0.5)
    core._throttle_sync(1000.0)
    assert core.throttle_plan == (0.5, (("group", 4242, 1.0),)) and calls == [] and core.throttle_of("j") == 3
    core.cpu_cap.update(limit_pct=40, active=True, duty=0.3)            # a target for the whole machine too: the stricter one wins
    core._throttle_sync(1001.0)
    assert core.throttle_plan[0] == 0.3 and calls == []
    core.heat["level"] = 3
    core._throttle_sync(1002.0)
    assert core.throttle_plan[0] == 0.3 and calls == ["on"]
    core.heat["level"] = 0
    core.cpu_cap.update(limit_pct=0, active=False, duty=1.0)
    core._throttle_sync(1003.0)
    assert core.throttle_plan[0] == 0.5 and calls == ["on", [("job", "j")]]


def test_a_job_in_a_terminal_is_not_stopped_but_gets_the_low_priority(core, monkeypatch):
    calls = []
    monkeypatch.setattr(core, "active_jobs", lambda cloud=False: [{"id": "j", "max_cpu": None}])
    monkeypatch.setattr(core, "_throttle_ok", lambda j: True)
    monkeypatch.setattr(core, "_authority", lambda j: ("pid", 4242, 1.0))
    monkeypatch.setattr(throttle, "has_terminal", lambda pid: True)
    monkeypatch.setattr(core, "_bg_apply", lambda rec: calls.append("on") or rec["bg"].append((4242, 1.0)))
    monkeypatch.setattr(core, "_bg_undo", lambda owners, keep=False: calls.append(owners))
    core.cpu_cap.update(limit_pct=40, active=True, duty=0.5)
    core._cpu_cap["slowed"] = 1000.0
    core._throttle_sync(1000.0)
    assert core.throttle_plan is None and calls == ["on"] and core.throttle_of("j") == 1
    core.cpu_cap.update(active=False, duty=1.0)
    core._throttle_sync(1001.0)
    assert set(calls) == {"on"}
    core._cpu_cap["slowed"] = None
    core._throttle_sync(1002.0)
    assert calls[-1] == [("job", "j")] and not core._throttled


def test_what_may_not_be_stopped_keeps_the_low_priority_for_a_while(core, monkeypatch):
    """An agent's command outside the queue: let go with the first second under the target, it would be over it again at once."""
    core.update_settings({"cpu_cap_pct": 50})
    monkeypatch.setattr(core, "_controlled_times", dict)
    low = []
    for i, total in enumerate([90] * 5 + [30] * 60):
        core.mac = dict(core.mac, cpu_pct=total)
        core.cpu_cap_tick(1000.0 + i)
        low.append(core._machine_throttle()[0])
        assert core._effective_throttle()[0] is False
    assert all(low[:35]) and not any(low[50:])
    core.mac = dict(core.mac, cpu_pct=90)
    core.cpu_cap_tick(1070.0)
    assert core._machine_throttle()[0]
    core.update_settings({"cpu_cap_pct": 0})
    core.cpu_cap_tick(1071.0)
    assert core._machine_throttle() == (False, 1.0)


@pytest.mark.skipif(system.WINDOWS, reason="nothing is stopped in slices there")
def test_a_job_is_not_stopped_on_a_list_of_the_other_throttler_that_is_older_than_the_job(core):
    """That program may have taken the job over a moment ago: two that stop and continue it would fight."""
    core.peer_on = True
    core.peer_update(frozenset())
    job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        jid = core.create_job({"label": "build", "pid": job.pid, "self_pid": True, "self_pgid": True, "waiter": None})["job_id"]
        core.cpu_cap.update(limit_pct=50, active=True, duty=0.25)
        core.settings()["cpu_cap_pct"] = 50
        core._throttle_sync()
        assert jid in core._throttled and core.throttle_plan is None and core.peer_wanted
        core.peer_update(frozenset())
        core._throttle_sync()
        assert core.throttle_plan
    finally:
        core.heat_release_all()
        job.kill()
        job.wait()


@pytest.mark.skipif(system.WINDOWS, reason="nothing is stopped in slices there")
def test_without_another_throttler_a_new_job_is_slowed_at_once(tmp_path, monkeypatch):
    """It waited for the answer of a program that isn't configured, asked every 5 s at most: a short build ended before it was slowed."""
    monkeypatch.setattr(base, "ALLOW_PEER", True)           # (as in the real coordinator)
    monkeypatch.setattr(base, "PEER_PIDS_CMD", "other-throttler pids")
    assert Core(DB(str(tmp_path / "with.db"))).peer_on
    monkeypatch.setattr(base, "PEER_PIDS_CMD", "")
    core = Core(DB(str(tmp_path / "j.db")))
    core.external_cap_path = None
    job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        core.create_job({"label": "build", "pid": job.pid, "self_pid": True, "self_pgid": True, "waiter": None})
        core.cpu_cap.update(limit_pct=50, active=True, duty=0.25)
        core.settings()["cpu_cap_pct"] = 50
        core._throttle_sync()
        assert core.throttle_plan and not core.peer_wanted
    finally:
        core.heat_release_all()
        job.kill()
        job.wait()
