"""Real use: measuring what running jobs use, next to what they asked for. The clock and the readings are made up."""
import argparse
import os
import subprocess
import sys
import time
import types

import pytest

from loadcap import cli, core as core_pkg, run_limits, system
from loadcap.core import ApiError, real_use
from made_up import coordinator


class Machine(object):
    """16 cores, 64 GB. Each job uses what its function says, at every second since it started."""

    def __init__(self, core, clock):
        self.core, self.clock = core, clock
        self.jobs, self.other = {}, 0.0         # job id -> {rate, start, cpu}; cores that other programs use

    def add(self, cpu, rate, ram=1):
        """A `loadcap run` that asks for `cpu` cores. rate: cores it uses, a number or f(seconds since it started)"""
        c = self.core
        jid = c.create_job({"session_id": c.sid, "backend": "mac", "label": "x", "size_keys": ["a" * 32], "size_name": "make"})["job_id"]
        self.jobs[jid] = {"rate": rate if callable(rate) else lambda _s: rate, "start": None, "cpu": 0.0}
        c.request_lease({"session_id": c.sid, "job_id": jid, "cpu_cores": cpu, "ram_gb": ram})
        self.settle()
        return jid

    def lease(self, jid):
        return self.core.db.one("SELECT * FROM leases WHERE job_id=?", (jid,))

    def granted(self, jid):
        return self.lease(jid)["status"] == "granted"

    def settle(self):
        for n, (jid, j) in enumerate(self.jobs.items()):
            if j["start"] is None and self.granted(jid):
                j["start"] = self.clock["now"]
                self.core.groups[jid] = {"pgid": 900000 + n, "started": 0, "child": None, "adopted": True}

    def times(self, pgid):
        return {pgid: (list(self.jobs.values())[pgid - 900000]["cpu"], 0.0)}

    def run(self, seconds):
        for _ in range(int(seconds / 2)):
            self.clock["now"] += 2.0
            want = {jid: j["rate"](self.clock["now"] - j["start"]) for jid, j in self.jobs.items() if jid in self.core.groups}
            scale = min(1.0, 16.0 / max(1e-9, sum(want.values()) + self.other))        # a full machine is shared
            for jid, r in want.items():
                self.jobs[jid]["cpu"] += 2.0 * r * scale
            self.core.mac = dict(self.core.mac, cpu_pct=(sum(want.values()) + self.other) * scale / 16.0 * 100)
            self.core.schedule()
            self.settle()
            self.core.use_tick()
            self.core.learn_tick()


@pytest.fixture
def m(tmp_path, monkeypatch):
    clock = {"now": 1.9e9}
    monkeypatch.setattr(core_pkg, "now", lambda: clock["now"])
    c = coordinator(tmp_path / "s.db", 16, 50.0, cpu_pct=0.0)
    c.sid = c.register_session({"name": "agent"})["session_id"]
    machine = Machine(c, clock)
    monkeypatch.setattr(real_use, "group_times", machine.times)
    monkeypatch.setattr(c, "_job_rss_gb", lambda j: 0.5)
    return machine


# ------------------------------------------------------------------------------------- what is measured
def test_a_clock_that_is_set_back_stops_no_measuring(m):
    a = m.add(1, 8.0)
    m.run(60)
    assert m.core._used_cores(a)[0] == pytest.approx(8.0)
    m.clock["now"] -= 3600
    m.jobs[a]["rate"] = lambda s: 1.0
    assert m.core._used_cores(a) == (None, 0)           # (what was seen in the future says nothing)
    m.run(90)
    assert m.core._used_cores(a)[0] == pytest.approx(1.0)


def test_a_job_with_two_leases_is_compared_with_both_together(m):
    a = m.add(2, 11.0)
    m.run(60)
    assert m.core.use_view(m.lease(a))["over_cpu_cores"] == 11
    m.core.request_lease({"session_id": m.core.sid, "job_id": a, "cpu_cores": 8, "ram_gb": 1})
    both = m.core.db.q("SELECT * FROM leases WHERE job_id=? AND status='granted'", (a,))
    assert len(both) == 2
    for g in both:
        use = m.core.use_view(g)
        assert (use["asked_cpu_cores"], use["asked_ram_gb"], use["over_cpu_cores"]) == (10, 2, None)


def test_the_queue_counts_what_the_jobs_asked_for(m):
    m.add(8, 0.0), m.add(2, 12.0)
    m.run(400)
    assert m.granted(m.add(6, 0.0)) and not m.granted(m.add(1, 0.0))


def test_what_other_programs_use_never_contains_a_job(m):
    """`loadcap cap` says it to the user, who would blame other programs for what a new job uses."""
    m.other = 1.6
    m.run(10)
    assert m.core.cpu_cap["others_pct"] == pytest.approx(10)
    m.add(8, 8)
    for _ in range(10):
        m.run(2)
        assert m.core.cpu_cap["others_pct"] == pytest.approx(10, abs=0.2)
    m.run(40)
    m.other = 8
    m.run(60)
    assert m.core.cpu_cap["others_pct"] == pytest.approx(50)


def test_what_other_programs_use_beside_a_job_in_slices(m):
    """It is stopped at every second reading of the machine, and its own readings are averages of several seconds."""
    m.other = 1.6
    m.add(8, lambda s: 8 if int(s / 2) % 2 else 0)
    m.run(80)
    assert m.core.cpu_cap["others_pct"] == pytest.approx(10, abs=3)


def test_after_a_gap_the_measuring_starts_again(m):
    a = m.add(16, 2.0)
    m.run(200)
    m.clock["now"] += 3600          # the Mac slept
    assert m.core._used_cores(a) == (None, 0)
    m.run(60)
    assert m.core._used_cores(a) == (pytest.approx(2.0), pytest.approx(30, abs=6))


# ------------------------------------------------------------------------------------- what is shown
@pytest.mark.parametrize("asked, used, want", [(2, 3.1, 4), (2, 2.9, None), (0.2, 0.9, None), (8, 11.9, None), (8, 12, 12), (2, None, None), (0, 1.5, 2)])
def test_far_more_memory_than_asked_for(m, monkeypatch, capsys, asked, used, want):
    """One rule for `loadcap status`, `loadcap top` and the dashboard."""
    a = m.add(4, 1.0, ram=asked)
    m.core._use[a] = dict(m.core._use.get(a) or {"seen": []}, ram=used)
    st = m.core.build_state()
    assert st["jobs"][0]["use"]["over_ram_gb"] == want
    words = cli._use_words(st["jobs"][0]) or ""
    assert ("asked for %g GB, uses %s GB: next time run it with --ram %s" % (asked, used, want) in words) is bool(want)
    assert ("now: `loadcap stop %s` ends it" % a in words) is bool(want) and "--max-ram" not in words      # (no `loadcap run` that could hold it)


def test_what_can_be_done_now_about_a_job_that_uses_too_much(monkeypatch):
    monkeypatch.setattr(system, "WINDOWS", False)           # (the next test has its words there)
    j = {"id": "j_1", "waiter_pid": 5, "max_cpu": None, "max_ram": None}
    ram, cpu = "`loadcap limits --job j_1 --max-ram 3` ends it if it goes over 3 GB", "`loadcap limits --job j_1 --max-cpu 2` holds it to 2 cores"
    assert run_limits.over_now(j, gb=1.61) == ["`loadcap stop j_1` ends it", ram] and run_limits.over_now(j, cores=2) == [cpu]
    assert run_limits.over_now(j, 1.61, 2) == ["`loadcap stop j_1` ends it", ram, cpu]
    assert run_limits.over_now(j, 6, total=8) == ["`loadcap stop j_1` ends it"]         # (9 GB of 8: it would never get there)
    assert run_limits.over_now(dict(j, max_ram=2.0, max_cpu=4), 1.61, 2) == ["`loadcap stop j_1` ends it"]          # (it has limits)


def test_on_windows_no_memory_limit_is_advised_for_a_running_job(m, monkeypatch):
    """The coordinator refuses it there: `loadcap status`, `top` and the guard's event said it all the same."""
    j = {"id": "j_1", "waiter_pid": 5, "max_cpu": None, "max_ram": None, "label": "x"}
    monkeypatch.setattr(system, "WINDOWS", True)
    with pytest.raises(ApiError, match="can't be changed on Windows"):
        m.core._ram_check(j, 5, 3)
    assert run_limits.over_now(j, 1.61, 2) == ["`loadcap stop j_1` ends it", "`loadcap limits --job j_1 --max-cpu 2` holds it to 2 cores"]


def test_the_state_shows_asked_and_used(m, monkeypatch, capsys):
    a, b = m.add(4, 1.0), m.add(2, 11.0)
    m.run(60)
    c = m.add(16, 1.0)
    st = m.core.build_state()
    use = {j["id"]: j["use"] for j in st["jobs"]}
    assert use[a] == {"asked_cpu_cores": 4, "asked_ram_gb": 1, "used_cpu_cores": 1.0, "used_ram_gb": 0.5,
                      "over_cpu_cores": None, "over_ram_gb": None}
    assert use[b]["over_cpu_cores"] == 11 and use[c] is None
    assert "used_cpu_cores" not in str(m.core.public_snapshot())
    monkeypatch.setattr(cli, "api", lambda *_a, **_k: st)
    assert cli.cmd_status(argparse.Namespace(json=False)) == 0
    out = capsys.readouterr().out
    assert "asked for 4 cores and 1 GB, uses 1 core and 0.5 GB]" in out and "asked for 2 cores, uses 11: next time run it with --cpu 11, or hold it to 2 with --max-cpu 2" in out
    assert cli.cmd_status(argparse.Namespace(json=True)) == 0
    jobs = {j["id"]: j for j in cli.json.loads(capsys.readouterr().out)["jobs"]}
    assert jobs[a]["asked"] == {"cpu_cores": 4, "ram_gb": 1} and jobs[a]["used"] == {"cpu_cores": 1.0, "ram_gb": 0.5}
    assert "used" not in jobs[c]


@pytest.mark.parametrize("cmd, used, said", [("./gradlew build", 0.0, True), ("./gradlew build", 1.4, False), ("mvn verify", 0.0, False)])
def test_a_build_in_a_daemon_does_not_look_idle(cmd, used, said):
    """`gradlew` only waits while a daemon from an earlier build works: "uses 0 cores" looked as if it hung."""
    use = {"asked_cpu_cores": 2, "asked_ram_gb": 6, "used_cpu_cores": used, "used_ram_gb": 0.09}
    words = cli._use_words({"id": "j_1", "label": "build", "resume_cmd": cmd, "use": use})
    assert words.endswith("0.09 GB" + " (a daemon that ran before isn't counted)" * said)


# ------------------------------------------------------------------------------------- the readings
def test_ended_processes_are_counted_once():
    spent = real_use.spent
    # a compiler seen with 5 s ends after 2 more, and its parent collects it
    assert spent({1: (1.0, 0.0), 2: (5.0, 0.0)}, {1: (1.5, 7.0)}, [], 5) == (2.5, [])
    # ...a reading later
    s, owed = spent({1: (1.0, 0.0), 2: (5.0, 0.0)}, {1: (1.0, 0.0)}, [], 5)
    assert s == 0 and spent({1: (1.0, 0.0)}, {1: (1.0, 7.0)}, owed, 10) == (2.0, [])
    # one that lived between two readings only, and one whose parent never says so
    assert spent({1: (1.0, 0.0)}, {1: (1.0, 4.0)}, [], 5)[0] == 4.0
    assert spent({1: (0.0, 0.0)}, {1: (0.0, 9.0)}, [(5, 5.0)], 5 + real_use.REAP_S + 1) == (9.0, [])
    # the pid belongs to another process now
    assert spent({2: (5.0, 0.0)}, {2: (1.0, 0.0)}, [], 5)[0] == 1.0


def test_a_slow_reading_is_done_less_often(m, monkeypatch):
    a = m.add(4, 0.0)
    ticks = iter([100.0, 100.1])                       # (a third call would fail: memory is not read once more for learned.py)
    monkeypatch.setattr(real_use.time, "perf_counter", lambda: next(ticks))
    m.core.use_tick()
    m.core.learn_tick()
    assert m.core._learning[a]["n"] == 1
    assert m.core._use[a]["due"] - m.clock["now"] == pytest.approx(0.1 / 0.005)


def test_what_cannot_be_read_is_not_guessed(m, monkeypatch):
    a = m.add(8, 0.0)
    monkeypatch.setattr(real_use, "group_times", lambda _p: None)
    m.run(300)
    use = m.core.use_view(m.lease(a))
    assert use["used_cpu_cores"] is None and use["over_cpu_cores"] is None


@pytest.mark.skipif(os.name == "nt", reason="a group's CPU time is Windows' own number")
@pytest.mark.parametrize("told, counts, trusted", [((125, 3), 24e6, True), ((1, 1), 1e9, True), ((1, 1), 24e6, True), ((1, 1), 5e6, False)])
def test_the_unit_of_macos_cpu_times_is_checked(monkeypatch, told, counts, trusted):
    """An Apple chip; an Intel Mac; an Intel Python on an Apple chip, which is told nanoseconds: the CPU use of jobs was unknown there."""
    class Lib(object):
        def mach_timebase_info(self, base):
            base._obj.numer, base._obj.denom = told

        def proc_pid_rusage(self, pid, flavor, buf):
            buf._obj[2], buf._obj[3] = int(3 * counts), int(1 * counts)
            return 0
    monkeypatch.setattr(real_use.ctypes, "CDLL", lambda *a, **kw: Lib())
    monkeypatch.setattr(real_use, "time", types.SimpleNamespace(process_time=lambda: 4.0))
    got = real_use._mac_open()
    assert got[1] == pytest.approx(1 / counts) if trusted else got is False


@pytest.mark.skipif(os.name == "nt", reason="a group's CPU time is Windows' own number")
def test_real_processes_are_measured_with_their_ended_children():
    burn = "import time\nwhile time.process_time() < 0.4: pass\n"
    p = subprocess.Popen([sys.executable, "-c", "import subprocess, sys, time\nsubprocess.run([sys.executable, '-c', %r])\n"
                          "print(flush=True)\ntime.sleep(60)" % burn], stdout=subprocess.PIPE, start_new_session=True)
    try:
        p.stdout.readline()
        own, kids = real_use.group_times(p.pid)[p.pid]
        assert 0.35 < kids < 20 and own < 20        # (Linux counts in steps of 10 ms)
        assert real_use.cpu_times(p.pid) is not None
    finally:
        p.kill()
        p.communicate()
    t0 = time.process_time()
    while time.process_time() - t0 < 0.3:
        pass
    mine = time.process_time()
    assert sum(real_use.cpu_times(system.os.getpid())[:1]) == pytest.approx(mine, rel=0.3)
