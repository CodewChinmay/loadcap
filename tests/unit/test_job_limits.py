"""`loadcap run --max-cpu` and PUT /jobs/<id>/limits: the arithmetic with made-up processes, a pretended cgroup and Windows,
the client without a coordinator, and real throwaway processes that mostly sleep."""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import psutil
import pytest

from loadcap import (cli, core as core_pkg, job_cgroup, job_memory, run_cmd, run_limits, run_max_wait, run_memory, sandbox_queue, sandbox_server,
                     status_json, system, top)
from loadcap.core import ApiError, Core, job_limits
from loadcap.core.job_limits import Budget, Meter
from loadcap.db import DB
from instance import clean_env
import made_up
from quick_queue import FrequentChecks
from real_runs import RUN, until
from test_guard_queued import sample

BUS = "/run/user/%d/bus" % getattr(os, "getuid", int)()
posix = pytest.mark.skipif(system.WINDOWS, reason="stops with signals")


# ------------------------------------------------------------------------------------------------------- arithmetic
def simulate(limit, wants, seconds):
    """A job that uses wants(t) cores whenever it may run. -> (CPU seconds, its longest stop)"""
    b, t, spent, stop, longest = Budget(), 0.0, 0.0, 0.0, 0.0
    run = job_limits.RUN_S[0]
    while t < seconds:
        used = wants(t) * run
        stop = b.spend(limit, used, run + stop)
        run = b.run_s(limit, wants(t))
        spent, t, longest = spent + used, t + run + stop, max(longest, stop)
    return spent, longest


@pytest.mark.parametrize("limit, cores", [(4, 18), (1, 4), (2.5, 3), (0.5, 8), (8, 64)])
def test_a_job_that_wants_more_gets_its_limit_on_average(limit, cores):
    spent, longest = simulate(limit, lambda t: cores, 30)
    assert spent / 30 == pytest.approx(limit, rel=0.03)
    assert longest <= 2 * job_limits.STOP_S             # (no longer than it takes)


def test_a_job_below_its_limit_is_never_stopped_and_a_burst_is_made_up_for():
    assert simulate(4, lambda t: 3.9, 20)[1] == 0
    spent, longest = simulate(4, lambda t: 18 if 5 < t < 8 else 1, 20)
    assert 0 < longest <= job_limits.MOST_STOP_S and spent < 17 + 3 * 4 + 4 * job_limits.OWED_S + 2


def test_time_of_ended_children_counts_once():
    times = {1: (1.0, 5.0)}
    m = Meter(lambda p: times.get(p))
    assert m.used([1], 0) == 0                          # what was used before does not count
    times.update({1: (1.5, 5.0), 2: (3.0, 0.0)})        # 2 is new
    assert m.used([1, 2], 1) == pytest.approx(3.5)
    del times[2]                                        # it has ended, and its parent has not waited for it yet
    assert m.used([1], 2) == 0
    times[1] = (1.5, 5.0 + 3.4)                         # now it has: 3 of the 3.4 s were counted before
    assert m.used([1], 2.5) == pytest.approx(0.4)
    times[1] = (1.5, 8.4 + 0.7)                         # a child that nobody saw
    assert m.used([1], 3) == pytest.approx(0.7)
    times[1] = (0.2, 0.0)                               # another process with the same pid
    assert m.used([1], 4) == pytest.approx(0.2)


def test_the_cpu_time_of_real_processes_is_read_in_seconds():
    before = job_limits.cpu_times(os.getpid()) if not system.WINDOWS else None
    if before is None:
        pytest.skip("Windows has its own way")
    end = time.process_time() + 0.2
    while time.process_time() < end:
        pass
    subprocess.run([sys.executable, "-c", "import time\nwhile time.process_time() < 0.2: pass"], check=True)
    after = job_limits.cpu_times(os.getpid())
    # (a wrong unit would be wrong by a factor of 40 or more; how much Python's start costs depends on the machine)
    assert 0.15 < after[0] - before[0] < 5 and 0.15 < after[1] - before[1] < 5


# --------------------------------------------------------------------------------------------------- the coordinator
class Stage(object):
    """A Core with one job in a real process group of two sleeping processes, whose CPU time is made up."""

    def __init__(self, core, monkeypatch):
        self.core, self.sent, self.cpu, self.slept = core, [], 0.0, []
        self.proc = subprocess.Popen(["sh", "-c", "sleep 60 & exec sleep 60"], start_new_session=True)
        monkeypatch.setattr(job_limits, "cpu_times", lambda pid: (self.cpu, 0.0) if pid == self.proc.pid else (0.0, 0.0))
        real = core._throttle_signal
        monkeypatch.setattr(core, "_throttle_signal", lambda kind, pid, started, sig: (
            self.sent.append((kind, pid, sig)), real(kind, pid, started, sig))[1])
        r = core.create_job({"label": "build", "pid": self.proc.pid, "self_pid": True, "self_pgid": True, "max_cpu": 2,
                             "limits_dir": job_limits.LIMITS_DIR, "waiter": None})
        self.jid, self.answer = r["job_id"], r
        self.t, self.known = 100.0, None

    @property
    def rec(self):
        return self.core._limited[self.jid]

    def view(self):
        return self.core.job_view(self.core.job(self.jid))

    def change(self, **limits):
        """PUT /jobs/<id>/limits"""
        return self.core.limits_set(self.jid, self.core.limits_check(self.jid, limits))

    def cycle(self, cores):
        """The job runs its stretch with so many cores, then it is looked at. -> how long it was stopped"""
        run = self.rec.run
        self.t += run
        self.cpu += cores * run

        def sleep(s):
            self.slept.append(s)
        del self.slept[:]
        if self.known is not self.rec:          # (its first look was at the time of the real clock)
            self.known, self.rec.at = self.rec, self.t - run
        assert self.core.limit_cycle(self.rec, sleep=sleep, clock=lambda: self.t)
        stop = self.slept[0] if len(self.slept) == 2 else 0.0
        self.t += stop
        self.rec.stopped_s = stop
        return stop


@pytest.fixture
def stage(tmp_path, monkeypatch):
    core = Core(DB(str(tmp_path / "limits.db")))
    core.peer_on = False
    monkeypatch.setattr(job_limits, "LIMITS_DIR", str(tmp_path / "limits"))
    s = Stage(core, monkeypatch)
    yield s
    core.heat_release_all(including_frozen=True)
    if os.name == "nt":
        for p in psutil.Process(s.proc.pid).children(recursive=True) + [s.proc]:
            p.kill()
    else:
        os.killpg(s.proc.pid, signal.SIGKILL)
    s.proc.wait()


def refused(status, call, *args, **kw):
    """-> the words of the ApiError"""
    with pytest.raises(ApiError) as e:
        call(*args, **kw)
    assert e.value.status == status, (args, kw)
    return e.value.msg


@posix
def test_only_a_job_over_its_limit_is_stopped_and_always_continued(stage):
    assert stage.answer["max_cpu"] == 2                 # (`loadcap run` looks for this)
    stage.core.limits_tick()
    assert stage.view()["max_cpu_by"] == "pauses"
    assert [stage.cycle(1.5) for _ in range(5)] == [0] * 5 and not stage.sent and not stage.core.limit_bites(stage.jid)
    assert sum(stage.cycle(8) for _ in range(5)) > 0.3
    pid = stage.proc.pid
    assert stage.sent[:2] == [("group", pid, signal.SIGSTOP), ("group", pid, signal.SIGCONT)]
    assert not stage.core._stopped_now and stage.core.limit_bites(stage.jid)


@posix
def test_it_is_held_with_a_real_watchdog_too(stage, monkeypatch):
    """Nothing is stopped that the watchdog doesn't know: a limit whose jobs it isn't told of would be held by nobody."""
    monkeypatch.setattr(stage.core, "heat_live", True)
    monkeypatch.setattr(stage.core, "_limit_run", lambda rec: None)     # (stage.cycle is its thread)
    stage.core.limits_tick()
    assert ("group", stage.proc.pid) in [t[:2] for t in stage.core._wd_sig[0]]
    assert sum(stage.cycle(8) for _ in range(5)) > 0.3
    assert stage.sent[:2] == [("group", stage.proc.pid, signal.SIGSTOP), ("group", stage.proc.pid, signal.SIGCONT)]


@posix
def test_a_stop_is_undone_whatever_happens_during_it(stage):
    stage.core.limits_tick()
    rec = stage.rec
    rec.budget.owed = 1.0

    def boom(_s):
        assert stage.core._stopped_now
        raise RuntimeError("boom")
    with pytest.raises(RuntimeError):
        stage.core.limit_cycle(rec, sleep=boom)
    assert not stage.core._stopped_now
    # cancelled or taken away while it is stopped: continued at once, and never stopped again
    rec.budget.owed = 1.0
    del stage.sent[:]
    stage.core.limit_cycle(rec, sleep=lambda s: stage.core._limit_release(stage.jid))
    assert [sig for _k, _p, sig in stage.sent] == [signal.SIGSTOP, signal.SIGCONT]
    assert stage.core.limit_cycle(rec, sleep=lambda s: None) is False


@posix
def test_the_stricter_of_job_limit_and_machine_cap_wins_and_only_one_of_them_stops_the_job(stage):
    core = stage.core
    core.cpu_cap.update(limit_pct=50, active=True, duty=0.25)
    core.settings()["cpu_cap_pct"] = 50
    core._throttle_sync()
    assert core.throttle_plan is not None               # without a limit of its own: with all the others
    core.limits_tick()
    core._throttle_sync()
    assert core.throttle_plan is None and core.limit_plan(stage.jid)
    run = stage.rec.run
    assert stage.cycle(1.0) == pytest.approx(run * 3)   # under its 2 cores, but the cap allows a quarter of the time
    core.cpu_cap.update(active=False, duty=1.0, limit_pct=0)
    core.settings()["cpu_cap_pct"] = 0
    core._throttle_sync()
    core.limits_tick()
    stage.rec.budget.owed = 0
    assert stage.cycle(1.0) == 0 and stage.cycle(8.0) > 0                                             # its own limit stays
    core.cpu_cap.update(limit_pct=50, active=True, duty=0.25)
    core.db.update("jobs", "id", stage.jid, {"max_cpu": None})
    core.limits_tick()
    core._throttle_sync()
    assert stage.jid not in core._limited and core.throttle_plan is not None                         # and the cap stays without it


@posix
def test_a_paused_job_stays_paused(stage):
    core = stage.core
    core.limits_tick()
    rec = stage.rec
    rec.budget.owed = 1.0
    who = core._authority(core.job(stage.jid))
    core.limit_cycle(rec, sleep=lambda s: core._freeze_job(core.job(stage.jid), *who) if not core._frozen else None)
    assert ("group", stage.proc.pid) in core._stopped_now
    core.db.update("jobs", "id", stage.jid, {"state": "paused", "desired": "paused"})
    core.limits_tick()
    assert stage.jid not in core._limited and ("group", stage.proc.pid) in core._stopped_now


@posix
@pytest.mark.parametrize("end", ["recover", "guard", "stop", "checkpoint"])
def test_a_plain_command_keeps_its_cpu_limit_while_the_guard_waits(stage, monkeypatch, end):
    core, jid = stage.core, stage.jid
    core.db.update("jobs", "id", jid, {"waiter_pid": os.getpid(), "checkpoint_dir": "saved" if end == "checkpoint" else None})
    core.update_settings({"ram_headroom_gb": 2.4})
    core.guard_tick(sample(14))
    core.limits_tick()
    rec = stage.rec
    core.guard_tick(sample(1))
    core.guard_tick(sample(1))
    assert core._stops[jid]["stage"] == "asked"
    if end == "checkpoint":                 # leave a job that can save the time for it
        assert jid not in core._limited
        return
    assert stage.view()["max_cpu_by"] == "pauses" and stage.rec is rec
    core.request_pause(jid)                 # stays paused when memory recovers
    core._stops[jid]["asked_at"] -= 40
    core.guard_tick(sample(1))
    core.limits_tick()
    assert stage.rec is rec and stage.cycle(8) > 0
    if end == "recover":
        for _ in range(5):
            core.guard_tick(sample(14))
        assert stage.view()["frozen"] and jid not in core._limited
        assert ("group", stage.proc.pid) in core._stopped_now
        return
    # A stop falls in the middle of a CPU slice: the command must be running to act on SIGTERM.
    sent, real = [], os.killpg

    def signal_group(pid, sig):
        if sig == signal.SIGTERM:
            sent.append((pid, jid in core._limited, ("group", pid) in core._stopped_now))
        else:
            real(pid, sig)

    def stop(_seconds):
        if sent:
            return
        assert core._stopped_now
        if end == "guard":
            core._stops[jid]["asked_at"] -= 10
            core.guard_tick(sample(1))
        else:
            core.request_stop(jid)

    monkeypatch.setattr(os, "killpg", signal_group)
    rec.budget.owed = 1.0
    core.limit_cycle(rec, sleep=stop, clock=lambda: stage.t)
    core.limits_tick()
    assert sent == [(stage.proc.pid, False, False)]
    assert jid not in core._limited and core._stops[jid]["stage"] == "term"


@posix
def test_what_has_left_the_group_is_stopped_too(stage):
    p = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        stage.core.limits_tick()
        assert stage.rec.targets == (("group", stage.proc.pid, stage.rec.who[2]),)
        stage.rec.job.members[p.pid] = (0, "sleep", p.pid)      # (as if a process of the job had started it)
        assert [x[:2] for x in stage.rec.processes()] == [("group", stage.proc.pid), ("pid", p.pid)]
    finally:
        p.kill()
        p.wait()


@pytest.fixture
def runner(stage):
    """A job that starts something in a group and something in a session of its own. -> (its id, its pid, the other two)"""
    code = ("import subprocess, os, time\n"
            "kids = [subprocess.Popen(['sleep', '60'], **kw).pid for kw in ({'preexec_fn': os.setpgrp}, {'start_new_session': True})]\n"
            "print(*kids, flush=True); time.sleep(60)")
    p = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, stdout=subprocess.PIPE)
    kids = [int(w) for w in p.stdout.readline().split()]
    r = stage.core.create_job({"label": "tests", "pid": p.pid, "self_pid": True, "self_pgid": True})
    yield r["job_id"], p.pid, kids
    stage.core.heat_release_all(including_frozen=True)
    for pid in kids + [p.pid]:
        os.kill(pid, signal.SIGKILL)
    p.wait()
    p.stdout.close()


def stopped(pid):
    return psutil.Process(pid).status() == psutil.STATUS_STOPPED


@posix
def test_pause_also_stops_what_has_left_the_group(stage, runner):
    core, (jid, pid, kids) = stage.core, runner
    core.request_pause(jid)
    assert core.job(jid)["state"] == "paused"
    until(lambda: all(map(stopped, [pid] + kids)), "all of it stands still")
    core.request_resume(jid)
    until(lambda: not any(map(stopped, [pid] + kids)), "all of it runs again")
    assert not core._stopped_now


@posix
def test_the_machine_cap_also_slows_what_has_left_the_group(stage, runner):
    core, (jid, pid, kids) = stage.core, runner
    core.cpu_cap.update(limit_pct=50, active=True, duty=0.5)
    core.settings()["cpu_cap_pct"] = 50
    core._throttle_sync()
    assert set(kids) <= {p for _kind, p, _s in core.throttle_plan[1]}
    assert set(kids) <= set(core._controlled_times()[jid][1])         # (else their CPU counts as that of other programs)
    seen = []
    assert core.throttle_cycle(sleep=lambda s: seen.append([(k, p) in core._stopped_now for k, p in [("group", pid)] + [("pid", k) for k in kids]]))
    assert seen == [[True] * 3, [False] * 3]


@posix
def test_a_slowed_job_never_stands_still_for_longer_than_with_a_limit_of_its_own(stage):
    core, slept = stage.core, []
    core.cpu_cap.update(limit_pct=10, active=True, duty=core_pkg.CPU_DUTY_FLOOR)
    core.settings()["cpu_cap_pct"] = 10
    core._throttle_sync()
    assert core.throttle_cycle(sleep=slept.append)
    assert slept[0] <= job_limits.MOST_STOP_S and slept[0] / sum(slept) == pytest.approx(1 - core_pkg.CPU_DUTY_FLOOR)


@posix
def test_neither_does_a_slowed_job_that_uses_less_than_its_own_limit(stage):
    core = stage.core
    core.limits_tick()
    assert [stage.cycle(0.5) for _ in range(3)] == [0] * 3
    core.cpu_cap.update(limit_pct=10, active=True, duty=core_pkg.CPU_DUTY_FLOOR)
    core.settings()["cpu_cap_pct"] = 10
    core._throttle_sync()
    stops = [stage.cycle(0.5) for _ in range(5)]
    assert max(stops) <= job_limits.MOST_STOP_S
    assert stops[-1] / (stops[-1] + stage.rec.run) == pytest.approx(1 - core_pkg.CPU_DUTY_FLOOR)


@posix
def test_pause_leaves_alone_what_somebody_else_has_stopped(stage, runner):
    core, (jid, pid, kids) = stage.core, runner
    os.kill(kids[0], signal.SIGSTOP)
    until(lambda: stopped(kids[0]), "it is stopped")
    core.request_pause(jid)
    core.request_resume(jid)
    until(lambda: not stopped(kids[1]), "the other one runs again")
    assert stopped(kids[0])


def test_a_coordinator_that_the_job_started_is_not_part_of_it():
    """...and neither is what that starts: the watchdog has to run while the job is paused."""
    there = {10: (1, 10, 10, 1, "job"), 11: (10, 10, 10, 2, "loadcap"), 12: (11, 12, 12, 3, "coordinator"), 13: (12, 13, 13, 4, "sh"),
             14: (10, 14, 14, 5, "test")}
    system = SimpleNamespace(pids=lambda: set(there), info=there.get)
    job = job_memory.Job(system, 10, lambda: 12)
    job.look()
    assert set(job.members) == {10, 11, 14}


@posix
def test_limits_of_a_running_job_are_checked_strictly(stage):
    core, jid = stage.core, stage.jid
    for bad in ({}, [], None, {"max_cpus": 4}, {"max_cpu": "4"}, {"max_cpu": True}, {"max_cpu": 0}, {"max_cpu": -1}, {"max_cpu": 0.1},
                {"max_cpu": float("nan")}, {"max_ram": float("inf")}, {"max_ram": 0}, {"max_cpu": 2, "max_ram": "8GB"}):
        refused(400, core.limits_check, jid, bad)
    assert stage.change(max_cpu=3) == {"job_id": jid, "max_cpu": 3, "max_ram": None, "locked": False}
    core.limits_tick()
    assert stage.rec.limit == 3
    assert stage.change(max_cpu=None)["max_cpu"] is None
    core.limits_tick()
    assert jid not in core._limited
    assert "loadcap run" in refused(409, core.limits_check, jid, {"max_ram": 8})        # (it is not there to hold it)
    for other in ({"label": "waits"}, {"label": "cloud", "backend": "colab"}):
        refused(409, core.limits_check, core.create_job(other)["job_id"], {"max_cpu": 2})


@posix
def test_with_locked_limits_those_of_a_job_only_get_stricter(stage, monkeypatch):
    monkeypatch.setattr(core_pkg, "LIMITS_LOCKED", True)
    core, jid = stage.core, stage.jid
    for looser in ({"max_cpu": 3}, {"max_cpu": None}):
        assert refused(403, core.limits_check, jid, looser).startswith("max_cpu: not changed. Your limits are locked")
    api = lambda method, path, body=None: core.job(jid) if method == "GET" else stage.change(**body)  # noqa: E731
    out = run_limits.change(api, jid, max_cpu=1)
    assert "at most 1 core now in force" in out and "No undo from here" in out and "Undo:" not in out


@posix
def test_a_memory_limit_below_what_the_job_uses_is_refused_with_the_number(stage, monkeypatch):
    core, jid = stage.core, stage.jid
    core.db.update("jobs", "id", jid, {"waiter_pid": 1})
    monkeypatch.setattr(job_limits, "waiter_gone", lambda *a: False)
    monkeypatch.setattr(core, "_ram_used", lambda *a: int(5.301 * run_memory.GB))
    said = refused(409, core.limits_check, jid, {"max_ram": 4, "max_cpu": 1})
    assert "uses 5.31 GB now" in said and "nothing was changed" in said
    assert (core.job(jid)["max_cpu"], core.job(jid)["max_ram"]) == (2, None)
    stage.change(max_ram=6)
    assert core.job(jid)["max_ram"] == 6 and run_limits.look(job_limits.LIMITS_DIR, jid) == (6.0,)
    core.report_state(jid, {"state": "finished", "exited": True, "end_reason": "done"})
    assert run_limits.look(job_limits.LIMITS_DIR, jid) is None


@posix
@pytest.mark.parametrize("gone, words", [(False, "its `loadcap run` is from an older version"), (True, "no `loadcap run` that would hold it")])
def test_a_memory_limit_that_the_run_would_not_take_is_refused_with_the_reason(stage, monkeypatch, gone, words):
    stage.core.db.update("jobs", "id", stage.jid, {"waiter_pid": 1, "follows": False})      # (as after an upgrade)
    monkeypatch.setattr(job_limits, "waiter_gone", lambda *a: gone)
    assert words in refused(409, stage.core.limits_check, stage.jid, {"max_ram": 6})
    # (nor is it said to have none now: that run may hold its command to one that it hasn't told)
    assert words in refused(409, stage.core.limits_check, stage.jid, {"max_ram": None})


# ------------------------------------------------------------------------------------------------- Linux: the kernel
@pytest.fixture
def cgroup(tmp_path, monkeypatch):
    """The files of a scope that `loadcap run` has made, in an ordinary folder."""
    path = "/user.slice/app.slice/loadcap-run-77-1798400000.scope"
    top = tmp_path / "cgroup" / path[1:]
    (top / "job").mkdir(parents=True)
    (top / "cgroup.controllers").write_text("cpu memory pids\n")
    (top / "cgroup.subtree_control").write_text("\n")
    monkeypatch.setattr(job_cgroup, "ROOT", str(tmp_path / "cgroup"))
    monkeypatch.setattr(job_cgroup, "cgroup_of", lambda pid: path + "/job/worker")
    return top


@pytest.fixture
def its_cgroup(cgroup, stage, monkeypatch):
    """...and its command is the job of `stage`: the scope is named after that process."""
    top = cgroup.with_name("loadcap-run-%d-1798400000.scope" % stage.proc.pid)
    cgroup.rename(top)
    monkeypatch.setattr(job_cgroup, "cgroup_of", lambda pid: "/user.slice/app.slice/%s/job/worker" % top.name)
    return top


def test_a_job_inside_another_does_not_change_the_limits_around_it(cgroup):
    """An agent runs under `loadcap run --max-cpu 2`, and a command in its sandbox asks for a limit of 32."""
    assert job_cgroup.set_cpu(job_cgroup.of(77), 2)
    inner = job_limits.Limited("j_inner", ("group", 78, 1.0), 32)
    assert job_cgroup.of(78) is None and not inner.by_kernel()          # (it is held by pauses instead)
    assert (cgroup / "job" / "cpu.max").read_text() == "200000 100000"


@posix
def test_a_limit_that_the_user_has_put_around_loadcap_run_is_not_left(tmp_path, monkeypatch):
    """`systemd-run --user --scope -p MemoryMax=2G loadcap run --max-cpu 2 -- make`: make went into a scope of its own, without the 2 GB."""
    monkeypatch.setattr(job_cgroup, "ROOT", str(tmp_path))
    user = "/user.slice/user-%d.slice" % os.getuid()
    apps = user + "/user@%d.service/app.slice" % os.getuid()

    def put(path, name, text):
        (tmp_path / path[1:]).mkdir(parents=True, exist_ok=True)
        (tmp_path / path[1:] / name).write_text(text + "\n")

    for path in (user + "/session-3.scope", apps + "/run-1.scope", "/system.slice/runner.service"):
        for name, text in (("memory.max", "max"), ("memory.high", "max"), ("memory.swap.max", "max"), ("cpu.max", "max 100000"), ("cpuset.cpus", "")):
            put(path, name, text)
    put(user, "memory.max", "4294967296")                       # (all of the user: a scope is in there too)
    put(apps, "cpu.max", "400000 100000")
    assert not any(map(job_cgroup.limited, ("", "/", "/elsewhere", user + "/session-3.scope", apps + "/run-1.scope", "/system.slice/runner.service")))
    put(apps + "/run-1.scope", "memory.max", "2147483648")
    put(apps + "/builds.slice", "cpu.max", "200000 100000")
    put("/system.slice/runner.service", "cpuset.cpus", "0-3")
    assert all(map(job_cgroup.limited, (apps + "/run-1.scope", apps + "/builds.slice/run-2.scope", "/system.slice/runner.service/job")))
    put(user + "/session-3.scope", "memory.swap.max", "0")
    assert job_cgroup.limited(user + "/session-3.scope")


def test_the_kernels_limits_are_written_and_taken_away(cgroup):
    job = job_cgroup.of(77)
    assert job == str(cgroup / "job")
    assert job_cgroup.set_cpu(job, None) and not (cgroup / "job" / "cpu.max").exists()      # (nothing to take away)
    assert job_cgroup.set_cpu(job, 2.5)
    assert (cgroup / "job" / "cpu.max").read_text() == "250000 100000" and (cgroup / "cgroup.subtree_control").read_text() == "+cpu"
    assert job_cgroup.set_cpu(job, None) and (cgroup / "job" / "cpu.max").read_text() == "max 100000"
    job_cgroup.set_ram(job, 1 << 30)
    assert [(cgroup / "job" / n).read_text() for n in ("memory.max", "memory.swap.max", "memory.oom.group")] == [str(1 << 30), "0", "1"]
    (cgroup / "job" / "memory.current").write_text("900\n")
    (cgroup / "job" / "memory.stat").write_text("anon 500\nactive_file 200\ninactive_file 100\n")
    (cgroup / "job" / "memory.swap.current").write_text("50\n")
    assert job_cgroup.ram_used(job) == 650              # the file cache is given back by itself
    (cgroup / "cgroup.controllers").write_text("memory pids\n")         # systemd before 252 gives users no cpu controller
    assert not job_cgroup.set_cpu(job, 2)


@posix
def test_a_job_in_a_cgroup_is_held_by_the_kernel_and_never_stopped(its_cgroup, stage):
    core, jid = stage.core, stage.jid
    core.limits_tick()
    assert (its_cgroup / "job" / "cpu.max").read_text() == "200000 100000" and stage.view()["max_cpu_by"] == "kernel"
    assert not core.limit_plan(jid) and core.limit_cycle(stage.rec) is False and not stage.sent
    stage.change(max_cpu=4)
    core.limits_tick()
    assert (its_cgroup / "job" / "cpu.max").read_text() == "400000 100000"
    stage.change(max_cpu=None)
    core.limits_tick()
    assert (its_cgroup / "job" / "cpu.max").read_text() == "max 100000" and jid not in core._limited


@posix
def test_without_the_cpu_controller_the_job_is_stopped_for_moments(its_cgroup, stage):
    (its_cgroup / "cgroup.controllers").write_text("memory pids\n")
    stage.core.limits_tick()
    assert stage.view()["max_cpu_by"] == "pauses" and stage.rec.targets


# ------------------------------------------------------------------------- a limit that isn't held is never called held
@posix
def test_a_limit_that_cannot_be_held_is_said_and_tried_again(stage, monkeypatch):
    core, jid = stage.core, stage.jid
    works, real = {"v": False}, core._watchdog_sync
    monkeypatch.setattr(core, "_watchdog_sync", lambda: real() if works["v"] else False)
    core.limits_tick()
    view = stage.view()
    assert view["max_cpu_by"] is None and "crash" in view["max_cpu_problem"]
    core.limits_tick()
    assert [e["private"] for e in core.db.q("SELECT * FROM events") if "is not held" in e["msg"]] == [True]        # (said once)
    works["v"] = True                                   # it is tried again with every tick, also when the job is calm meanwhile
    stage.rec.near_at = 0
    core.limits_tick()
    view = stage.view()
    assert view["max_cpu_by"] == "pauses" and view["max_cpu_problem"] is None


@posix
def test_a_job_that_uses_more_than_its_limit_all_the_same_is_not_called_held(stage):
    """Whatever the reason: a process that may not be stopped, or one that its owner is not allowed to signal."""
    core = stage.core
    core.limits_tick()
    rec = stage.rec
    rec.plan = rec.targets = ()                         # (nothing of it can be stopped)
    for _ in range(400):
        stage.cycle(8.0)
    core.limits_tick()
    assert "uses more" in stage.view()["max_cpu_problem"]
    for _ in range(100):
        stage.cycle(1.0)
    core.limits_tick()
    assert stage.view()["max_cpu_problem"] is None


@posix
def test_a_job_that_another_program_slows_is_not_called_held(stage, monkeypatch):
    monkeypatch.setattr(stage.core, "_guarded", lambda kind, pid: True)
    stage.core.limits_tick()
    assert "another program" in stage.view()["max_cpu_problem"]
    monkeypatch.setattr(stage.core, "_alive", lambda j: False)          # (it has ended: there is nothing to hold)
    assert stage.view()["max_cpu_problem"] is None


# --------------------------------------------------------------------------- the kernel and loadcap say the same
def refuse(monkeypatch, *names):
    """The kernel takes nothing for these files."""
    real = job_cgroup.write

    def write(folder, name, text):
        if name in names:
            raise OSError(5, "Input/output error")
        real(folder, name, text)
    monkeypatch.setattr(job_cgroup, "write", write)


@posix
def test_a_cpu_limit_that_the_kernel_keeps_is_not_said_to_be_changed(its_cgroup, stage, monkeypatch):
    core, jid = stage.core, stage.jid
    core.limits_tick()
    refuse(monkeypatch, "cpu.max")
    for new in (None, 4):
        assert "still held to 2 cores" in refused(409, stage.change, max_cpu=new)
        core.limits_tick()
        view = stage.view()
        assert (view["max_cpu"], view["max_cpu_by"]) == (2, "kernel") and (its_cgroup / "job" / "cpu.max").read_text() == "200000 100000"


@posix
def test_a_memory_limit_is_changed_everywhere_or_nowhere(its_cgroup, stage, monkeypatch):
    core, jid, job = stage.core, stage.jid, its_cgroup / "job"
    monkeypatch.setattr(job_cgroup, "ram_used", lambda folder: 1 << 30)
    stage.change(max_ram=4)
    before = {n: (job / n).read_text() for n in ("memory.max", "memory.swap.max")}
    with monkeypatch.context() as mp:                   # `loadcap run` can't be told: the kernel isn't either
        mp.setattr(run_limits, "leave", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        assert "No space left" in refused(409, stage.change, max_ram=2)
    assert core.job(jid)["max_ram"] == 4 and {n: (job / n).read_text() for n in before} == before
    refuse(monkeypatch, "memory.max")                   # the kernel doesn't take it: what was written for it is put back
    assert "the CPU limit was" in refused(409, stage.change, max_ram=None, max_cpu=3)
    assert (core.job(jid)["max_ram"], core.job(jid)["max_cpu"]) == (4, 3) and run_limits.look(job_limits.LIMITS_DIR, jid) == (4.0,)
    assert {n: (job / n).read_text() for n in before} == before and (job / "cpu.max").read_text() == "300000 100000"


@pytest.mark.skipif(not sys.platform.startswith("linux") or not os.path.exists(BUS),
                    reason="needs a systemd user session")
@pytest.mark.parametrize("cpu", [True, False])
def test_in_a_real_scope_a_memory_limit_can_still_come_later(monkeypatch, cpu):
    """...also where systemd gives users no cpu controller (before 252): then the scope is kept for the memory."""
    if not cpu:
        monkeypatch.setattr(job_cgroup, "set_cpu", lambda folder, cores: False)
    code = "import sys\nsys.stdin.readline()\nm = b'1' * (300 << 20)"
    p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, start_new_session=True)
    held = None
    try:
        held = run_memory.Scope.around(p.pid, None, 1.0)
        mine = job_cgroup.cgroup_of(os.getpid())
        if job_cgroup.limited(mine):          # pytest itself runs under a limit: a scope would leave it
            assert held is None and job_cgroup.cgroup_of(p.pid) == mine
            return
        assert held is not None and job_cgroup.of(p.pid) == held.job
        assert job_cgroup.ram_used(held.job) is not None
        job_cgroup.set_ram(held.job, 100 << 20)
        p.communicate(b"\n", timeout=30)
        assert p.returncode == -signal.SIGKILL and held.over(p.returncode) == {}
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        if held is not None:
            held.keeper.communicate()


# --------------------------------------------------------------------------------------------------------- Windows
def test_windows_holds_the_limit_with_and_without_a_cap(tmp_path, monkeypatch):
    core = made_up.coordinator(tmp_path / "w.db", cores=10, cpu_pct=0.0)
    jobs, limits, cpu = [{"id": 1, "max_cpu": 2}, {"id": 2, "max_cpu": None}], {}, {1: 0.0, 2: 0.0}
    monkeypatch.setattr(core, "active_jobs", lambda cloud=False: jobs)
    monkeypatch.setattr(core, "_throttle_ok", lambda j: True)
    monkeypatch.setattr(core, "_authority", lambda j: ("group", j["id"], 1.0))
    monkeypatch.setattr(core, "_watchdog_sync", lambda: True)
    monkeypatch.setattr(system, "cpu_seconds", cpu.get, raising=False)
    monkeypatch.setattr(system, "machine_cpu_seconds", lambda: sum(cpu.values()), raising=False)
    monkeypatch.setattr(system, "limit_cpu", limits.__setitem__)
    core._cap_by_rate(1000, 0)
    assert limits == {1: 20}
    core._cap_by_rate(1001, 80)                         # a cap of 80 %: 20 for the first, the rest for the other
    assert limits == {1: 20, 2: 60}
    core._cap_by_rate(1002, 30)
    assert limits[1] + limits[2] <= 30.01 and limits[1] <= 20
    core._cap_by_rate(1003, 0)                          # the cap is lifted, the job's limit is not
    assert limits == {1: 20, 2: None}
    jobs[0]["max_cpu"] = None
    core._cap_by_rate(1004, 0)
    assert limits == {1: None, 2: None} and not core._rates


# ------------------------------------------------------------------------------------------------- option and default
@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path))
    return tmp_path / "config.json"


def test_the_default_comes_from_config_json(config, capsys):
    cores = lambda flag=None, cpu=None: run_limits.Cpu(flag, cpu).cores  # noqa: E731
    assert cores() is None
    config.write_text('{"job_max_cpu_cores": 6, "job_max_ram_gb": 8}')
    assert (cores(), cores(2.0), cores(0.0)) == (6, 2, None)
    assert (cores(cpu=4), cores(cpu=8)) == (6, 8)       # who names a size knows the command
    assert run_memory.default() == 8 and capsys.readouterr().err == ""
    config.write_text('{"job_max_cpu_cores": "6"}')
    with pytest.raises(ValueError, match="number of cores"):
        cores()


def test_locked_limits_hold_for_the_options_of_a_run_too(config, capsys, monkeypatch):
    monkeypatch.setattr(run_cmd, "ensure_up", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))       # (as far as it gets)
    monkeypatch.setattr(cli.system, "end_by_ctrl_c", lambda: None)

    def run(*argv):
        with pytest.raises(SystemExit) as e:
            cli.main(["run"] + list(argv) + ["--", "true"])
        return e.value.code, capsys.readouterr().err
    config.write_text('{"job_max_cpu_cores": 4, "job_max_ram_gb": 8}')
    assert run("--max-cpu", "0", "--max-ram", "0") == (130, "")
    config.write_text('{"job_max_cpu_cores": 4, "job_max_ram_gb": 8, "limits_locked": true}')
    for argv in (["--max-ram", "0"], ["--max-ram", "9"], ["--max-cpu", "0"], ["--max-cpu", "6"]):
        code, err = run(*argv)
        assert code == 2 and "run: %s %s: your limits are locked in" % tuple(argv) in err and str(config) in err, err
    assert "job_max_ram_gb is 8" in run("--max-ram", "0")[1]
    for argv in ([], ["--max-ram", "8", "--max-cpu", "2"], ["--ram", "12", "--max-ram", "12"]):       # stricter; or what --ram allows by itself
        assert run(*argv) == (130, ""), argv
    config.write_text('{"limits_locked": true}')        # there is nothing to go past
    assert run("--max-ram", "0", "--max-cpu", "0") == (130, "")


def test_bad_options_are_usage_errors(config, capsys):
    for argv in (["--cpu", "8", "--max-cpu", "4"], ["--max-cpu", "-1"], ["--max-cpu", "nan"], ["--max-cpu", "0.2"]):
        with pytest.raises(SystemExit) as e:
            cli.main(["run"] + argv + ["--", "true"])
        assert e.value.code == 2 and "max-cpu" in capsys.readouterr().err


def test_a_limit_that_was_asked_for_and_that_nobody_holds_keeps_the_command_from_running(config, capsys, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    asked = run_limits.Cpu(4.0, None)
    asked.registered({"job_id": "j_1", "state": "running"})             # an older coordinator: it does not repeat the limit
    with pytest.raises(run_max_wait.NotConfirmed, match="older version") as e:
        asked.check()
    assert run_max_wait.unconfirmed(*e.value.args) == 69 and "Leave out --max-cpu" in capsys.readouterr().err
    asked.registered({"max_cpu": 4.0})
    asked.check()
    asked.nested()
    with pytest.raises(run_max_wait.NotConfirmed, match="inside another loadcap job"):
        asked.check()
    asked.nested(outer=3.0)                             # the job around it is held to less: that is enough
    asked.check()
    assert capsys.readouterr().err == ""
    config.write_text('{"job_max_cpu_cores": 6}')
    default = run_limits.Cpu(None, None)                # nobody asked for it here: said, and the command runs
    default.check()
    default.check()
    assert capsys.readouterr().err.count("no CPU limit for this run") == 1


@posix
def test_without_a_coordinator(tmp_path):
    env = clean_env(LOADCAP_HOME=str(tmp_path), LOADCAP_URL="http://127.0.0.1:9", DBUS_SESSION_BUS_ADDRESS="unix:path=/nowhere")

    def run(*args):
        p = subprocess.run(RUN + list(args), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        return p.returncode, p.stdout, p.stderr
    rc, out, err = run("--max-cpu", "2", "--", "echo", "ran")
    assert (rc, out) == (69, "") and "--max-cpu can't be confirmed without the coordinator" in err and "Leave out --max-cpu" in err
    rc, out, err = run("--max-cpu", "2", "--max-ram", "1", "--", "echo", "ran")       # (a watcher for the memory is there already)
    assert (rc, out) == (69, "") and "--max-cpu can't be confirmed without the coordinator" in err
    (tmp_path / "config.json").write_text('{"job_max_cpu_cores": 2}')
    rc, out, err = run("--", "echo", "ran")
    assert (rc, out) == (0, "ran\n") and "no CPU limit for this run" in err


def test_the_sandbox_queue_takes_only_numbers():
    ok = {"op": "limits", "q": 3, "cpu": 4, "ram": 0}
    assert sandbox_queue.valid(ok) and "limits" in sandbox_server.CAN
    for bad in ({"cpu": "4"}, {"cpu": -1}, {"ram": True}, {"cpu": float("nan")}, {"dir": "/tmp"}):
        assert not sandbox_queue.valid(dict(ok, **bad)), bad


def test_a_sandboxed_run_hears_whether_its_limit_was_taken(monkeypatch):
    client = sandbox_queue.Client.__new__(sandbox_queue.Client)
    said = []
    monkeypatch.setattr(client, "reply", lambda: {"job_id": "j_1"})
    monkeypatch.setattr(client, "call", lambda op, wait, **f: said.append((op, f)) or {"job_id": "j_1"})
    client.last = {"can": ["limits"]}
    assert client._job({"max_cpu": 4.0, "max_ram": None})["max_cpu"] == 4 and said == [("limits", {"cpu": 4.0, "ram": 0})]
    client.last = {"can": []}                           # an older coordinator
    assert "max_cpu" not in client._job({"max_cpu": 4.0})


@posix
def test_a_sandboxed_run_without_limits_says_that_it_follows_them(monkeypatch, stage):
    """...so its first memory limit can come while it runs, where no cgroup would hold it."""
    core = stage.core
    client = sandbox_queue.Client.__new__(sandbox_queue.Client)
    client.last = {"can": ["limits"]}
    server = sandbox_server.Server.__new__(sandbox_server.Server)
    server.core = core
    jid = core.create_job({"label": "x"})["job_id"]
    monkeypatch.setattr(client, "reply", lambda: {"job_id": jid})

    def call(op, wait, **f):
        why = server._do({"id": 1, "job_id": jid, "said": []}, dict(f, op=op, q=1))
        if why:
            raise urllib.error.HTTPError("", 400, why, {}, None)
        return {"job_id": jid}
    monkeypatch.setattr(client, "call", call)
    assert not client._job({"max_cpu": None, "max_ram": None}).get("max_cpu")
    core.db.update("jobs", "id", jid, {"pid": stage.proc.pid, "waiter_pid": 1})
    monkeypatch.setattr(job_limits, "waiter_gone", lambda *a: False)
    monkeypatch.setattr(core, "_ram_used", lambda *a: 1 << 20)
    core._ram_check(core.job(jid), stage.proc.pid, 2.0)             # (a 409 before)
    monkeypatch.setattr(client, "call", lambda op, wait, **f: (_ for _ in ()).throw(urllib.error.HTTPError("", 400, "not now", {}, None)))
    assert client._job({})["job_id"] == jid             # it asked for no limit: this is no reason not to run
    with pytest.raises(urllib.error.HTTPError):
        client._job({"max_ram": 2.0})


def test_the_file_of_a_job(tmp_path):
    where, jid = str(tmp_path / "limits-1"), "j_0123456789ab"
    assert run_limits.look(where, jid) is None
    run_limits.leave(where, jid, 8.0)
    assert run_limits.look(where, jid) == (8.0,)
    run_limits.leave(where, jid, None)
    assert run_limits.look(where, jid) == (None,)
    for text in ("", "[]", '{"max_ram": "8"}', '{"max_ram": -1}', '{"max_ram": true}'):
        (tmp_path / "limits-1" / (jid + ".json")).write_text(text)
        assert run_limits.look(where, jid) is None, text
    with pytest.raises(ValueError):
        run_limits.leave(where, "../x", 8)
    run_limits.remove(where, jid)
    assert os.listdir(where) == []


def test_what_a_change_prints():
    def api(method, path, body=None):
        assert path.startswith("/jobs/j_1")
        return {"label": "build", "max_cpu": None, "max_ram": 8.0} if method == "GET" else dict({"job_id": "j_1", "max_cpu": None, "max_ram": 8.0}, **body)
    assert run_limits.change(api, "j_1", max_cpu=4.0) == \
        "'build': at most 4 cores and 8 GB now in force (set for this job), was at most 8 GB\nUndo: loadcap limits --job j_1 --max-cpu off"
    assert run_limits.change(api, "j_1", max_ram=None) == \
        "'build': no limits of its own any more, was at most 8 GB\nUndo: loadcap limits --job j_1 --max-ram 8"
    assert run_limits.change(api, "j_1") == "'build': at most 8 GB"
    free = lambda method, path, body=None: dict({"job_id": "j_1", "label": "build", "max_cpu": None, "max_ram": None}, **body or {})     # noqa: E731
    assert run_limits.change(free, "j_1", max_cpu=1.0).startswith("'build': at most 1 core now in force (set for this job), had none before\nUndo: ")
    assert run_limits.change(free, "j_1", max_cpu=None).startswith("'build': no limits of its own (as before)\nUndo: ")


CPU, RAM = "the CPU limit is NOT held now: x is y", "the memory limit is NOT held now: z"


@pytest.mark.parametrize("more, limits, problem", [
    ({"max_ram": None}, "at most 2 cores", CPU), ({"max_ram": 8.0, "max_ram_problem": "z"}, "at most 2 cores and 8 GB", CPU + "; " + RAM)])
def test_a_limit_that_is_not_held_is_named_where_it_is_set_and_in_status(monkeypatch, capsys, more, limits, problem):
    job = dict({"id": "j_1", "job_id": "j_1", "label": "build", "state": "running", "pid": 7, "max_cpu": 2.0, "max_cpu_problem": "x is y"}, **more)
    out = run_limits.change(lambda method, path, body=None: job, "j_1", max_cpu=2.0)
    assert out.startswith("'build': %s set for this job, but %s. loadcap keeps trying\nUndo: " % (limits, problem))
    assert run_limits.change(lambda *a: job, "j_1") == "'build': %s; %s" % (limits, problem)
    monkeypatch.setattr(cli, "api", lambda *a, **k: {"jobs": [job]})
    status = lambda *more: cli.cmd_status(cli.build_parser().parse_args(["status"] + list(more)))  # noqa: E731
    status()
    assert "%s; %s" % (limits, problem) in capsys.readouterr().out
    status("--json")
    assert json.loads(capsys.readouterr().out)["jobs"][0]["reason"] == problem
    st = {"jobs": [job], "settings": {}, "mac": {"cores": 8, "ram_total_gb": 16.0}}
    row, = top.view(st, [(job, "running", None, None)], SimpleNamespace(of=lambda j: None), 0)["running"]
    assert (RAM in row["notes"]) == (RAM in problem)


def test_what_loadcap_run_says_about_its_memory_watcher(stage):
    core, jid = stage.core, stage.jid
    core.db.update("jobs", "id", jid, {"max_ram": 4.0})
    problem = lambda: stage.view()["max_ram_problem"]  # noqa: E731
    for bad in (None, {}, {"state": "x"}, {"state": None}, {"state": ["killed"]}, {"state": "killed", "why": "my text"}):
        refused(400, core.ram_watch, jid, bad)
    assert problem() is None
    for _ in range(2):
        core.ram_watch(jid, {"state": "killed"})
        assert "again and again" in problem() and core.limit_answer(jid)["max_ram_problem"] == problem()
        core.ram_watch(jid, {"state": "ok"})
        assert problem() is None
    said = [e for e in core.db.q("SELECT * FROM events") if "memory limit" in e["msg"]]
    assert len(said) == 1 and said[0]["private"]
    core.ram_watch(jid, {"state": "start"})
    core.db.update("jobs", "id", jid, {"max_ram": None})
    assert problem() is None                            # no limit, nothing to hold


def test_loadcap_limits_job(monkeypatch, capsys):
    asked = []

    def api(method, path, body=None):
        asked.append((method, path, body))
        return dict({"job_id": "j_1283f29f514f", "label": "build", "max_cpu": None, "max_ram": None}, **(body or {}))
    monkeypatch.setattr(cli, "api", api)

    def limits(*words):
        args = cli.build_parser().parse_args(["limits"] + list(words))
        return args.fn(args), capsys.readouterr().out
    assert limits("--job", "j_1283f29f514f", "--max-cpu", "2.5", "--max-ram", "512MB")[0] == 0
    assert asked[-1] == ("PUT", "/jobs/j_1283f29f514f/limits", {"max_cpu": 2.5, "max_ram": 0.5})
    limits("--job", "j_1283f29f514f", "--max-cpu", "off")
    assert asked[-1][2] == {"max_cpu": None}            # (what isn't named stays)
    assert limits("--job", "j_1283f29f514f") == (0, "'build': no limits of its own\n") and asked[-1][0] == "GET"
    asked.clear()
    for words in (["--max-cpu", "2"], ["--job", "j_1283f29f514f", "--cpu", "2"], ["--job", "../settings", "--max-cpu", "2"], ["--job", "j_1283f29f514f", "--json"],
                  ["--job", "j_1283f29f514f", "--max-cpu", "0.2"], ["--job", "j_1283f29f514f", "--max-ram", "0"], ["reset", "--job", "j_1283f29f514f"]):
        with pytest.raises(SystemExit) as e:
            limits(*words)
        assert e.value.code == 2 and "loadcap limits: error:" in capsys.readouterr().err and not asked, words


@pytest.mark.parametrize("change", [[], ["--max-cpu", "2"]])
def test_loadcap_limits_job_with_an_older_coordinator(monkeypatch, capsys, change):
    # (it doesn't know either that the job was started with --max-ram: "no limits of its own" could be wrong)
    monkeypatch.setattr(cli, "api", lambda method, path, body=None: {"id": "j_1283f29f514f", "label": "build"})
    args = cli.build_parser().parse_args(["limits", "--job", "j_1283f29f514f"] + change)
    assert args.fn(args) == 1
    assert "older than this command. Restart it: loadcap shutdown, then loadcap start" in capsys.readouterr().err


def test_status_json_has_the_limits(capsys):
    status_json.answer([("j_1", "build", "running", None, None, {"max_cpu": 4.0, "max_ram": None}), (None, "x", "queued", 1, None)])
    jobs = json.loads(capsys.readouterr().out)["jobs"]
    assert (jobs[0]["max_cpu"], jobs[0]["max_ram"]) == (4, None) and "max_cpu" not in jobs[1]


# ------------------------------------------------------------------------------------------------ with a coordinator
@pytest.fixture(scope="module")
def coordinator():
    with FrequentChecks() as inst:
        def api(path, method="GET", body=None):
            r = urllib.request.Request(inst.url + path, None if body is None else json.dumps(body).encode(),
                                       {"Content-Type": "application/json"}, method=method)
            return json.loads(urllib.request.urlopen(r, timeout=10).read().decode())
        inst.api = api
        yield inst


@posix
def test_a_real_job_is_held_and_its_memory_limit_can_be_changed(coordinator):
    api = coordinator.api
    code = "import os, sys, time\nprint(os.environ.get('GOMAXPROCS'), flush=True)\n" \
           "sys.stdin.readline()\nm = b'1' * (400 << 20)\ntime.sleep(60)"
    # (`loadcap run` looks for a new limit once a second)
    quick = [sys.executable, "-c", "from loadcap import cli, run_limits; run_limits.LOOK_S = 0.1; cli.main()", "run"]
    p = subprocess.Popen(quick + ["--max-cpu", "1", "--ram", "0.1", "--label", "held", "--", sys.executable, "-c", code],
                         env=coordinator.env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    try:
        assert p.stdout.readline() == "1\n"             # told to start that many workers
        job = until(lambda: next((j for j in api("/state")["jobs"] if j["label"] == "held" and j["max_cpu_by"]), None), "the limit")
        assert job["max_cpu"] == 1 and job["max_ram"] is None and "follows" not in job
        assert next(l for l in api("/leases") if l["job_id"] == job["id"])["cpu_cores"] == 1       # its guess of 2 was cut
        path = "/jobs/%s/limits" % job["id"]
        with pytest.raises(urllib.error.HTTPError) as e:
            api(path, "PUT", {"max_ram": 0.001})
        assert e.value.code == 409 and b" GB now" in e.value.read()
        assert api(path, "PUT", {"max_cpu": 2, "max_ram": 0.3})["max_ram"] == 0.3
        p.stdin.write("\n")
        p.stdin.flush()
        assert p.wait(timeout=30) == run_memory.EXIT
        err = p.stderr.read()
        assert "0.3 GB it may use (set while it ran)" in err, err
        assert api("/jobs/" + job["id"])["reason"] == "ended at its memory limit of 0.3 GB (set while it ran)"
    finally:
        if p.poll() is None:
            p.terminate()
            p.wait(timeout=20)


def test_a_limit_that_was_raised_during_the_look_counts():
    """The command has grown, as it now may, and the word about it is still in the pipe."""
    limits, word = [100], [300]

    class Grown(object):
        root, members, took = 7, {7: (1, "make")}, 0.0
        system = type("System", (), {"info": staticmethod(lambda pid: True)})
        look = end = lambda self: None
        used = lambda self, limit: (200, {7: 200})      # noqa: E731
        name = lambda self, pid: "make"                 # noqa: E731

    def wait(seconds):
        if word:
            limits[0] = word.pop()
            return False
        return True
    assert job_memory.watch(Grown(), limits, wait) is None and limits == [300]
    assert job_memory.watch(Grown(), [100], wait)["used"] == 200


@posix
def test_the_watchers_limit_goes_up_and_down(tmp_path):
    """run_memory.Watch.change, with a process that grows when it is told to."""
    code = "import sys\nm = []\nfor line in sys.stdin: m.append(b'1' * (int(line) << 20)); print('ok', flush=True)"
    p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)

    def grow(mb):
        p.stdin.write(b"%d\n" % mb)
        p.stdin.flush()
        return p.stdout.readline()
    try:
        limit = run_memory.Limit(0.2, None, ["x"])
        limit.child, limit.how = p, run_memory.Watch(int(0.2 * run_memory.GB))
        limit.how.begin(p.pid)
        limit.change(0.6)
        assert grow(300) == b"ok\n"
        time.sleep(0.6)
        assert p.poll() is None
        limit.change(None)
        assert grow(400) == b"ok\n"
        time.sleep(0.6)
        assert p.poll() is None
        limit.change(0.5)
        assert p.wait(timeout=20) == -signal.SIGKILL and limit.ended(p.returncode) == run_memory.EXIT
    finally:
        if p.poll() is None:
            p.kill()
        p.communicate()
