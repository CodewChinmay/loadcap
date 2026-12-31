"""The CPU cap on Windows (core/fans.py, _cap_by_rate) with a pretended Windows, so it runs everywhere."""
import pytest

from loadcap import system
from loadcap.core import Core
from loadcap.db import DB


@pytest.fixture
def cap(tmp_path, monkeypatch):
    core = Core(DB(str(tmp_path / "cap.db")))
    core.mac = dict(core.mac, cores=1, cpu_pct=0.0)
    c = type("Cap", (), {})()
    c.core, c.cpu, c.machine, c.limits, c.calls, c.refuse, c.gone = core, {101: 0.0, 102: 0.0}, 0.0, {}, [], False, set()

    def limit(g, pct):
        c.calls.append((g, pct))
        if c.refuse and g not in c.gone:
            raise OSError(5, "Access is denied")
        c.limits[g] = pct
    monkeypatch.setattr(core, "active_jobs", lambda cloud=False: [{"id": g} for g in c.cpu])
    monkeypatch.setattr(core, "_throttle_ok", lambda j: True)
    monkeypatch.setattr(core, "_authority", lambda j: ("group", j["id"], 1.0))
    monkeypatch.setattr(core, "_watchdog_sync", lambda: True)
    monkeypatch.setattr(system, "cpu_seconds", lambda g: c.cpu.get(g), raising=False)
    monkeypatch.setattr(system, "machine_cpu_seconds", lambda: c.machine, raising=False)
    monkeypatch.setattr(system, "limit_cpu", limit)

    def second(t, pct, each):
        for g in c.cpu:
            c.cpu[g] += each
        c.machine += each * len(c.cpu)
        core._cap_by_rate(t, pct)
    c.second = second
    return c


def test_a_cap_that_is_lowered_a_little_is_lowered_for_every_job(cap):
    cap.second(1000, 50, 0)
    assert cap.limits == {101: 25, 102: 25}
    cap.second(1001, 49, 0.25)
    assert cap.limits == {101: 24.5, 102: 24.5}
    cap.second(1002, 49.4, 0.245)       # (up by less than half a percent each: not worth it)
    assert cap.limits == {101: 24.5, 102: 24.5}


def test_what_other_programs_use_varies_and_the_limits_are_written_seldom(cap):
    """With every write Windows starts counting afresh, so the jobs got 46 % and more under a cap of 40."""
    others = [2.0, 3.1, 2.4, 3.6, 2.2, 2.9, 3.4, 2.1, 3.0, 2.6] * 3
    for t, pct in enumerate(others):
        for g in cap.cpu:
            cap.cpu[g] += (cap.limits.get(g) or 0) / 100.0      # (all that they may have)
        cap.machine += sum(x or 0 for x in cap.limits.values()) / 100.0 + pct / 100.0
        cap.core._cap_by_rate(1000 + t, 40)
        if t > 5:
            assert 35 < sum(cap.limits.values()) <= 40 - pct + 0.51, (t, cap.limits)
    assert len([g for g, _ in cap.calls if g == 101]) <= len(others) / 4, cap.calls
    # but a program that needs much gets it with the next look, and the jobs get it back when that is over
    for t, pct, least, most in ((1030, 20, 19, 20.1), (1031, 2, 19, 20.1), (1036, 2, 35, 38.1)):
        for g in cap.cpu:
            cap.cpu[g] += (t - 1029 if t < 1032 else 5) * cap.limits[g] / 100.0
        cap.machine += (1 if t < 1032 else 5) * pct / 100.0
        cap.machine += sum((t - 1029 if t < 1032 else 5) * x / 100.0 for x in cap.limits.values())
        cap.core._cap_by_rate(t, 40)
        assert least <= sum(cap.limits.values()) <= most, (t, cap.limits)


def test_a_target_for_the_jobs_alone_does_not_look_at_other_programs(cap):
    for t in range(1000, 1004):
        cap.machine += 0.7                  # (other programs use 70 % of the machine)
        for g in cap.cpu:
            cap.cpu[g] += 0.2
        cap.machine += 0.4
        cap.core._cap_by_rate(t, 0, 40)
    assert cap.limits == {101: 20, 102: 20} and cap.core.cpu_cap["jobs"]["active"] and not cap.core.cpu_cap["active"]
    assert cap.core.cpu_cap["jobs"]["action"] == "holding the jobs at 40%: they use 40% and are slowed"
    cap.core._cap_by_rate(1004, 0, 0)
    assert cap.limits == {101: None, 102: None} and not cap.core.cpu_cap["jobs"]["active"]


def test_a_limit_that_cannot_be_lifted_is_tried_again_and_shown(cap):
    cap.second(1000, 50, 0)
    cap.refuse, cap.calls[:] = True, []
    for t in (1001, 1002):
        cap.second(t, 0, 0.1)
        assert cap.core.cpu_cap["active"] and "not lifted" in cap.core.cpu_cap["action"] and "Access is denied" in cap.core.cpu_cap["action"]
    assert cap.calls == [(101, None), (102, None)] * 2 and set(cap.core._rates) == {101, 102}
    cap.gone.add(101)                                   # this job has ended meanwhile
    cap.second(1003, 0, 0.1)
    assert set(cap.core._rates) == {102}
    cap.second(1004, 40, 0.1)                           # on again before it worked: both are held as usual
    assert set(cap.core._rates) == {101, 102}
    cap.refuse = False
    cap.second(1005, 40, 0.1)
    assert sum(cap.limits.values()) <= 40.01 and "not lifted" not in cap.core.cpu_cap["action"]
    cap.second(1006, 0, 0.1)
    assert cap.limits == {101: None, 102: None} and not cap.core._rates
    assert (cap.core.cpu_cap["active"], cap.core.cpu_cap["action"]) == (False, "")


@pytest.mark.parametrize("own, pct, jobs_pct", [(0.5, 0, 0), (None, 60, 0), (None, 0, 60), (0.5, 90, 0), (1, 0, 0)])
def test_what_a_held_job_used_is_not_learned_as_what_it_needs(cap, monkeypatch, own, pct, jobs_pct):
    core = cap.core
    monkeypatch.setattr(core, "active_jobs", lambda cloud=False: [{"id": g, "max_cpu": own} for g in cap.cpu])
    monkeypatch.setattr(core, "_used_gb", lambda j: 1.0)
    for g in cap.cpu:
        core.groups["job %d" % g] = {"pgid": g}
        core._learning["job %d" % g] = {"keys": [], "ram": 0.0, "n": 0, "hurt": False, "due": 0.0}
    for t in range(1000, 1004):
        cap.cpu[101] += (cap.limits.get(101) or 0) / 100.0      # (all that it may have)
        cap.cpu[102] += 0.05
        cap.machine += (cap.limits.get(101) or 0) / 100.0 + 0.05
        core._cap_by_rate(t, pct, jobs_pct)
        core.learn_tick()
    assert [core._learning["job %d" % g]["hurt"] for g in (101, 102)] == [own != 1, False], cap.limits        # (1: the whole machine)


def test_a_limit_that_the_run_has_set_itself_is_known_at_once_and_can_be_lifted(cap, monkeypatch):
    core = cap.core
    monkeypatch.setattr(system.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr("loadcap.core.jobs.proc_started", lambda pid: 1.0)
    sid = core.register_session({"name": "agent"})["session_id"]
    jid = core.create_job({"session_id": sid, "backend": "mac", "label": "x", "max_cpu": 0.5})["job_id"]
    core.progress(jid, {"pid": 101, "self_pid": True, "self_pgid": True, "held_cpu": 0.5, "step": 0})
    assert core._rates[101]["pct"] == 50 and core.limit_problem(core.job(jid)) is None
    monkeypatch.setattr(core, "active_jobs", lambda cloud=False: [{"id": 101}])     # (the user takes it away before the first round)
    core._cap_by_rate(1000, 0)
    assert cap.calls == [(101, None)] and not core._rates
