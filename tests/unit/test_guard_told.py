"""What a user is told when the memory guard ends a job that was paused, or one whose Resume was pressed meanwhile."""
import subprocess
import sys

import pytest

from loadcap import cli, job_words, process_id, report, run_endings, system, top
from made_up import ask, coordinator
from test_guard_queued import sample

FREE, SHORT = sample(14.0), sample(1.0)


@pytest.fixture
def core(tmp_path):
    c = coordinator(tmp_path / "told.db", cores=4, free=14.0)
    c.update_settings({"ram_headroom_gb": 2.4})
    c.guard_tick(FREE)
    return c


@pytest.fixture
def held(core, monkeypatch):
    """held(reason) -> (job id, its command) of a `loadcap run` that is paused for that reason, or runs (None), and that the
    guard has asked to stop."""
    procs = []

    def start(reason):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        procs.append(p)
        jid, _ = ask(core, "build", 2, 2, job={"resume_cmd": "make", "waiter": process_id.myself()})
        core.progress(jid, {"pid": p.pid, "self_pid": True, "self_pgid": True, "step": 0})
        if reason:
            core.db.update("jobs", "id", jid, {"state": "paused", "desired": "paused", "reason": reason, "paused_at": 1.0})
        core.guard_tick(SHORT)
        core.guard_tick(SHORT)
        assert core.guard["asked"]["job_id"] == jid and core.job(jid)["exit_after_save"]
        return jid, p

    def signalled(jid, r, sig):
        p = procs[-1]
        p.kill()
        p.wait()
        return True, "its process group"
    # (the same on every system: which processes belong to a command, and how they are ended, is not what is tried here)
    monkeypatch.setattr(core, "_leads_a_group", lambda pid: True)
    monkeypatch.setattr(core, "_group_state", lambda jid: "alive" if procs[-1].poll() is None else "dead")
    monkeypatch.setattr(core, "_signal_job", signalled)
    yield start
    for p in procs:
        p.kill()
        p.wait()


def guard_ends(core, jid):
    core._stops[jid]["asked_at"] -= 60
    core.guard_tick(SHORT)
    assert core._stops[jid]["stage"] == "term"


def says(core, jid):
    """Its `loadcap run` reports the end. -> the answer"""
    return core.report_state(jid, {"state": "finished", "exited": True, "wrapper": True, "end_reason": "failed", "reason": "exit code 143"})


@pytest.mark.parametrize("seen_first", [False, True])
def test_a_command_that_the_guard_ended_is_not_done_though_it_returned_0(core, held, seen_first):
    """turbo returns 0 when it is stopped, with nothing built. One that ends well before the signal is done."""
    done = {"state": "finished", "exited": True, "wrapper": True, "end_reason": "done"}
    jid, _ = held(None)
    guard_ends(core, jid)
    if seen_first:
        core.guard_tick(SHORT)
    assert run_endings.by_loadcap(core.report_state(jid, done), 0) == run_endings.BY_GUARD % 143
    assert report.ending(core.job(jid)) == "guard"
    core.guard_tick(FREE)
    jid, p = held(None)
    p.kill()
    p.wait()
    assert run_endings.by_loadcap(core.report_state(jid, done), 0) is None and core.job(jid)["end_reason"] == "done"


@pytest.mark.parametrize("reason, ended, is_said", [("exit code 1", False, False), ("exit code 1", True, True), ("exit code 143", False, True),
                                                    (run_endings.RAN_OUT, False, False)])
def test_a_command_that_the_guard_had_only_asked_failed_by_itself(core, held, reason, ended, is_said):
    """A test that fails in those 45 s: "it did not fail, run it again" would be wrong."""
    jid, _ = held(None)
    if ended:
        guard_ends(core, jid)
    answer = core.report_state(jid, {"state": "finished", "exited": True, "wrapper": True, "end_reason": "failed", "reason": reason})
    assert run_endings.by_loadcap(answer, 1) == (run_endings.BY_GUARD % 1 if is_said else None)
    assert core.job(jid)["reason"] == ("guard" if is_said else reason)


def test_nobody_is_ended_while_there_is_memory_though_the_trip_is_not_over_yet(core, held):
    jid, _ = held(None)
    core._stops[jid]["asked_at"] -= 60
    core.guard_tick(FREE)
    assert core.guard["status"] == "tripped" and core._stops[jid]["stage"] == "asked"
    core.guard_tick(SHORT)
    assert core._stops[jid]["stage"] == "term"


def test_a_job_that_even_sigkill_does_not_end_is_given_up_and_said_so(core, held, monkeypatch):
    """It hangs in the kernel, on a disk that is gone, say. The guard would wait for it and ask no other job."""
    jid, _ = held(None)
    monkeypatch.setattr(core, "_signal_job", lambda *a: (True, "its process group"))
    core._stops[jid]["asked_at"] -= 60
    for stage in ("term", "kill"):
        core.guard_tick(SHORT)
        assert core._stops[jid]["stage"] == stage
        core._stops[jid]["at"] -= 100
    core.guard_tick(SHORT)
    assert core._stops[jid]["stage"] == "coop" and core._target is None
    assert "still there 10 s after SIGKILL" in core.guard["last_action"]


def last_event(core):
    return core.db.one("SELECT * FROM events ORDER BY rowid DESC LIMIT 1")["msg"]


@pytest.mark.parametrize("reason", ["user", "heat", "sleep", None])
@pytest.mark.parametrize("seen_first", [False, True])
def test_the_guard_says_that_it_ended_a_paused_job(core, held, reason, seen_first):
    jid, _ = held(reason)
    assert core.job(jid)["reason"] == (reason or "guard")       # until it has ended, a pause is whose it was
    guard_ends(core, jid)
    assert core.job(jid)["reason"] == (reason or "guard")
    if seen_first:                                              # the coordinator sees the end before `loadcap run` tells it
        core.guard_tick(SHORT)
    answer = says(core, jid)
    assert run_endings.by_loadcap(answer, 143) == run_endings.BY_GUARD % 143
    assert seen_first or last_event(core) == "'build' finished (failed: swap/RAM guard)"
    j = core.job(jid)
    assert j["reason"] == "guard" and j["exited"] and report.ending(j) == "guard"


def test_a_pause_of_the_user_outlives_what_the_guard_asked(core, held):
    jid, _ = held("user")
    for _ in range(5):
        core.guard_tick(FREE)
    j = core.job(jid)
    assert core.guard["status"] != "tripped" and jid not in core._stops
    assert (j["state"], j["desired"], j["reason"], j["exit_after_save"]) == ("paused", "paused", "user", 0)


def test_a_pause_after_the_guard_has_asked_holds_the_job_once_memory_is_free(core, held, monkeypatch):
    """It ran on for up to 90 s, though the event said "it stays paused"."""
    frozen = []
    monkeypatch.setattr(core, "_freeze_job", lambda j, *a, **k: frozen.append(j["id"]) or True)
    jid, _ = held(None)
    core.request_pause(jid)
    assert core.job(jid)["state"] == "pausing" and not frozen       # (it may still save and exit, as it was asked to)
    for _ in range(5):
        core.guard_tick(FREE)
    j = core.job(jid)
    assert frozen == [jid] and (j["state"], j["desired"], j["reason"], j["exit_after_save"]) == ("paused", "paused", "user", 0)
    assert last_event(core).endswith("it stays paused (requested by you)")


def test_a_pause_of_the_user_outlives_a_restart_after_the_signal(core, held, monkeypatch):
    """A command may ignore SIGTERM. Were the guard its reason by then, a new coordinator would let it run on."""
    jid, _ = held("user")
    monkeypatch.setattr(core, "_signal_job", lambda *a: (True, "its process group"))
    guard_ends(core, jid)
    core._stops.clear()
    core._target = None
    core._stops_restore()
    assert jid in core._stops
    for _ in range(5):
        core.guard_tick(FREE)
    j = core.job(jid)
    assert (j["state"], j["desired"], j["reason"]) == ("paused", "paused", "user")


@pytest.mark.parametrize("reason", ["user", None])
@pytest.mark.parametrize("seen_first", [False, True])
def test_a_resume_while_memory_is_short_promises_only_what_happens(core, held, reason, seen_first):
    jid, _ = held(reason)
    core._stops[jid]["asked_at"] -= 15
    answer = core.request_resume(jid)
    said = last_event(core)
    assert "ends it in " in said and "s unless memory is free before. Once it has ended, run the command again" in said and "will resume" not in said
    assert "it goes on if memory is free soon" in job_words.answer("resume", jid, answer, core.job(jid))
    guard_ends(core, jid)
    if seen_first:
        core.guard_tick(SHORT)
        assert last_event(core).endswith("To repeat it, run the command again.")
    assert run_endings.by_loadcap(says(core, jid), 143) == run_endings.BY_GUARD % 143
    for _ in range(5):
        core.guard_tick(FREE)
    j = core.job(jid)
    assert (j["state"], j["desired"], j["reason"], j["resume_owed"]) == ("needs_relaunch" if seen_first else "finished", "paused", "guard", 0)


def test_a_resume_while_memory_is_short_counts_when_it_is_free(core, held):
    jid, _ = held("user")
    core.request_resume(jid)
    for _ in range(5):
        core.guard_tick(FREE)
    assert core.job(jid)["desired"] == "running" and core.job(jid)["state"] in ("running", "resuming")


@pytest.mark.parametrize("seen_first", [False, True])
def test_a_command_that_may_be_started_again_is_after_such_a_resume(core, held, monkeypatch, seen_first):
    monkeypatch.setattr("loadcap.core.jobs.ALLOW_RELAUNCH", True)
    again = []
    monkeypatch.setattr(core, "relaunch_tick", lambda only=None: only and again.append(only))
    jid, _ = held("user")
    core.request_resume(jid)
    assert "it will resume when memory is free" in last_event(core)
    guard_ends(core, jid)
    if seen_first:
        core.guard_tick(SHORT)
    answer = says(core, jid)
    for code in (143, 0):           # (0: dotnet build)
        assert run_endings.by_loadcap(answer, code) == run_endings.AGAIN % 143      # (an agent must not run it as well)
    assert core.job(jid)["state"] == "needs_relaunch" and not again
    for _ in range(5):
        core.guard_tick(FREE)
    assert core.job(jid)["state"] == "resuming" and jid in again


@pytest.mark.parametrize("action", ["pause", "stop", "cancel"])
def test_what_the_user_asks_after_such_a_resume_counts(core, held, monkeypatch, action):
    monkeypatch.setattr("loadcap.core.jobs.ALLOW_RELAUNCH", True)
    again = []
    monkeypatch.setattr(core, "relaunch_tick", lambda only=None: only and again.append(only))
    jid, _ = held("user")
    core.request_resume(jid)
    {"pause": core.request_pause, "stop": core.request_stop, "cancel": core.cancel}[action](jid)
    if action == "pause":
        guard_ends(core, jid)
    core.guard_tick(SHORT)
    assert run_endings.by_loadcap(says(core, jid), 143) != run_endings.AGAIN % 143
    for _ in range(5):
        core.guard_tick(FREE)
    j = core.job(jid)
    assert not again and (j["state"], j["desired"]) != ("resuming", "running") and not j["resume_owed"]


def test_only_a_job_that_the_guard_has_asked_is_said_to_wait_for_memory():
    """Resume of one that went silent only asks first whether its old run has ended: it stays paused too."""
    assert "memory" not in job_words.answer("resume", "j_1", {"state": "paused", "desired": "paused", "reason": "confirm", "exit_after_save": False})


def test_the_last_action_is_that_it_ended_the_job_also_where_that_happens_at_once(core, held, monkeypatch):
    monkeypatch.setattr(system, "STOPS_AT_ONCE", True)
    jid, _ = held(None)
    assert core.guard["last_action"].startswith("asked 'build' to save and stop")
    guard_ends(core, jid)
    assert core.guard["last_action"] == "ended 'build' (still running 45 s after it was asked to stop)"
    assert last_event(core) == "Guard " + core.guard["last_action"]


def test_a_reason_is_said_in_words(core, held):
    jid, _ = held(None)
    st = core.build_state()
    j = next(j for j in st["jobs"] if j["id"] == jid)
    assert "by the memory guard" in cli._about(j, "pausing", None, None, st)
    assert "by the memory guard" in top._why_there(j, False, "pausing", None, None, [], 0)
    assert "(now stopping, by the memory guard)" in job_words.answer("resume", jid, core.request_resume(jid), core.job(jid))
