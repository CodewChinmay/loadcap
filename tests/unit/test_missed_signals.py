"""macOS: a signal to a process group misses a member that is forked at that moment, and a SIGSTOP is lost in a process that is just being
started. Pause and Stop reach it all the same. (The tests lose the signals themselves: they don't wait for the right moment.)"""
import os
import signal
import subprocess
import sys
import time

import psutil
import pytest

from loadcap.core import Core, procs
from loadcap.db import DB

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX signals")

# It starts a process at the beginning, and one more for every SIGUSR1.
JOB = r"""
import os, signal, subprocess, sys, time
def fork(*_):       # (os.write: the signal can come while the first one is still being printed)
    os.write(1, b"%d\n" % subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdout=subprocess.DEVNULL).pid)
signal.signal(signal.SIGUSR1, fork)
fork()
while True:
    time.sleep(1)
"""


class Job(object):
    def __init__(self, core):
        self.core = core
        self.proc = subprocess.Popen([sys.executable, "-c", JOB], stdout=subprocess.PIPE, start_new_session=True)
        self.pids = [self.proc.pid, int(self.proc.stdout.readline())]
        self.id = core.create_job({"label": "build", "pid": self.proc.pid, "self_pid": True, "self_pgid": True})["job_id"]

    def stopped(self):
        return [p for p in self.pids if psutil.Process(p).status() == psutil.STATUS_STOPPED]


@pytest.fixture
def job(tmp_path):
    core = Core(DB(str(tmp_path / "m.db")))
    j = Job(core)
    killpg = os.killpg
    yield j
    core.heat_release_all(including_frozen=True)
    try:
        killpg(j.proc.pid, signal.SIGKILL)
    except OSError:
        pass
    j.proc.communicate()


def until(f):
    end = time.monotonic() + 30
    while not f():
        assert time.monotonic() < end
        time.sleep(0.02)


@pytest.mark.parametrize("until_the_tick", [False, True])
def test_what_a_pause_has_missed_is_stopped_a_moment_later(job, monkeypatch, until_the_tick):
    core, real, lost = job.core, job.core._throttle_signal, []

    def loses(kind, pid, started, sig):         # (the group's reaches only its first process)
        if sig != signal.SIGSTOP or kind == "pid" and not until_the_tick:
            return real(kind, pid, started, sig)
        lost.append(pid)
        return kind == "pid" or real("pid", pid, started, sig)
    monkeypatch.setattr(core, "_throttle_signal", loses)
    core.request_pause(job.id)
    assert lost and core.job(job.id)["state"] == "paused"
    if until_the_tick:
        assert job.pids[1] not in job.stopped()
        monkeypatch.setattr(core, "_throttle_signal", real)
        until(lambda: core._continue_leftovers() or job.stopped() == job.pids)
    until(lambda: job.stopped() == job.pids)
    until(lambda: core._continue_leftovers() or core._frozen[job.id]["still"])
    os.kill(job.pids[1], signal.SIGCONT)        # (what somebody continues by hand after that is theirs)
    until(lambda: job.pids[1] not in job.stopped())
    core._continue_leftovers()
    time.sleep(0.1)
    assert job.stopped() == job.pids[:1]
    core.request_resume(job.id)
    until(lambda: not job.stopped())
    assert not core._stopped_now


def test_one_that_cannot_be_stopped_is_not_waited_for(job, monkeypatch):
    """sudo in a build: with every tick the others would be stopped again, also what somebody has continued."""
    real = os.kill

    def not_ours(pid, sig):
        if pid == job.proc.pid and sig == signal.SIGSTOP:
            raise PermissionError(1, "Operation not permitted")
        real(pid, sig)
    monkeypatch.setattr(os, "kill", not_ours)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: None)       # (the group's signal leaves it out)
    job.core.request_pause(job.id)
    until(lambda: job.core._continue_leftovers() or job.core._frozen[job.id]["still"])
    assert job.stopped() == job.pids[1:]


def test_a_process_that_the_sigterm_has_missed_gets_the_sigkill(job, monkeypatch):
    """With its parent gone nobody knew it any more."""
    core, real = job.core, os.killpg

    def misses_one(pgid, sig):
        if sig != signal.SIGTERM:
            return real(pgid, sig)
        os.kill(pgid, signal.SIGUSR1)
        job.pids.append(int(job.proc.stdout.readline()))
        for pid in job.pids[:2]:
            os.kill(pid, sig)
    monkeypatch.setattr(os, "killpg", misses_one)
    core.db.update("jobs", "id", job.id, {"desired": "paused", "exit_after_save": 1, "stop_gen": 1})
    r = {"gen": 1, "kind": "group", "pid": job.proc.pid, "started": core.groups[job.id]["started"]}
    assert core._signal_job(job.id, r, signal.SIGTERM)[0]
    job.proc.wait(20)
    assert core._authority(core.job(job.id)) == (r["kind"], r["pid"], r["started"])
    assert core._signal_job(job.id, r, signal.SIGKILL)[0]
    until(lambda: not procs.group_members(job.proc.pid))
