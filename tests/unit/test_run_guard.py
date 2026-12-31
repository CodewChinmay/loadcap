"""The command of a killed `loadcap run` ends too (run_guard.py): what is ended, what the history says, and above all what goes on.
What the runners of a CI system do is in test_run_ci.py."""
import json
import os
import signal
import subprocess
import sys
import urllib.error

import psutil
import pytest

from loadcap import job_memory, process_id, run_endings, run_guard
from instance import ROOT
from real_runs import gone
from test_run_nested import SMALL, coordinator, leases, start, until  # noqa: F401 (fixtures)

WORK = "import os, sys, time\nprint(os.getpid(), flush=True)\ntime.sleep(300)"


@pytest.fixture
def orphans():
    """Commands that may go on: they end with the test."""
    pids = []
    yield pids
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def job(coordinator, label):        # noqa: F811
    return next(j for j in coordinator.api("/jobs") if j["label"] == label)


def begin(start, coordinator, label, code=WORK, **env):         # noqa: F811
    """-> (loadcap run, its command's pid, its guard or None), once the coordinator knows the command"""
    p = start(*SMALL + ("-q", "--label", label, "--", sys.executable, "-c", code), **env)
    pid = int(p.stdout.readline())
    until(lambda: job(coordinator, label)["pid"] == pid, "the coordinator to know the command")
    return p, pid, next((c for c in psutil.Process(p.pid).children() if "loadcap-guard" in c.cmdline()), None)


def test_the_command_ends_and_the_history_says_why(coordinator, start, orphans):        # noqa: F811
    p, pid, guard = begin(start, coordinator, "killed")
    orphans.append(pid)
    p.kill()
    p.wait()
    until(lambda: gone(pid), "the command to end")
    until(lambda: job(coordinator, "killed")["reason"] == run_endings.KILLED, "its job to end")       # (on a busy Mac first "unknown")
    j = job(coordinator, "killed")
    assert (j["end_reason"], j["reason"]) == ("stopped", run_endings.KILLED) and j["run_s"] is not None
    until(lambda: not leases(coordinator, "granted") and gone(guard.pid), "nothing to be left")
    assert j["session_id"] not in [s["id"] for s in coordinator.api("/state")["sessions"] if s["status"] != "ended"]


def test_nobody_has_stopped_it(coordinator, start, orphans):     # noqa: F811
    """Both jobs end as "stopped": the reason tells them apart, and only a second Stop of the one that somebody stopped is no error."""
    for label, stops in (("by hand", True), ("by a kill", False)):
        p, pid, _ = begin(start, coordinator, label)
        orphans.append(pid)
        path = "/jobs/%s/stop" % job(coordinator, label)["id"]
        coordinator.api(path, "POST", {}) if stops else p.kill()
        p.wait()
        # (on a busy computer the coordinator may see the end first: "unknown", until the guard has said how. That has to come)
        until(lambda: job(coordinator, label)["state"] == "finished" and job(coordinator, label)["end_reason"] != "unknown", "the job to end, and why")
        j = job(coordinator, label)
        assert (j["end_reason"], j["reason"], bool(j["cancel_requested"])) == ("stopped", None if stops else run_endings.KILLED, stops)
        if stops:
            assert coordinator.api(path, "POST", {})["final"]
        else:
            with pytest.raises(urllib.error.HTTPError) as e:
                coordinator.api(path, "POST", {})
            assert e.value.code == 409


AT_ONCE = [sys.executable, "-c", """import os, signal, sys
sys.path.insert(0, %r)
from loadcap import cli, run_memory
popen = run_memory.Limit.popen
run_memory.Limit.popen = lambda *a, **k: (popen(*a, **k), os.kill(os.getpid(), signal.SIGKILL))
cli.main()""" % ROOT, "run"]


@pytest.mark.parametrize("limit, first", [((), ""), (("--max-ram", "1"), "trap '' TERM; ")])
def test_killed_before_it_could_say_which_process_the_command_is(coordinator, start, orphans, limit, first):         # noqa: F811
    """On a busy CI runner the clean-up at the end of a job came just then, and the build went on without anybody. The job beside it
    isn't touched. (The one that ignores SIGTERM ends after TERM_S. By then the coordinator has taken it for one that never started.)"""
    beside = start(*SMALL + ("--cpu", "1", "-q", "--", sys.executable, "-c", WORK))
    other = int(beside.stdout.readline())
    orphans.append(other)
    p = start(*SMALL + limit + ("--cpu", "1", "-q", "--label", "at once", "--", "sh", "-c", first + "echo $$; exec sleep 300"), run=AT_ONCE)
    pid = int(p.stdout.readline())
    orphans.append(pid)
    assert p.wait(45) == -signal.SIGKILL
    until(lambda: gone(pid), "the command to end")
    until(lambda: job(coordinator, "at once")["reason"] == run_endings.KILLED, "its job to end")
    until(lambda: len(leases(coordinator, "granted")) == 1, "its lease to be free")
    assert beside.poll() is None and not gone(other)
    beside.terminate()
    beside.wait(45)


def test_after_nohup_it_goes_on(coordinator, start, orphans):      # noqa: F811
    usual = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        p, pid, guard = begin(start, coordinator, "nohup")
    finally:
        signal.signal(signal.SIGHUP, usual)
    orphans.append(pid)
    assert guard is None        # (so nobody is there who could end it)
    p.kill()
    p.wait()
    assert not gone(pid)


def test_only_the_end_of_loadcap_run_counts(coordinator, start, orphans):       # noqa: F811
    """Not that it is stopped (Ctrl-Z), nor a paused job, nor a coordinator that goes away. When it is killed meanwhile, the
    coordinator reads later how the command has ended."""
    p, pid, guard = begin(start, coordinator, "goes on")
    orphans.append(pid)
    waits = guard.cmdline()
    p.send_signal(signal.SIGSTOP)
    coordinator.api("/jobs/%s/pause" % job(coordinator, "goes on")["id"], "POST", {})
    until(lambda: psutil.Process(pid).status() == psutil.STATUS_STOPPED, "the job to be paused")
    coordinator.stop()
    try:
        until(lambda: psutil.Process(pid).status() != psutil.STATUS_STOPPED, "the coordinator to let it go on")
        assert guard.cmdline() == waits         # (still the shell that reads from the pipe)
        p.kill()
        p.wait()
        until(lambda: gone(pid) and gone(guard.pid), "the command to end")
    finally:
        coordinator.start()
    until(lambda: job(coordinator, "goes on")["state"] == "finished", "its job to end")
    j = job(coordinator, "goes on")
    assert (j["end_reason"], j["reason"]) == ("stopped", run_endings.KILLED)
    until(lambda: not leases(coordinator, "granted"), "the lease to be free")


def test_a_command_that_has_ended_leaves_no_guard(coordinator, start):          # noqa: F811
    p, pid, guard = begin(start, coordinator, "ends")
    p.terminate()
    assert p.wait(45) == 143 and gone(guard.pid)


# ---------------------------------------------------------------------------------------------- the guard by itself
def test_the_files_may_go_while_the_command_waits():
    """An upgrade with Homebrew takes the old folder away, and pipx or uv replace what is in it. `loadcap run` then ended with 1 as soon
    as its turn came, and the command went on without it."""
    p = subprocess.run([sys.executable, "-c", """import os, subprocess, sys, loadcap.run_cmd
guard = loadcap.run_cmd.run_guard.Guard()
loadcap.__path__ = []
guard.naming("j_1", "http://127.0.0.1:9")
guard.begin(os.getpid())
guard.end()
print(guard.its["job"] == "j_1")"""], capture_output=True, text=True, timeout=60, env=dict(os.environ, PYTHONPATH=ROOT))
    assert p.stdout == "True\n", p.stderr


def test_without_a_command_it_just_ends():
    guard = run_guard.Guard()
    waits = guard.proc
    guard.end()
    assert waits.returncode not in (None, 0, 126, 127) and guard.proc is None      # (it was told nothing)


@pytest.mark.parametrize("told, does", [(b"", ""), (b"one\n", "one"), (b"one\ntwo\n", "two"), (b"one\ntw", "one"), (b"one\nover\n", ""),
                                        (b"one\ntwo\nover\n", "")])
def test_what_the_shell_makes_of_the_words(told, does):
    p = subprocess.run(["/bin/sh", "-c", run_guard.WAIT, "loadcap-guard", "/bin/echo"], input=told, stdout=subprocess.PIPE, timeout=30,
                       env={"what": "from outside"})
    assert p.stdout.decode().strip() == does



@pytest.fixture
def signals(monkeypatch):
    """run_guard.main() without real processes: the signals it sends to the group. The first one ends it."""
    sent = []

    def group(_pgid, sig):
        sent.append(sig)
        return sig != 0
    monkeypatch.setattr(run_guard, "_group", group)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "job_memory", job_memory)
    return sent


def its(**more):
    return dict({"pid": 4242, "born": 7, "always": False, "job": "j_1", "session": None, "url": None, "folder": None, "reason": "r"}, **more)


@pytest.mark.parametrize("born, now, ends", [(7, 7, True), (7, None, True), (None, None, True), (7, 8, False), (None, 8, False)])
def test_a_group_that_is_somebody_elses_is_left_alone(signals, monkeypatch, born, now, ends):
    """Its leader has another start time, or there was none when the command had just been started. (A leader may end before its group.)"""
    monkeypatch.setattr(job_memory, "here", lambda: type("System", (), {"info": lambda _s, _pid: now and (1, 4242, 4242, now, "x")})())
    run_guard.main(its(born=born))
    assert signals == ([signal.SIGTERM, signal.SIGCONT, 0] if ends else [])


def test_what_nobody_takes_away_has_ended(monkeypatch):
    """Linux, in a container whose first process doesn't look after the others: the group is there for ever, but with nothing that runs."""
    sent, said, runs = [], [], [4242, 4243]

    def group(_pgid, sig):
        sent.append(sig)
        runs[:] = [] if sig == signal.SIGKILL else runs[1:]
        return True
    monkeypatch.setattr(run_guard, "_group", group)
    monkeypatch.setattr(run_guard, "_reports_itself", lambda _its: False)
    monkeypatch.setattr(run_guard, "_say_why", said.append)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "job_memory", job_memory)
    monkeypatch.setattr(job_memory, "here", lambda: type("System", (), {
        "pids": lambda _s: {1, 4242, 4243}, "info": lambda _s, pid: (1, 4242, 4242, 7, "x") if pid in runs else (0, 1, 1, 1, "init") if pid == 1 else None})())
    run_guard.main(its(url="http://x"))
    assert signal.SIGKILL not in sent and said


@pytest.mark.parametrize("answer, always, ends", [({"pid_self": 1}, False, False), ({"checkpoint_dir": "/c"}, False, False),
                                                  ({"pid_self": 1}, True, True), ({"pid_self": 0}, False, True), (None, False, True)])
def test_a_training_that_reports_by_itself_goes_on(signals, monkeypatch, answer, always, ends):
    """It is followed on the dashboard and can be started again. But not in a CI step, and not when nobody can say."""
    asked = []

    def ask(method, url, body=None):
        asked.append((method, url, body))
        if answer is None:
            raise OSError("nobody there")
        return answer
    monkeypatch.setattr(run_guard, "_ask", ask)
    monkeypatch.setattr(job_memory, "here", lambda: type("System", (), {"info": lambda _s, _pid: None})())
    run_guard.main(its(url="http://x", always=always))
    assert bool(signals) == ends == ("POST" in [a[0] for a in asked])


def test_a_command_starts_also_when_its_guard_was_ended():
    guard = run_guard.Guard()
    guard.proc.kill()
    guard.proc.wait()
    p = subprocess.run(["sh", "-c", "echo runs; kill -PIPE $$; exit 3"], preexec_fn=guard.naming("j_1"), stdout=subprocess.PIPE, timeout=60)
    assert (p.stdout, p.returncode) == (b"runs\n", -signal.SIGPIPE)         # (the signal does in the command what it does elsewhere)
    guard.end()


def test_it_finds_the_real_start_time():
    p = subprocess.Popen([sys.executable, "-c", WORK], stdout=subprocess.PIPE, start_new_session=True)
    told = []
    try:
        p.stdout.readline()
        guard = run_guard.Guard()
        guard.naming("j_1")
        real, guard._tell = guard._tell, lambda line: (told.append(line), real(line))
        guard.begin(p.pid)
        what = json.loads(told[0].decode())
        assert what["pid"] == p.pid and what["born"] == job_memory.here().info(p.pid)[3] and what["url"] is what["folder"] is None
        guard.end()
        assert p.poll() is None and process_id.birth(p.pid) is not None
    finally:
        p.kill()
        p.communicate()
