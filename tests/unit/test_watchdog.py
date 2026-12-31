"""The small process that continues what the coordinator has stopped, should the coordinator die."""
import os
import signal
import subprocess
import sys
import time

import psutil
import pytest

from loadcap import process_id
from loadcap.core import Core, procs, throttle
from loadcap.core.procs import proc_started
from loadcap.db import DB


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_commands_that_end_just_now_do_not_leave_the_others_without(tmp_path, monkeypatch):
    """Pause of one job failed when another job's short command ended in that moment, and no CPU limit was held until the next look.
    In a big build with ninja one compiler after the other ends: with every try another one."""
    core = Core(DB(str(tmp_path / "w.db")))
    core.heat_live = True
    procs_ = [subprocess.Popen(["sleep", "60"], start_new_session=True) for _ in range(10)]
    stays, ending = procs_[0], procs_[1:]
    try:
        for p in procs_:
            core._frozen[str(p.pid)] = {"kind": "group", "pid": p.pid, "started": proc_started(p.pid), "extra": [], "at": 0}
        listed = throttle.ps_lstart

        def late(pids):
            if ending:
                p = ending.pop()
                p.kill()
                p.wait()
            return listed(pids)
        monkeypatch.setattr(throttle, "ps_lstart", late)
        assert core._watchdog_sync()
        assert core._wd.poll() is None and "-- -%d " % stays.pid in core._wd.args[2]
        monkeypatch.setattr(throttle, "ps_lstart", lambda pids: {})     # (one that runs must be known: else nothing may be stopped)
        core._wd_sig = None
        assert not core._watchdog_sync()
    finally:
        monkeypatch.undo()
        core._frozen.clear()
        core._watchdog_sync()
        for p in procs_:
            p.kill()
            p.wait()


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_a_command_that_leaves_its_group_with_the_stop_runs_on(tmp_path):
    """ninja gives every compiler a group of its own. Stopped at that moment, one was never continued, and the build hung."""
    core = Core(DB(str(tmp_path / "w.db")))
    code = """import os, time
if os.fork() == 0:
    while not os.path.exists("go"): time.sleep(0.01)
    os.setsid()
    open("left", "w").close()
time.sleep(60)"""
    job = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, cwd=str(tmp_path))
    try:
        while not psutil.Process(job.pid).children():
            time.sleep(0.01)
        child = psutil.Process(job.pid).children()[0]
        signal_ = core._throttle_signal

        def stop(kind, pid, started, sig):          # it leaves right before the stop, which it takes along
            if sig == signal.SIGSTOP:
                (tmp_path / "go").touch()
                while not (tmp_path / "left").exists():
                    time.sleep(0.01)
                child.suspend()
            return signal_(kind, pid, started, sig)
        core._throttle_signal = stop
        with core._throttle_lock:
            assert core._stop_one("group", job.pid, proc_started(job.pid))
        until = time.time() + 20
        while child.status() != psutil.STATUS_STOPPED:
            assert time.time() < until
            time.sleep(0.01)
        core._continue([("group", job.pid)])
        while child.status() == psutil.STATUS_STOPPED:
            assert time.time() < until, "it was never continued"
            time.sleep(0.01)
        assert not core._outside
    finally:
        for p in psutil.Process(job.pid).children() + [job]:
            p.kill()
        job.wait()


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_linux_needs_no_ps(tmp_path, monkeypatch):
    """Slim container images have no `ps`: there Pause, `loadcap cap` and --max-cpu did nothing."""
    monkeypatch.setattr(procs, "PS", str(tmp_path / "no-ps"))
    monkeypatch.setattr(procs, "LINUX", True)
    ours, reused = [subprocess.Popen(["sleep", "60"], start_new_session=True) for _ in range(2)]
    try:
        script = procs.SAME_PROC
        if not sys.platform.startswith("linux"):        # stand-ins for /proc/<pid>/stat, with a name that has blanks and a ")"
            for p in (ours, reused):
                (tmp_path / str(p.pid)).mkdir()
                (tmp_path / str(p.pid) / "stat").write_text("%d (a b) c) T %s %d 9 9\n" % (p.pid, " ".join("7" * 18), process_id.birth(p.pid)))
            script = script.replace("/proc/", "%s/" % tmp_path)
        monkeypatch.setattr(throttle, "SAME", script)
        core = Core(DB(str(tmp_path / "w.db")))
        stopped = [("group", p.pid) for p in (ours, reused)]
        targets = [("group", p.pid, proc_started(p.pid)) for p in (ours, reused)]
        seen = procs.ps_lstart([ours.pid, reused.pid])
        monkeypatch.setattr(throttle, "ps_lstart", lambda pids: {**seen, reused.pid: "1"})       # (it was another process)
        for p in (ours, reused):
            os.kill(p.pid, signal.SIGSTOP)
            while psutil.Process(p.pid).status() != psutil.STATUS_STOPPED:
                time.sleep(0.01)
        wd = core._watchdog_spawn(targets, stopped=stopped)
        wd.stdin.close()                                # (the coordinator is gone)
        assert wd.wait(timeout=30) == 0
        while psutil.Process(ours.pid).status() == psutil.STATUS_STOPPED:
            time.sleep(0.01)
        assert psutil.Process(reused.pid).status() == psutil.STATUS_STOPPED
    finally:
        for p in (ours, reused):
            p.kill()
            p.wait()


@pytest.mark.skipif(os.name == "nt", reason="process groups")
def test_without_a_watchdog_for_it_nothing_is_frozen(tmp_path, monkeypatch):
    """The one that is there for other jobs knows nothing of this one, and would leave it stopped."""
    core = Core(DB(str(tmp_path / "w.db")))
    core.peer_on = False
    job = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        monkeypatch.setattr(core, "_watchdog_sync", lambda: False)
        assert not core._freeze_job({"id": "j"}, "group", job.pid, proc_started(job.pid))
        assert not core._frozen and not core._stopped_now
    finally:
        job.kill()
        job.wait()
