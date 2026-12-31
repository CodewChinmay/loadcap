"""What a job has started in a process group of its own (turbo, pnpm 11, `timeout` in a script, a browser) belongs to it: it is
measured, paused and stopped with it."""
import os
import signal
import subprocess
import sys
import time

import psutil
import pytest

from loadcap import job_memory
from loadcap.core import Core, procs, real_use
from loadcap.db import DB
from real_runs import cmdline, gone

pytestmark = pytest.mark.skipif(os.name == "nt", reason="a job's group has all its processes there")

# The parent starts one child in a group of its own and one in a session of its own, which starts another. A third gives itself to pid 1.
TREE = """
import subprocess, sys, time
sleep = [sys.executable, "-c", "import time; time.sleep(120)"]
a = subprocess.Popen([sys.executable, "-c", "import os, time; os.setpgid(0, 0); print(flush=True); time.sleep(120)"], stdout=subprocess.PIPE)
a.stdout.readline()
b = subprocess.Popen([sys.executable, "-c", "import subprocess, sys, time; print(subprocess.Popen(%r).pid, flush=True); time.sleep(120)" % (sleep,)],
                     stdout=subprocess.PIPE, start_new_session=True)
c = int(b.stdout.readline())
d = subprocess.run([sys.executable, "-c", "import subprocess; print(subprocess.Popen(%r, stdout=2, start_new_session=True).pid)" % (sleep,)],
                   stdout=subprocess.PIPE)
print(a.pid, b.pid, c, int(d.stdout), flush=True)
time.sleep(120)
"""


class Tree(object):
    def __init__(self, core):
        self.core = core
        self.proc = subprocess.Popen([sys.executable, "-c", TREE], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        *self.others, self.daemon = map(int, self.proc.stdout.readline().split())
        self.jid = core.create_job({"label": "build", "pid": self.proc.pid, "self_pid": True, "self_pgid": True, "waiter": None})["job_id"]

    def all_in_order(self, pids):
        """All of them, a parent before its child. Which of two siblings comes first depends on their pids."""
        _a, b, c = self.others
        return sorted(pids) == sorted(self.others) and pids.index(b) < pids.index(c)

    def stopped(self):
        return {p for p in [self.proc.pid, self.daemon] + self.others if psutil.Process(p).status() == psutil.STATUS_STOPPED}


@pytest.fixture
def tree(tmp_path):
    core = Core(DB(str(tmp_path / "t.db")))
    core.peer_on = False
    t = Tree(core)
    yield t
    core.heat_release_all(including_frozen=True)
    for p in [t.proc.pid, t.daemon] + t.others:
        try:
            os.kill(p, signal.SIGKILL)
        except ProcessLookupError:
            pass
    t.proc.communicate()


def until(f):
    end = time.monotonic() + 30
    while not f():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_they_are_found_and_measured(tree, monkeypatch):
    pid = tree.proc.pid
    assert tree.all_in_order([p for p, _started in procs.group_others(pid)])        # (and not the daemon)
    assert set(real_use.group_times(pid)) == {pid} | set(tree.others)
    assert {p.pid for p in tree.core._job_procs(tree.core.job(tree.jid))} == {pid} | set(tree.others)
    monkeypatch.setattr(procs.os, "getpid", lambda: tree.others[1])             # a coordinator that the job has started, and its children
    assert [p for p, _started in procs.group_others(pid)] == tree.others[:1]


def test_pause_and_resume_reach_them(tree):
    tree.core.request_pause(tree.jid)
    ours = {tree.proc.pid} | set(tree.others)
    until(lambda: tree.stopped() == ours)
    tree.core.request_resume(tree.jid)
    until(lambda: not tree.stopped())
    assert not tree.core._stopped_now


def test_what_is_started_while_the_others_are_being_stopped_is_stopped_too(tree, monkeypatch):
    real, calls = procs.group_others, []

    def late(pgid):
        calls.append(pgid)
        return real(pgid)[:-1] if len(calls) == 1 else real(pgid)
    monkeypatch.setitem(vars(sys.modules["loadcap.core.throttle"]), "group_others", late)
    tree.core.request_pause(tree.jid)
    until(lambda: tree.stopped() == {tree.proc.pid} | set(tree.others))


@pytest.mark.parametrize("until_the_tick", [False, True])
def test_what_a_pause_has_missed_is_stopped_a_moment_later(tree, monkeypatch, until_the_tick):
    """macOS loses a SIGSTOP that comes while a process is being started. (Here: all but the one for the first process.)"""
    core, real, lost = tree.core, tree.core._throttle_signal, []

    def loses(kind, pid, started, sig):
        if sig != signal.SIGSTOP or pid in lost and not until_the_tick:
            return real(kind, pid, started, sig)
        lost.append(pid)
        return kind == "group" and real("pid", pid, started, sig) or True
    monkeypatch.setattr(core, "_throttle_signal", loses)
    core.request_pause(tree.jid)
    ours = {tree.proc.pid} | set(tree.others)
    assert lost and core.job(tree.jid)["state"] == "paused"
    if until_the_tick:
        assert tree.stopped() != ours
        monkeypatch.setattr(core, "_throttle_signal", real)
    until(lambda: core._continue_leftovers() or tree.stopped() == ours)
    until(lambda: core._continue_leftovers() or core._frozen[tree.jid]["still"])
    os.kill(tree.others[0], signal.SIGCONT)         # (what somebody continues by hand after that is theirs)
    until(lambda: tree.others[0] not in tree.stopped())
    core._continue_leftovers()
    time.sleep(0.1)
    assert tree.others[0] not in tree.stopped()
    core.request_resume(tree.jid)
    until(lambda: not tree.stopped())
    assert not core._stopped_now


def test_one_that_cannot_be_stopped_is_not_waited_for(tree, monkeypatch):
    """sudo in a build: with every tick the others would be stopped again, also what somebody has continued."""
    real = os.kill

    def not_ours(pid, sig):
        if pid == tree.proc.pid and sig == signal.SIGSTOP:
            raise PermissionError(1, "Operation not permitted")
        real(pid, sig)
    monkeypatch.setattr(os, "kill", not_ours)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: None)       # (the group's signal leaves it out)
    tree.core.request_pause(tree.jid)
    until(lambda: tree.core._continue_leftovers() or tree.core._frozen[tree.jid]["still"])
    assert tree.stopped() == set(tree.others)


def test_what_the_watchdog_could_not_be_told_of_is_stopped_with_the_next_look(tree, monkeypatch):
    core, real, answers = tree.core, tree.core._watchdog_sync, [True, False]
    everything, looks = procs.group_others, []

    def late(pgid):
        looks.append(pgid)
        return everything(pgid)[:-1] if len(looks) == 1 else everything(pgid)
    monkeypatch.setitem(vars(sys.modules["loadcap.core.throttle"]), "group_others", late)
    monkeypatch.setattr(core, "_watchdog_sync", lambda: answers.pop(0) if answers else real())
    core.request_pause(tree.jid)
    until(lambda: tree.stopped() == {tree.proc.pid} | set(tree.others))
    assert not answers


def test_the_slices_of_a_cap_have_them(tree):
    core = tree.core
    core.cpu_cap.update(limit_pct=50, active=True, duty=0.25)
    core.settings()["cpu_cap_pct"] = 50
    core._throttle_sync()
    first, *others = [pid for _kind, pid, _started in core.throttle_plan[1]]
    assert first == tree.proc.pid and tree.all_in_order(others)


def test_the_slices_leave_out_what_has_a_terminal(tree, monkeypatch):
    """A shell there would see its command stop, and take the terminal back."""
    core = tree.core
    monkeypatch.setitem(vars(sys.modules["loadcap.core.throttle"]), "has_terminal", lambda pid: pid == tree.others[1])
    core.cpu_cap.update(limit_pct=50, active=True, duty=0.25)
    core.settings()["cpu_cap_pct"] = 50
    core._throttle_sync()
    assert {pid for _kind, pid, _started in core.throttle_plan[1]} == {tree.proc.pid, tree.others[0], tree.others[2]}


def test_stop_ends_them_too(tree):
    tree.core.request_pause(tree.jid)
    tree.core.request_stop(tree.jid)
    until(lambda: all(map(gone, tree.others)))
    assert psutil.pid_exists(tree.daemon)


def test_a_compile_server_that_other_builds_use_is_not_frozen_with_its_job(tmp_path):
    """dotnet leaves it in the process group of the job that needed it first."""
    server = tmp_path / "VBCSCompiler.py"
    server.write_text("import time\ntime.sleep(120)\n")
    core = Core(DB(str(tmp_path / "t.db")))
    core.peer_on = False
    start = "import subprocess, sys; print(subprocess.Popen([sys.executable, %r], stdout=2).pid)" % str(server)
    job = subprocess.Popen([sys.executable, "-c", "import subprocess, sys, time\nsubprocess.run([sys.executable, '-c', %r])\ntime.sleep(120)" % start],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        pid = int(job.stdout.readline())
        # (at first its parent is the process between them, which is in the job's group too)
        until(lambda: psutil.Process(pid).ppid() not in procs.group_members(job.pid) and
              "VBCSCompiler.py" in " ".join(cmdline(psutil.Process(pid))))
        jid = core.create_job({"label": "build", "pid": job.pid, "self_pid": True, "self_pgid": True, "waiter": None})["job_id"]
        core.request_pause(jid)
        until(lambda: psutil.Process(job.pid).status() == psutil.STATUS_STOPPED != psutil.Process(pid).status())
    finally:
        core.heat_release_all(including_frozen=True)
        os.killpg(job.pid, signal.SIGKILL)
        job.communicate()


def test_many_jobs_are_measured_with_one_look_at_all_processes(tree, monkeypatch):
    core, looks = tree.core, []
    monkeypatch.setattr(procs, "TABLE_S", 1000)         # (however slow this machine is)
    system = job_memory.Mac if sys.platform == "darwin" else job_memory.Linux
    real = system.pids
    monkeypatch.setattr(system, "pids", lambda self: looks.append(1) or real(self))
    jobs = [tree.jid] + [core.create_job({"label": "same"})["job_id"] for _ in range(5)]
    for jid in jobs:
        core.groups[jid] = core.groups[tree.jid]
        core.db.insert("leases", {"id": "l" + jid, "job_id": jid, "backend": "mac", "status": "granted", "cpu_cores": 1, "ram_gb": 1,
                                  "created_at": procs.now()})
    core.use_tick()
    assert len(looks) == 1 and all(set(core._use[jid]["times"]) == {tree.proc.pid} | set(tree.others) for jid in jobs)
    core._look_again([{"job_id": jid} for jid in jobs])
    assert len(looks) == 2
    assert set(core._controlled_times()) == set(jobs) and len(looks) == 3
    for _ in range(2):          # (for a signal it is always looked again)
        procs.group_others(tree.proc.pid)
    assert len(looks) == 5


def test_a_slice_looks_twice_however_many_jobs_it_stops(tree, monkeypatch):
    core, looks = tree.core, []
    monkeypatch.setattr(procs, "TABLE_S", 1000)
    monkeypatch.setitem(vars(sys.modules["loadcap.core.throttle"]), "discover_agent_children", lambda **_: {})
    more = [subprocess.Popen(["sleep", "120"], start_new_session=True) for _ in range(4)]
    try:
        for p in more:
            core.create_job({"label": "more", "pid": p.pid, "self_pid": True, "self_pgid": True, "waiter": None})
        core.cpu_cap.update(limit_pct=50, active=True, duty=0.25)
        core.settings()["cpu_cap_pct"] = 50
        system = job_memory.Mac if sys.platform == "darwin" else job_memory.Linux
        real = system.pids
        monkeypatch.setattr(system, "pids", lambda self: looks.append(1) or real(self))
        core._throttle_sync()
        assert len(looks) == 1 and len(core.throttle_plan[1]) == 1 + len(tree.others) + len(more)
        ours, stopped = {tree.proc.pid} | set(tree.others) | {p.pid for p in more}, []

        def slept(_s):
            if not stopped:
                until(lambda: {p for p in ours if psutil.Process(p).status() == psutil.STATUS_STOPPED} == ours)
            stopped.append(len(looks))
        assert core.throttle_cycle(sleep=slept)
        assert stopped == [2, 3]            # (before the first SIGSTOP and after the last SIGCONT)
        until(lambda: not any(psutil.Process(p).status() == psutil.STATUS_STOPPED for p in ours))
        assert not core._stopped_now
    finally:
        core.heat_release_all(including_frozen=True)
        for p in more:
            p.kill()
            p.wait()
