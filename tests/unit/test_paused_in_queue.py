"""A job that is paused while it waits in the queue does not start before Resume, and holds up nobody."""
# ruff: noqa: F811 (imported fixtures)
import json
import signal
import subprocess
import sys
import urllib.error

import pytest

from loadcap import process_id, run_cmd, run_max_wait, run_retry, run_wait, sandbox_status, system
from loadcap.core.config import ENDED_AWAY, ENDED_WAITING
from made_up import ask as run_asks, coordinator, lease
from test_run_endings import queued, real, shared  # noqa: F401 (real and shared are fixtures)
from test_run_retry import run, runs, world  # noqa: F401 (fixtures)

WAITER = process_id.myself()


@pytest.fixture
def core(tmp_path):
    return coordinator(tmp_path / "q.db")


def ask(c, label, cores=8, **job):
    """-> (job id, lease id)"""
    jid, got = run_asks(c, label, cores, job=job)
    return jid, got["lease_id"]


def test_the_activity_of_a_waiting_job_does_not_say_that_it_started(core):
    ask(core, "holder")
    jid, lid = ask(core, "waits")
    assert lease(core, lid)["status"] == "queued"
    said = [e["msg"] for e in core.db.q("SELECT msg FROM events WHERE job_id=?", (jid,))]
    assert "Job 'waits' added on mac" in said and not [m for m in said if "started" in m]
    sid = core.register_session({"name": "cloud"})["session_id"]
    cloud = core.create_job({"session_id": sid, "backend": "colab", "label": "training"})["job_id"]
    assert core.db.one("SELECT 1 AS x FROM events WHERE job_id=? AND msg=?", (cloud, "Job 'training' started on colab"))


def test_it_keeps_its_age_holds_nobody_up_and_comes_back_to_its_place(core):
    holder, held, behind, last = (ask(core, x) for x in ("holder", "held", "behind", "last"))
    asked = lease(core, held[1])["created_at"]
    for _ in range(2):          # (twice is the same as once)
        assert core.request_pause(held[0])["state"] == "paused"
    assert lease(core, held[1])["reason"] == "paused; `loadcap resume %s` lets it go on" % held[0]
    core.cancel(holder[0])
    assert [lease(core, x[1])["status"] for x in (held, behind, last)] == ["queued", "granted", "queued"]
    assert core.request_resume(held[0])["state"] == "running"
    assert not lease(core, held[1])["reason"].startswith("paused")
    core.cancel(behind[0])
    assert [lease(core, x[1])["status"] for x in (held, last)] == ["granted", "queued"]
    assert lease(core, held[1])["created_at"] == asked


def test_a_paused_job_counts_for_nothing_when_somebody_asks_what_fits(core):
    holder, held = ask(core, "holder"), ask(core, "held")
    core.request_pause(held[0])
    core.cancel(holder[0])
    assert core.check_lease({"cpu_cores": 8, "ram_gb": 1})["status"] == "granted"
    row, = [x for x in core.explain_waits([lease(core, held[1])]) if x["id"] == held[1]]
    assert row["on_hold"] is True and row["position"] == 1 and "free" not in row


def test_resume_behind_others_no_longer_says_paused(core):
    ask(core, "holder")
    ask(core, "first")
    held = ask(core, "held")
    core.request_pause(held[0])
    core.request_resume(held[0])
    assert lease(core, held[1])["reason"] == "waiting"


def test_a_restart_keeps_the_pause(core):
    holder, held = ask(core, "holder"), ask(core, "held")
    core.request_pause(held[0])
    path = core.db.one("PRAGMA database_list")["file"]
    core.db.conn.close()
    again = coordinator(path)
    again.on_startup()
    again.cancel(holder[0])
    again.schedule()
    assert lease(again, held[1])["status"] == "queued" and again.job(held[0])["state"] == "paused"
    again.request_resume(held[0])
    assert lease(again, held[1])["status"] == "granted"


def test_what_sleep_had_paused_goes_on_after_a_restart(core):
    """The coordinator that was told of the sleep has ended, and the next one hears of no wake."""
    holder, waits, held = ask(core, "holder"), ask(core, "waits"), ask(core, "held")
    core.request_pause(held[0])
    core.finish_sleep(core.on_sleep())
    assert [core.job(x[0])["reason"] for x in (holder, waits, held)] == ["sleep", "sleep", "user"]
    again = coordinator(core.db.path)
    again.on_startup()
    assert [again.job(x[0])["state"] for x in (holder, waits, held)] == ["running", "running", "paused"]
    again.cancel(holder[0])
    assert [lease(again, x[1])["status"] for x in (waits, held)] == ["granted", "queued"]


@pytest.mark.parametrize("how, state", [("cancel", "finished"), ("request_stop", "paused")])          # (of a session, which can start it again)
def test_cancel_and_stop_of_a_paused_one_give_up_its_place(core, how, state):
    ask(core, "holder")
    held = ask(core, "held")
    core.request_pause(held[0])
    getattr(core, how)(held[0])
    assert core.job(held[0])["state"] == state and lease(core, held[1])["status"] == "released"


def granted_but_not_started(core, monkeypatch):
    monkeypatch.setattr("loadcap.core.jobs.waiter_known", lambda w: (w["pid"], w["birth"]) if w else (None, None))
    return ask(core, "held", waiter=WAITER, claims=True)


def test_paused_between_the_grant_and_the_start_it_gives_its_cores_back(core, monkeypatch):
    held, behind = granted_but_not_started(core, monkeypatch), ask(core, "behind")
    assert lease(core, held[1])["status"] == "granted"
    core.request_pause(held[0])
    assert [lease(core, x[1])["status"] for x in (held, behind)] == ["queued", "granted"]


@pytest.mark.parametrize("limit", ["max_cpu_cores", "max_ram_gb"])
def test_put_back_before_claim_keeps_the_longest_wait_for_the_report(core, monkeypatch, limit):
    now = 1.9e9
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("loadcap.core.jobs.waiter_known", lambda w: (w["pid"], w["birth"]) if w else (None, None))
    owner, _ = run_asks(core, "owner", slots=["simulator"])
    run_asks(core, "build", 2, 2)
    jid, wait = run_asks(core, "test", 2, 2, slots=["simulator"], job={"waiter": WAITER, "claims": True})
    now += 18
    core.cancel(owner)
    assert lease(core, wait["lease_id"])["status"] == "granted"
    core.request_pause(jid)            # before loadcap run has heard about the grant
    now += 4
    core.update_settings({limit: 3})
    core.request_resume(jid)
    assert lease(core, wait["lease_id"])["status"] == "queued"
    now += 6
    core.update_settings({limit: 0})
    assert core.claim(jid)["claimed"]
    assert core.job(jid)["waited_for"] == "the slot simulator"
    assert not core._waits


def test_put_back_it_asks_for_its_whole_size_again(core, monkeypatch):
    """What loadcap chose was cut to the limit of that moment."""
    core.update_settings({"max_cpu_cores": 3, "max_ram_gb": 4})
    monkeypatch.setattr("loadcap.core.jobs.waiter_known", lambda w: (w["pid"], w["birth"]) if w else (None, None))
    sid = core.register_session({"name": "a"})["session_id"]
    jid = core.create_job({"session_id": sid, "label": "held", "waiter": WAITER, "claims": True})["job_id"]
    lid = core.request_lease({"session_id": sid, "job_id": jid, "cpu_cores": 6, "ram_gb": 20, "guessed": ["cpu_cores", "ram_gb"]})["lease_id"]

    def now():
        return tuple(lease(core, lid)[k] for k in ("status", "cpu_cores", "ram_gb"))
    assert now() == ("granted", 3, 4)
    core.request_pause(jid)
    assert now() == ("queued", 6, 20)
    core.update_settings({"max_cpu_cores": 0, "max_ram_gb": 0})
    core.request_resume(jid)
    assert now() == ("granted", 6, 20)


def test_stopped_between_the_grant_and_the_start_it_is_over(core, monkeypatch):
    held = granted_but_not_started(core, monkeypatch)
    core.request_stop(held[0])
    assert core.job(held[0])["state"] == "finished" and core.claim(held[0])["over"] and lease(core, held[1])["status"] == "released"


def test_a_command_that_started_all_the_same_counts_and_is_frozen_at_once(core, monkeypatch):
    held = granted_but_not_started(core, monkeypatch)
    core.request_pause(held[0])
    p = system.start([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        core.progress(held[0], {"pid": p.pid, "self_pid": True, "self_pgid": True, "step": 0})
        assert lease(core, held[1])["status"] == "granted" and held[0] in core._frozen
        core.request_resume(held[0])
        assert held[0] not in core._frozen
    finally:
        p.kill()
        p.wait()
        system.ended(p)


def test_the_public_page_says_only_that_it_is_paused(core):
    ask(core, "holder")
    held, behind = ask(core, "held"), ask(core, "behind")
    core.request_pause(held[0])
    rows = {r["job_id"]: r["reason"] for r in core.public_snapshot()["queue"]}
    assert rows[held[0]] == "paused" and "earlier request" not in rows[behind[0]]


def test_the_short_status_for_sandboxes_names_no_job_id(core):
    ask(core, "holder")
    held = ask(core, "held")
    core.request_pause(held[0])
    row = next(j for j in sandbox_status.view(core, {})["jobs"] if j["label"] == "held")
    assert (row["state"], row["position"], row["reason"]) == ("paused", 1, "paused; `loadcap resume` lets it go on")


# ------------------------------------------------------------------------------------------- `loadcap run`
def jid(world):
    return world.mine()[0]["id"]


def before_the_answer(world, name, do):
    """do(job id), once the coordinator has done the first `name` and before `loadcap run` hears of it: from create_job no answer
    arrives at all, from request_lease the grant."""
    real, seen = getattr(world.core, name), []

    def f(body):
        reply = real(body)
        if not seen:
            seen.append(body.get("job_id") or reply["job_id"])
            assert name == "create_job" or reply["status"] == "granted"
            do(seen[0])
            if name == "create_job":
                raise ConnectionResetError()
        return reply
    setattr(world.core, name, f)


def test_loadcap_run_says_how_to_go_on(world, run, monkeypatch):
    monkeypatch.setattr(run_wait, "CHANGE_S", 0.0)          # (its clock is the real one)
    world.at = [(3, lambda: world.core.request_pause(jid(world))), (6, world.free), (40, lambda: world.core.request_resume(jid(world)))]
    rc, ran, err = run()
    assert (rc, ran) == (5, 1) and world.t >= 40
    assert "number 1 in the queue (paused; `loadcap resume %s` lets it go on); needs 2 cores and 1 GB\n" % jid(world) in err


def test_a_pause_before_the_grant_is_heard_of_holds(world, run):
    world.free()
    before_the_answer(world, "request_lease", world.core.request_pause)
    world.at = [(20, lambda: world.core.request_resume(jid(world)))]
    assert run()[:2] == (5, 1) and world.t >= 20


def test_a_pause_whose_job_was_not_heard_of_makes_no_second_job(world, run):
    world.free()
    before_the_answer(world, "create_job", world.core.request_pause)
    world.at = [(20, lambda: world.core.request_resume(jid(world)))]
    assert run()[:2] == (5, 1) and world.t >= 20 and len(world.mine()) == 1


@pytest.mark.parametrize("options", [(), ("--strict",)])
def test_a_paused_job_does_not_start_when_the_coordinator_is_away_for_minutes(world, run, options):
    world.at = [(3, lambda: world.core.request_pause(jid(world))), (9, world.down), (200, world.up), (201, world.free),
                (210, lambda: world.core.request_resume(jid(world)))]
    rc, ran, err = run(*options)
    assert (rc, ran) == (5, 1) and world.t >= 210 and len(world.mine()) == 1
    assert "trying again until it does, as the job is paused" in err and "directly" not in err


def test_max_wait_counts_the_pause_and_the_same_command_comes_back_paused(world, run):
    world.at = [(3, lambda: world.core.request_pause(jid(world)))]
    rc, ran, err = run("--max-wait", "30")
    assert (rc.code, ran) == (run_max_wait.EX_GAVE_UP, 0) and "it was number 1 in the queue: paused\n" in err
    assert "paused (also when it comes back)" in run_max_wait.status_lines({"places": world.core.places_view()})[1]
    world.free()
    first = jid(world)
    mine = lambda: next(j["id"] for j in world.mine() if j["id"] != first)  # noqa: E731
    world.at = [(world.t + 40, lambda: world.core.request_resume(mine()))]
    t = world.t
    assert run()[:2] == (5, 1) and world.t >= t + 40


def test_ctrl_c_ends_a_paused_one(world, run):
    world.at = [(3, lambda: world.core.request_pause(jid(world))), (9, lambda: signal.raise_signal(signal.SIGTERM))]
    rc, ran, _ = run()
    assert (rc.code, ran) == (143, 0) and world.mine()[0]["state"] == "finished"


def test_a_real_command_leaves_no_file_before_resume(real, tmp_path):
    ran = tmp_path / "ran"
    p, job, _ = queued(real, "none", "held", "touch", str(ran))
    real.ask("POST", "/jobs/%s/pause" % job, {})
    real.ask("POST", "/jobs/%s/cancel" % real.job("holder")["id"], {})
    real.until(lambda: real.job("holder")["state"] == "finished")
    assert real.run("behind", "true", cpu="1").wait(30) == 0        # (there is room, and one that came later has used it)
    out = subprocess.run([sys.executable, "-m", "loadcap", "status", "--json"], env=real.inst.env(), stdout=subprocess.PIPE, text=True)
    st = json.loads(out.stdout)
    row, = st["jobs"]
    assert (row["state"], row["position"], st["counts"]) == ("paused", 1, {"running": 0, "queued": 0, "paused": 1})
    assert row["reason"] == "paused; `loadcap resume %s` lets it go on" % job
    text = subprocess.run([sys.executable, "-m", "loadcap", "status"], env=real.inst.env(), stdout=subprocess.PIPE, text=True).stdout
    assert "[number 1 in the queue, paused; `loadcap resume %s` lets it go on]" % job in text
    assert p.poll() is None and not ran.exists()
    real.ask("POST", "/jobs/%s/resume" % job, {})
    assert p.wait(30) == 0 and ran.exists() and real.job("held")["end_reason"] == "done"


def test_no_answer_keeps_what_was_known():
    def away(*a, **k):
        raise urllib.error.URLError("away")
    assert run_retry.still_on_hold(away, "j_1", True) and not run_retry.still_on_hold(away, "j_1", False)
    assert run_retry.last_look(lambda *a, **k: None, away, "j_1") == {} and run_cmd.ENDED


# ------------------------------------------------------------------------------------- its `loadcap run` was killed
@pytest.fixture
def killed(monkeypatch):
    """The numbers of the `loadcap run` processes that have ended."""
    gone = set()
    monkeypatch.setattr("loadcap.core.jobs.waiter_known", lambda w: (w["pid"], w["birth"]) if w else (None, None))
    monkeypatch.setattr("loadcap.core.jobs.waiter_gone", lambda pid, _birth: pid in gone)
    return gone


def three_runs(core, cores=8, **asked):
    got = [run_asks(core, "run", cores, job={"waiter": {"pid": n, "birth": 1.0}, "claims": True}, **asked) for n in (4, 5, 6)]
    return [(jid, answer["lease_id"]) for jid, answer in got]


@pytest.mark.parametrize("asked", [{}, {"cores": 1, "slots": ["db"]}], ids=["cores", "slot"])
def test_one_that_was_killed_while_it_waited_holds_up_nobody(core, killed, asked):
    first, dead, last = three_runs(core, **asked)
    assert [lease(core, x[1])["status"] for x in (first, dead, last)] == ["granted", "queued", "queued"]
    killed.add(5)
    core.report_state(first[0], {"state": "finished", "exited": True, "end_reason": "done"})
    assert [lease(core, x[1])["status"] for x in (dead, last)] == ["queued", "granted"]          # (at once)
    for _ in range(2):
        core.check_jobs()
    assert core.job(dead[0])["end_reason"] == "cancelled" and lease(core, dead[1])["status"] == "released"


def test_one_that_was_killed_and_does_not_fit_soon_keeps_no_place_in_front(core, killed):
    _, dead, _ = three_runs(core, 6)
    small = ask(core, "small", 1)
    killed.update((5, 6))
    core.check_jobs()                   # (the first of the two looks)
    core.schedule()
    assert [lease(core, x[1])["status"] for x in (dead, small)] == ["queued", "granted"]


def test_only_the_one_whose_turn_it_is_is_asked_for(core, monkeypatch):
    asked = []
    monkeypatch.setattr("loadcap.core.jobs.waiter_known", lambda w: (w["pid"], w["birth"]) if w else (None, None))
    monkeypatch.setattr("loadcap.core.jobs.waiter_gone", lambda pid, _birth: asked.append(pid))
    first = three_runs(core)[0]
    for n in range(7, 15):
        run_asks(core, "run", 8, job={"waiter": {"pid": n, "birth": 1.0}, "claims": True})
    del asked[:]
    core.schedule()
    assert asked == []
    core.report_state(first[0], {"state": "finished", "exited": True, "end_reason": "done"})
    assert asked == [5]


def test_one_that_is_started_again_needs_no_loadcap_run(core, killed):
    first, again, _ = three_runs(core)
    killed.add(5)
    core.db.update("jobs", "id", again[0], {"relaunch_wait": 1})
    core.report_state(first[0], {"state": "finished", "exited": True, "end_reason": "done"})
    assert lease(core, again[1])["status"] == "granted"


@pytest.mark.parametrize("away", [0, 3600])
def test_one_that_waited_when_everything_was_killed(core, monkeypatch, away):
    """As at a sign-out: it has hardly run, so nobody looks for its output. (Without loadcap it may have started its command directly.)"""
    a, b = (ask(core, x, waiter=WAITER)[0] for x in ("granted", "waits"))
    monkeypatch.setattr("loadcap.core.jobs.waiter_gone", lambda *_: True)
    core.db.x("UPDATE sessions SET last_heartbeat=last_heartbeat-?", (away,))
    core = coordinator(core.db.path)
    core.on_startup()
    for _ in range(2):
        core.check_jobs()
        core.reap()         # (between the two looks, as in app.py: after 2 minutes it releases the lease that waits)
    assert [(core.job(j)["end_reason"], core.job(j)["reason"]) for j in (a, b)] == [("unknown", ENDED_AWAY), ("unknown", ENDED_WAITING)]
