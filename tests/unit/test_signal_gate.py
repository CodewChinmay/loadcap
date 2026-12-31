"""_signal_job, the only place that ends a job's process: nothing is sent for a request that doesn't hold any more, and a process that
loadcap has stopped is continued, or it could not save."""
import os
import signal
import subprocess
import sys

import pytest

from loadcap import system
from made_up import coordinator
from real_runs import gone, until

pytestmark = pytest.mark.skipif(system.WINDOWS, reason="POSIX signals")

# (short sleeps: Python calls the handler of a signal that comes right before a sleep only when that is over)
SAVES = "import signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *a: sys.exit(7))\nprint(flush=True)\nfor _ in range(600): time.sleep(0.2)"


@pytest.fixture
def core(tmp_path):
    c = coordinator(tmp_path / "s.db")
    c.peer_on, c.external_cap_path = False, None
    yield c
    c.heat_release_all(including_frozen=True)


@pytest.fixture
def job(core):
    """job(group) -> (its id, its process): a command of `loadcap run`, or a training that reports by itself."""
    started = []

    def start(group):
        p = subprocess.Popen([sys.executable, "-c", SAVES], stdout=subprocess.PIPE, start_new_session=True)
        started.append(p)
        p.stdout.readline()
        return core.create_job({"label": "train", "pid": p.pid, "self_pid": True, "self_pgid": group, "waiter": None})["job_id"], p
    yield start
    for p in started:
        p.kill()
        p.communicate()


def asked(core, jid):
    """What a stop request writes down, before anything has been sent."""
    core.db.update("jobs", "id", jid, {"state": "pausing", "desired": "paused", "reason": "user", "exit_after_save": 1})
    return core._stop_open(core.job(jid), force=True)


@pytest.mark.parametrize("group", [True, False])
@pytest.mark.parametrize("meanwhile, why", [
    (lambda core, jid, r: core.db.update("jobs", "id", jid, {"exit_after_save": 0, "desired": "running"}), "no longer asked to stop"),
    (lambda core, jid, r: core._stop_open(core.job(jid)), "no longer asked to stop"),
    (lambda core, jid, r: r.update(started=r["started"] - 5), "another process has taken the job over")],
    ids=["resumed", "asked anew", "another process"])
def test_nothing_is_sent_for_a_request_that_is_over(core, job, group, meanwhile, why):
    jid, p = job(group)
    r = asked(core, jid)
    meanwhile(core, jid, r)
    sent, said = core._signal_job(jid, r, signal.SIGTERM)
    assert not sent and why in said
    assert core._signal_job(jid, asked(core, jid), signal.SIGTERM)[0] and p.wait(20) == 7


def test_a_process_that_has_got_the_pid_of_a_job_is_not_ended(core, job):
    jid, p = job(False)
    born = core.job(jid)["pid_started"] - 5         # (the job's own process was an older one)
    core.db.update("jobs", "id", jid, {"pid_started": born})
    core._self_pids[jid] = (p.pid, born)
    r = asked(core, jid)
    assert (r["kind"], r["pid"]) == ("pid", p.pid)
    assert core._signal_job(jid, r, signal.SIGTERM) == (False, "pid %d now belongs to another process" % p.pid)


@pytest.mark.parametrize("group", [True, False])
def test_a_job_that_is_frozen_can_save_when_it_is_stopped(core, job, group):
    """If it got its SIGTERM and stayed frozen, it would be killed 30 s later, without its last save."""
    jid, p = job(group)
    j = core.job(jid)
    assert core._freeze_job(j, *core._authority(j))
    assert core._signal_job(jid, asked(core, jid), signal.SIGTERM)[0]
    assert p.wait(20) == 7 and not core._frozen and not core._stopped_now


@pytest.mark.parametrize("group", [True, False])
def test_a_job_that_the_cpu_cap_has_just_stopped_can_save_when_it_is_stopped(core, job, group):
    jid, p = job(group)
    core.cpu_cap.update(limit_pct=50, active=True, duty=0.25)
    core.settings()["cpu_cap_pct"] = 50
    core._throttle_sync()
    with core._throttle_lock:
        core._slice_stop(*core.throttle_plan[1][0])
    assert core._stopped_now
    assert core._signal_job(jid, asked(core, jid), signal.SIGTERM)[0]
    assert p.wait(20) == 7 and not core._throttled and not core._stopped_now


FORKS = r"""
import os, signal, subprocess, sys, time
def fork(*_):       # (os.write: the signal can come while the line below is still being printed)
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdout=subprocess.DEVNULL)
    os.write(1, b"%d\n" % p.pid)
signal.signal(signal.SIGUSR1, fork)
os.write(1, b"\n")
while True:
    time.sleep(1)
"""


def test_a_process_that_the_sigterm_has_missed_gets_the_sigkill(core, monkeypatch):
    """macOS: one that is forked while the group gets its SIGTERM doesn't get it. With its parent gone nobody knew it any more."""
    p = subprocess.Popen([sys.executable, "-c", FORKS], stdout=subprocess.PIPE, start_new_session=True)
    p.stdout.readline()
    jid = core.create_job({"label": "build", "pid": p.pid, "self_pid": True, "self_pgid": True, "waiter": None})["job_id"]
    real, born = os.killpg, []

    def misses_one(pgid, sig):
        if sig != signal.SIGTERM:
            return real(pgid, sig)
        os.kill(pgid, signal.SIGUSR1)
        born.append(int(p.stdout.readline()))
        os.kill(pgid, sig)
    monkeypatch.setattr(os, "killpg", misses_one)
    try:
        r = asked(core, jid)
        assert core._signal_job(jid, r, signal.SIGTERM)[0]
        p.wait(20)
        assert core._authority(core.job(jid)) == (r["kind"], r["pid"], r["started"])
        assert core._signal_job(jid, r, signal.SIGKILL)[0]
        until(lambda: gone(born[0]))
    finally:
        try:
            real(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.communicate()
