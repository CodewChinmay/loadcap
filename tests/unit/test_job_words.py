"""Every command says the same about a job: running, waiting, paused or stopped. (With a real core behind it.)"""
import json
import os
import time

import pytest

from loadcap import cli, core as core_pkg, job_words, limits_cmd, process_id, report, status_line, top
from loadcap.core import Core
from loadcap.db import DB


@pytest.fixture
def core(tmp_path, monkeypatch):
    c = Core(DB(str(tmp_path / "w.db")))
    c.mac = dict(c.mac, cores=8, ram_total_gb=64.0, ram_available_gb=60.0)

    def api(method, path, body=None, timeout=10):
        what = path.strip("/").split("/")
        if what == ["state"]:
            out = c.build_state()
        elif what == ["leases"]:
            out = c.explain_waits(c.db.q("SELECT * FROM leases WHERE status IN ('granted','queued')"))
        elif what[0] == "sessions":
            out = c.set_priority(what[1], body["priority"])
        elif method == "GET":
            out = c.job_view(c.job(what[1]))
        else:
            out = {"pause": c.request_pause, "resume": c.request_resume, "stop": c.request_stop, "cancel": c.cancel}[what[2]](what[1])
        return json.loads(json.dumps(out, default=str))
    monkeypatch.setattr(cli, "api", api)
    c.api = api
    return c


def job(c, label, cores=6, starts=False):
    """The job of a `loadcap run`. starts: its command runs too."""
    sid = c.register_session({"name": label})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": label, "waiter": process_id.myself()})["job_id"]
    c.request_lease({"session_id": sid, "job_id": jid, "cpu_cores": cores, "ram_gb": 1})
    if starts:
        c.db.update("jobs", "id", jid, {"pid": 99999999, "pid_started": 1.0, "reported": 1})
    return jid


def entry(c, jid, by="user"):
    """What the memory guard leaves of a job, or an older version of one that was stopped: only its entry."""
    c.db.update("jobs", "id", jid, {"state": "paused", "desired": "paused", "reason": by, "exited": 1, "paused_at": time.time() - 3600})
    c.release_job_leases(jid, "job stopped")


def say(capsys, *words):
    args = cli.build_parser().parse_args(list(words))
    assert args.fn(args) == 0
    return capsys.readouterr().out


def everywhere(c, capsys):
    """The counts, as each command shows them."""
    st = c.build_state()
    v = top.view(st, cli._active_jobs(st), top.Agents(), 0)
    status = say(capsys, "status")
    return ([l for l in status.splitlines() if l.startswith("Jobs: ")][0][6:],
            [l for l in say(capsys, "limits").splitlines() if l.startswith("Jobs: ")][0][6:].replace(" (why: loadcap status)", ""),
            v["head"][2][0][6:], status_line.words(c.line_view()), status)


def test_a_job_that_waits_is_never_called_running(core, capsys):
    job(core, "holder", starts=True)
    jid = job(core, "backup")
    out = say(capsys, "pause", jid)
    assert out.startswith("%s: paused while it waits, number 1 in the queue\n" % jid) and "`loadcap resume %s`" % jid in out
    out = say(capsys, "resume", jid)
    assert out == "%s: resumed: number 1 in the queue (waiting for CPU cores (6 of 8 asked for))\n" % jid and "running" not in out


def test_top_says_the_same(core):
    job(core, "holder", starts=True)
    jid = job(core, "backup")
    t = top.Top(core.api, cli._active_jobs, cli.connection_error_text)
    t.look()
    t.id = jid
    for key, words in (("p", "paused while it waits"), ("p", "resumed: number 1 in the queue")):
        t.key(key)
        assert words in t.message and "running" not in t.message
        t.look()


def test_a_job_that_never_started_is_never_called_exited(core, capsys):
    job(core, "holder", starts=True)
    jid = job(core, "backup")
    entry(core, jid)
    line, = [l for l in say(capsys, "status").splitlines() if "backup" in l]
    assert " stopped " in line and "never started" in line and "exited" not in line and "user" not in line
    st = core.build_state()
    row, = [r for r in top.view(st, cli._active_jobs(st), top.Agents(), 0)["running"] if r["id"] == jid]
    assert row["shown"] == "stopped" and row["notes"][0].startswith("never started")
    r = report.summary(json.loads(json.dumps(report.build(core, 7))))
    assert (r["open"], r["ended"]) == (1, {"never_started": 1})
    assert "1 stopped before the start" in "\n".join(report.lines(r))
    assert say(capsys, "cancel", jid) == "%s: cancelled before its command started\n" % jid


def test_stop_ends_a_plain_command_for_good(core, capsys):
    """It stayed in the list as "paused" until a Cancel, and Resume only said that it can't."""
    job(core, "holder", starts=True)
    waits, ran, old = job(core, "waits"), job(core, "ran", starts=True), job(core, "old")
    entry(core, old)
    assert say(capsys, "stop", waits) == "%s: stopped before its command started\n" % waits
    assert say(capsys, "stop", ran) == "%s: stopped (now finished)\n" % ran         # (its process is gone already)
    assert say(capsys, "stop", old) == "%s: stopped before its command started\n" % old
    assert say(capsys, "stop", ran) == "%s: stopped (now finished)\n" % ran         # (asked twice)
    rows = {jid: core.job(jid) for jid in (waits, ran, old)}
    assert {(j["state"], j["end_reason"], j["reason"], j["exited"]) for j in rows.values()} == {("finished", "stopped", None, 1)}
    assert rows[old]["ended_at"] == rows[old]["paused_at"] < rows[ran]["ended_at"]
    assert say(capsys, "status").count("Jobs: 1 running, 0 waiting") == 1
    r = report.summary(json.loads(json.dumps(report.build(core, 7))))
    assert (r["open"], r["ended"]) == (1, {"never_started": 2, "stopped": 1})
    with pytest.raises(Exception, match="run the command again"):
        core.request_resume(ran)


def test_what_can_be_resumed_stays_after_a_stop(core, capsys, monkeypatch):
    training, guarded, again = (job(core, x, cores=1, starts=True) for x in ("training", "guarded", "again"))
    core.db.update("jobs", "id", training, {"checkpoint_dir": "/ck"})
    core.db.update("jobs", "id", again, {"resume_cmd": "true"})
    assert "`loadcap cancel %s`" % training in say(capsys, "stop", training)
    entry(core, guarded, "guard")
    monkeypatch.setattr("loadcap.core.jobs.ALLOW_RELAUNCH", True)
    assert "`loadcap cancel %s`" % again in say(capsys, "stop", again)
    assert [core.job(j)["state"] for j in (training, guarded, again)] == ["paused"] * 3
    core.request_stop(guarded)                              # (one that the guard stopped: that stays the reason)
    assert [core.job(guarded)[k] for k in ("state", "end_reason", "reason")] == ["finished", "stopped", "guard"]


@pytest.mark.parametrize("action", ["stop", "cancel"])
def test_a_command_that_takes_a_while_to_end_is_stopping(core, capsys, monkeypatch, action):
    jid = job(core, "slow end", starts=True)
    row = lambda: [r for r in top.view(core.api("GET", "/state"), cli._active_jobs(core.api("GET", "/state")), top.Agents(), 0)["running"]][0]   # noqa: E731
    monkeypatch.setattr(core, "_authority", lambda j: ("group", None))
    monkeypatch.setattr(core, "_proc_stopped", lambda j: False)
    monkeypatch.setattr(core, "_stop_open", lambda *_a, **_k: None)     # (no process here that could get a signal)
    monkeypatch.setattr(core, "_stops_tick", lambda *_a: None)
    assert say(capsys, action, jid) == "%s: %s requested (now stopping)\n" % (jid, action)
    line, = [l for l in say(capsys, "status").splitlines() if "slow end" in l]
    assert " stopping " in line and "user" not in line
    assert row()["shown"] == "stopping" and "user" not in row()["notes"]
    assert core.job(jid)["state"] == "pausing"          # (what --json and the API say)
    core.db.update("jobs", "id", jid, {"exit_after_save": 0, "cancel_requested": 0})
    assert row()["shown"] == "pausing"


def test_every_view_counts_the_same(core, capsys):
    def same(words, line):
        a, b, c, short, status = everywhere(core, capsys)
        assert a == b == c == words and short.split(" \u00b7 ")[0] == "loadcap " + line
        return status
    holder = job(core, "holder", starts=True)
    held, _waits, gone = (job(core, x) for x in ("held", "waits", "gone"))
    same("1 running, 3 waiting", "1 running, 3 waiting")
    core.request_pause(held)
    entry(core, gone)
    same("1 running, 1 waiting, 1 paused, 1 stopped", "1 running, 1 waiting, 1 paused")
    core.db.update("jobs", "id", holder, {"state": "paused", "desired": "paused", "reason": "user"})
    same("0 running, 1 waiting, 2 paused, 1 stopped", "1 waiting, 2 paused")
    assert job_words.KEPT in say(capsys, "limits")
    assert limits_cmd._started(core.build_state(), limits_cmd._held(core.build_state())) == "Paused: 1 job"
    sid = core.register_session({"name": "an agent"})["session_id"]
    core.request_lease({"session_id": sid, "backend": "mac", "cpu_cores": 8, "ram_gb": 1})      # (without a job)
    same("0 running, 2 waiting, 2 paused, 1 stopped", "2 waiting, 2 paused")


def test_a_place_that_a_run_in_the_background_keeps_is_counted_everywhere(core, capsys):
    jid = job(core, "outer", starts=True)
    core.db.x("UPDATE leases SET nested=? WHERE job_id=?", ("[[%d, %r]]" % (os.getpid(), process_id.birth(os.getpid())), jid))
    core.db.update("jobs", "id", jid, {"state": "finished", "desired": "finished", "exited": 1})
    core.release_job_leases(jid, "it has ended")
    a, b, c, short, status = everywhere(core, capsys)
    assert a == b == c == "1 running, 0 waiting" and short.startswith("loadcap 1 running") and "Still asked for: " in status


def test_a_command_that_is_about_to_start(core, capsys):
    job(core, "build")
    out = say(capsys, "status")
    assert " starting " in out and "Jobs: 1 running, 0 waiting" in out
    assert "Last 7 days: 1 job, 1 yet to start" in out


def test_the_footer_does_not_put_a_short_command_in_the_queue(core, capsys):
    sid = core.register_session({"name": "type check"})["session_id"]
    key = "b" * 32
    core._took("command_sizes", key, "tsc", 2.5)
    answer = core.create_job({"session_id": sid, "label": "tsc", "waiter": process_id.myself(),
                              "size_name": "tsc", "size_keys": [key], "unless_short": True})
    assert answer["short"] and not core.build_state()["leases"]
    out = say(capsys, "status")
    assert " starting " in out and "Jobs: 1 running, 0 waiting" in out
    assert "Last 7 days: 1 job, 1 yet to start" in out


def test_cancelling_the_first_waiter_lets_the_next_one_start(core, capsys, monkeypatch):
    at = time.time()
    monkeypatch.setattr(core_pkg, "now", lambda: at)  # the cancelled job waited less than three seconds
    job(core, "app", starts=True)
    first = job(core, "all tests", cores=8)
    job(core, "unit tests", cores=2)
    assert "Jobs: 1 running, 2 waiting" in say(capsys, "status")
    say(capsys, "cancel", first)
    out = say(capsys, "status")
    assert " starting " in out and "Jobs: 2 running, 0 waiting" in out
    assert "1 yet to start" in out and "still waiting" not in out
    assert report.build(core, 7, short=True)["still"] == 1


def test_the_answer_needs_no_second_look():
    """An older coordinator, or one that has just gone: what is known is said."""
    def api(method, path, body=None, timeout=10):
        if method == "GET":
            raise OSError("gone")
        return {"job_id": "j_1", "state": "paused", "desired": "paused", "reason": "user"}
    assert job_words.act(api, "pause", "j_1") == "j_1: pause requested (now paused)"


def test_priority_of_one_job(core, capsys):
    job(core, "holder", starts=True)
    job(core, "first")
    jid = job(core, "urgent")
    assert say(capsys, "priority", jid, "1") == "priority 1 (first) for 'urgent'\n"
    assert core.queue()[0]["job_id"] == jid
    sid = core.job(jid)["session_id"]
    core.create_job({"session_id": sid, "backend": "mac", "label": "another"})
    assert say(capsys, "priority", jid, "3") == "priority 3 (background) for all 2 jobs of session 'urgent'\n"
    core.cancel(jid)
    args = cli.build_parser().parse_args(["priority", jid, "1"])
    assert args.fn(args) == 1 and "is over" in capsys.readouterr().err


def test_pausing_a_build_in_a_daemon_says_what_goes_on():
    def pause(label):
        res = {"job_id": "j_1", "state": "paused", "desired": "paused", "reason": "user"}
        return job_words.answer("pause", "j_1", res, dict(res, label=label, pid=5))
    assert pause("cd web && docker build .").splitlines()[1:] == [
        "  docker works in a daemon: one that ran before this job goes on. `loadcap cancel j_1` ends the job instead"]
    assert "\n" not in pause("cargo build") + pause("dotnet build")


@pytest.mark.parametrize("end", ["done", "failed", "stopped"])
def test_cancel_of_a_job_that_has_ended_does_not_say_that_it_was_cancelled(core, capsys, end):
    jid = job(core, "build", starts=True)
    core.report_state(jid, {"state": "finished", "exited": True, "end_reason": end})
    core.db.update("jobs", "id", jid, {"cancel_requested": int(end == "stopped")})      # (as `loadcap stop` leaves it)
    assert say(capsys, "cancel", jid) == "%s: had ended already, so there was nothing to cancel\n" % jid
    assert core.job(jid)["end_reason"] == end


def test_cancel_of_a_command_that_was_not_found_does_not_say_that_it_was_cancelled(core, capsys):
    jid = job(core, "no-such-program")
    core.report_state(jid, {"state": "finished", "exited": True, "end_reason": "not_started"})
    assert job_words.never_started(core.job(jid))
    assert say(capsys, "cancel", jid) == "%s: had ended already, so there was nothing to cancel\n" % jid


def test_job_id_prefix(monkeypatch, capsys):
    first, second = "j_1283f29f514f", "j_128344444444"
    jobs = [{"id": first, "state": "running"}, {"id": second, "state": "finished"}]
    calls = []

    def api(method, path, body=None, timeout=10):
        calls.append((method, path))
        if path == "/state":
            return {"jobs": jobs}
        if path == "/leases":
            return []
        if path == "/jobs/" + first:
            return dict(jobs[0], max_ram=None)
        if path == "/jobs/%s/pause" % first:
            return {"job_id": first, "state": "paused"}
        raise RuntimeError("unknown job " + path.split("/")[2])

    def run(code, *words):
        calls.clear()
        with pytest.raises(SystemExit) as exc:
            cli.main(list(words))
        assert exc.value.code == code
        out, err = capsys.readouterr()
        return out + err

    monkeypatch.setattr(cli, "api", api)
    assert first in run(0, "pause", "j_1283")
    assert ("POST", "/jobs/%s/pause" % first) in calls
    assert first in run(0, "pause", first, "--json")
    assert calls == [("POST", "/jobs/%s/pause" % first)]
    assert "unknown job j_fff" in run(1, "pause", "j_fff")

    jobs[1]["state"] = "queued"
    message = run(1, "cancel", "j_1283")
    assert first in message and second in message
    assert calls == [("GET", "/state")]
    for words in [("priority", "j_1283", "2"), ("limits", "--job", "j_1283")]:
        assert second in run(1, *words)
        assert calls == [("GET", "/state")]
    for bad in ("j_", "7641", "my build"):
        run(2, "cancel", bad)
        assert not calls
