"""Finding the busy children of agent CLIs, with processes that end while they are read."""
import os
import shutil
import subprocess
import sys
import time
import types

import psutil
import pytest

from loadcap import process_id
from loadcap.core import Core, jobs, procs, unwaited
from loadcap.db import DB


@pytest.fixture
def agent_child():
    """A process that calls itself codex, and the `sleep` it started. -> pid of the sleep"""
    sh = "/bin/sh"
    if os.path.basename(os.path.realpath(sh)) == "busybox":     # (Alpine's takes the name it is started by for the program to be)
        sh = shutil.which("bash") or pytest.skip("BusyBox's sh can't call itself codex, and there is no bash")
    agent = subprocess.Popen(["codex", "-c", "sleep 60 & wait"], executable=sh, start_new_session=True)
    try:
        end = time.time() + 10
        # between fork and exec the child still carries its parent's command line, and counts as an agent itself
        while "sleep" not in (names := {k.name(): k.pid for k in psutil.Process(agent.pid).children()}):
            assert time.time() < end, "the shell did not start its child"
            time.sleep(0.02)
        yield names["sleep"]
    finally:
        for p in psutil.Process(agent.pid).children() + [agent]:
            p.kill()
        agent.wait()


@pytest.mark.parametrize("method", ["cmdline", "name"])     # name() reads the command line of long names
def test_a_process_that_ends_while_it_is_read_does_not_hide_the_others(agent_child, monkeypatch, method):
    real = getattr(psutil.Process, method)

    def fails_for_one(self):
        if self.pid == os.getpid():
            raise SystemError("<built-in function proc_cmdline> returned a result with an error set")
        return real(self)

    monkeypatch.setattr(psutil.Process, method, fails_for_one)
    assert agent_child in procs.discover_agent_children()


def test_a_child_that_cannot_be_read_is_left_alone(agent_child, monkeypatch):
    def fails(self):
        if self.pid == agent_child:
            raise SystemError("<built-in function proc_cmdline> returned a result with an error set")
        return ["codex"] if self.pid == psutil.Process(agent_child).ppid() else []

    monkeypatch.setattr(psutil.Process, "cmdline", fails)
    assert agent_child not in procs.discover_agent_children()


def test_the_windows_of_a_desktop_app_are_no_commands_of_an_agent(agent_child, monkeypatch):
    real, names = psutil.Process.name, ["Claude Helper (Renderer)", "tsc"]
    monkeypatch.setattr(psutil.Process, "name", lambda self: names[0] if self.pid == agent_child else real(self))
    assert agent_child not in procs.discover_agent_children()
    del names[0]
    assert agent_child in procs.discover_agent_children()


def test_an_agent_that_ends_while_it_is_looked_for_is_no_agent(monkeypatch):
    def fails(self):
        raise SystemError("<built-in function proc_cmdline> returned a result with an error set")
    monkeypatch.setattr(psutil.Process, "cmdline", fails)
    monkeypatch.setattr(psutil.Process, "terminal", lambda self: None)
    assert Core._agent_process(os.getpid()) is None and unwaited.started_by(os.getpid()) is None


def test_a_process_keeps_its_identity_when_the_system_clock_is_set(monkeypatch):
    """psutil (7.1 and later) moves create_time() along when the system clock is set; a job's process, recorded
    before that, must not look like another process afterwards (its lease went, and a second job was let in)."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        started = procs.proc_started(child.pid)
        booted = psutil.boot_time()
        monkeypatch.setattr(psutil._psplatform, "boot_time", lambda: booted + 90.0)
        assert procs.proc_state(child.pid, started) == "alive"
        assert procs.proc_started(child.pid) == started
    finally:
        child.kill()
        child.wait()


@pytest.fixture
def linux(monkeypatch):
    """Linux says when a process started in seconds since the boot, and its boot time moves when the clock is set."""
    clock, real, booted = types.SimpleNamespace(set_by=0), time.time, psutil.boot_time()
    born = {}
    monkeypatch.setattr(procs, "sys", types.SimpleNamespace(platform="linux"))
    monkeypatch.setattr(procs, "_boot_id", lambda: "this boot")
    monkeypatch.setattr(procs, "_BOOTED", booted)
    monkeypatch.setattr(jobs, "now", lambda: real() + clock.set_by)
    monkeypatch.setattr(psutil, "boot_time", lambda: booted + clock.set_by)
    monkeypatch.setattr(type(psutil.Process()._proc), "create_time", lambda self, monotonic=False: born[self.pid] - booted)
    children = []

    def command():
        children.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True))
        born[children[-1].pid] = real()
        return children[-1].pid
    clock.command = command
    yield clock
    for p in children:
        p.kill()
        p.wait()


def started_job(core, pid):
    sid = core.register_session({"name": "a"})["session_id"]
    jid = core.create_job({"session_id": sid, "backend": "mac", "label": "build", "waiter": process_id.myself()})["job_id"]
    core.db.update("jobs", "id", jid, {"waiter_pid": os.getpid(), "waiter_birth": 1.0})
    core.progress(jid, {"pid": pid, "self_pid": True, "step": 0})
    return jid


def test_linux_a_restart_after_the_clock_was_set_finds_the_running_jobs(linux, monkeypatch, tmp_path):
    jid = started_job(Core(DB(str(tmp_path / "s.db"))), linux.command())
    for linux.set_by in (7200, -7200):
        monkeypatch.setattr(procs, "_BOOTED", psutil.boot_time())       # (a new process reads it anew)
        core = Core(DB(str(tmp_path / "s.db")))
        assert core._alive(core.job(jid)) is True and jid not in core._ended_away
    monkeypatch.setattr(procs, "_boot_id", lambda: "the next boot")
    monkeypatch.setattr(procs, "_BOOTED", psutil.boot_time())
    core = Core(DB(str(tmp_path / "s.db")))
    assert core._alive(core.job(jid)) is False


@pytest.mark.parametrize("set_by", [7200, -7200])
def test_linux_a_job_that_starts_after_the_clock_was_set_shows_right_times(linux, tmp_path, set_by):
    core = Core(DB(str(tmp_path / "s.db")))
    linux.set_by = set_by
    jid = started_job(core, linux.command())
    view = core.job_view(core.job(jid))
    assert view["wait_s"] < 60 and abs(jobs.now() - view["started_at"]) < 60
    linux.set_by = 0                    # what is on record stays
    core.progress(jid, {"pid": view["pid"], "self_pid": True, "step": 1})
    assert core.job_view(core.job(jid))["started_at"] == view["started_at"]
