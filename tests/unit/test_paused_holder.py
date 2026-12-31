"""A paused job keeps what it asked for: who waits for it, and that every view says so with the two commands."""
import argparse
import io
import re

import pytest

from loadcap import cli, run_wait, sandbox_status, top
from loadcap.core import paused as core_paused
from loadcap.core import waiting as core_waiting
from made_up import ask, coordinator

START = 1.9e9


class World(object):
    """18 cores, no process. now is the coordinator's clock and that of the commands."""

    def __init__(self, path, monkeypatch):
        self.now = START
        for m in (core_paused, core_waiting):
            monkeypatch.setattr(m, "now", lambda: self.now)
        monkeypatch.setattr(cli.time, "time", lambda: self.now)
        self.core = coordinator(path, 18, 60.0)

    def ask(self, label, cores, ram=1, **lease):
        """-> job id"""
        jid, _ = ask(self.core, label, cores, ram, **lease)
        self.core.db.update("leases", "job_id", jid, {"created_at": self.now})
        return jid

    def pause(self, jid, reason="user"):
        self.core.request_pause(jid, reason)
        self.core.db.update("jobs", "id", jid, {"paused_at": self.now})
        self.core.schedule()

    def after(self, seconds):
        self.now += seconds
        self.core.schedule()

    def waiting(self):
        """{label: how many wait for it}"""
        return {self.core.job(i)["label"]: p["waiting"] for i, p in self.core.paused.items()}

    def leases(self):
        self.core._leases_answer = None
        return self.core.leases_answer(lambda rows: rows)

    def lease(self, jid):
        return next(l for l in self.leases() if l["job_id"] == jid)

    def events(self):
        return [e["msg"] for e in self.core.db.q("SELECT msg FROM events ORDER BY id") if core_paused.BLOCKS in e["msg"]]

    def api(self, method, path, body=None, timeout=None):
        path = path.partition("?")[0]
        return {"/state": self.core.build_state, "/report": lambda: {"jobs": []},
                "/leases": self.leases}[path]()


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return World(str(tmp_path / "p.db"), monkeypatch)


# ------------------------------------------------------------------------------------- who waits for it
def test_every_job_behind_it_waits_for_it_until_it_goes_on(w):
    big = w.ask("big build", 16, 2)
    assert w.core.paused == {}
    w.pause(big)
    assert w.core.paused[big] == {"since": START, "by": "user", "cpu_cores": 16, "ram_gb": 2, "slots": [], "waiting": 0, "waiting_since": None}
    w.after(60)
    w.ask("small test", 4)
    behind = w.ask("one core", 1)
    assert w.waiting() == {"big build": 2} and w.core.paused[big]["waiting_since"] == START + 60
    assert [h["job_id"] for h in w.lease(behind)["held_by"]] == [big]
    w.core.request_resume(big)
    assert w.core.paused == {} and not w.lease(behind)["held_by"]


@pytest.mark.parametrize("paused, runs, asks, n", [
    (1, 14, 5, 0),          # the end of the one that runs is enough, and that comes by itself
    (4, 14, 4, 0),          # the end of either is enough
    (14, 4, 4, 0),
    (8, 8, 16, 1),          # without the paused one it never starts
    (8, 8, 1, 0)])          # it has room
def test_only_who_really_waits_for_it_is_counted(w, paused, runs, asks, n):
    jid = w.ask("paused", paused)
    w.ask("runs", runs)
    w.pause(jid)
    asks = w.ask("asks", asks)
    assert w.waiting() == {"paused": n}
    w.after(run_wait.HINT_S)                    # (what is said after ten minutes is true: nothing moves by itself)
    assert (len(w.events()), len(hint(w, asks))) == (n, n)
    assert [h["label"] for h in w.lease(asks).get("held_by") or [] if h["paused"]] == ["paused"] * n


def test_of_two_paused_ones_only_the_one_that_helps_is_named(w):
    """Letting the small one go on or ending it would start nothing: nobody waits for it."""
    small, big = w.ask("small", 1), w.ask("big", 14)
    w.pause(small)
    w.pause(big)
    waits = w.ask("waits", 6)
    assert w.waiting() == {"small": 0, "big": 1} and w.core.waits_for_paused == {w.lease(waits)["id"]: [big]}
    w.core.request_stop(waits)
    w.ask("needs both", 18)
    assert w.waiting() == {"small": 1, "big": 1}


def test_a_limit_that_is_lowered_later_counts_with_all_that_is_over_it(w):
    jid = w.ask("paused", 8)
    w.ask("runs", 9)
    w.pause(jid)
    w.ask("asks", 4)
    assert w.waiting() == {"paused": 0}
    w.core.update_settings({"max_cpu_cores": 10})       # (8 + 4: too many, also when the one that runs has ended)
    assert w.waiting() == {"paused": 1}


@pytest.mark.parametrize("holds, asks, n", [(None, 1, 0), (None, 6, 0), (20.0, 6, 1)])
def test_memory_that_other_programs_took_is_not_the_paused_ones(w, monkeypatch, holds, asks, n):
    """8 GB have to stay free, and 4 GB are: only the end of a job that holds a lot helps."""
    monkeypatch.setattr(w.core, "_lease_held_gb", lambda g, **_: holds)
    jid = w.ask("paused", 1, ram=2)
    w.pause(jid)
    w.core.mac = dict(w.core.mac, ram_available_gb=4.0)
    w.ask("asks", 1, ram=asks)
    assert w.waiting() == {"paused": n}


def test_the_paused_one_is_named_before_a_bigger_one_that_runs(w):
    w.ask("runs", 10)
    jid = w.ask("paused", 8)
    w.pause(jid)
    asks = w.ask("asks", 12)
    assert [h["label"] for h in w.lease(asks)["held_by"]] == ["paused", "runs"]


def test_a_slot_and_the_number_of_jobs_count_too(w):
    ui = w.ask("ui", 1, slots=["simulator"])
    w.pause(ui)
    login = w.ask("login", 1, slots=["simulator"])
    w.ask("docs", 1)
    assert w.waiting() == {"ui": 1} and w.core.paused[ui]["slots"] == ["simulator"]
    assert run_wait.describe(w.lease(login), w.now) == (
        "loadcap run: queued, number 1 in the queue (waiting for the slot simulator, held by 'ui' (paused)); 'ui' is paused by hand 0 s ago, "
        "keeps 1 core, 1 GB and the slot simulator; 1 job waits for it: `loadcap resume %s` or `loadcap stop %s`; %s" % (ui, ui, run_wait.ASK))
    st = w.api("GET", "/state")
    notes = next(r["notes"] for r in top.view(st, cli._active_jobs(st), top.Agents(), w.now)["running"] if r["name"] == "ui")
    assert "the slot simulator" in notes[0] and not any(n.startswith("holds") for n in notes)      # (not twice)
    w.core.update_settings({"max_mac_jobs": 2})
    w.ask("third", 1)
    assert w.waiting() == {"ui": 1}             # (it starts when "docs" ends)
    w.core.update_settings({"max_mac_jobs": 1})
    assert w.waiting() == {"ui": 2}


def test_a_slot_that_a_running_job_also_holds_gets_free_by_itself(w):
    w.core.update_settings({"slots": {"simulator": {"places": 2}}})
    ui, _other = w.ask("ui", 1, slots=["simulator"]), w.ask("other", 1, slots=["simulator"])
    w.pause(ui)
    w.ask("login", 1, slots=["simulator"])
    assert w.waiting() == {"ui": 0}


def test_a_job_that_waits_for_something_else_is_not_counted(w):
    big = w.ask("big build", 16)
    w.pause(big)
    held = w.ask("held", 4)
    assert w.waiting() == {"big build": 1}
    w.pause(held)                               # (it waits for its own Resume now)
    assert w.waiting() == {"big build": 0} and list(w.core.paused) == [big]
    w.core.request_stop(big)
    assert w.core.paused == {}                  # (stopped: it keeps nothing)


def test_a_stop_promises_a_resume_only_where_there_is_one(w, monkeypatch):
    """The commands of `loadcap run` can't be started again from the coordinator, unless the user allows that."""
    from loadcap.core import guard, jobs
    for waiter, allowed, said in ((5, False, "to repeat it, run the command again"), (5, True, "Resume relaunches it"), (None, False, "Resume relaunches it")):
        for part in (guard, jobs):
            monkeypatch.setattr(part, "ALLOW_RELAUNCH", allowed)
        jid = w.ask("build", 1)
        w.core.db.update("jobs", "id", jid, {"waiter_pid": waiter, "resume_cmd": "true"})
        w.core._land_user_stop(w.core.job(jid))
        event = w.core.db.q("SELECT msg FROM events ORDER BY id DESC LIMIT 1")[0]["msg"]
        assert event.startswith("'build' stopped (RAM freed)") and said in event and ("Resume" in event) == ("Resume" in said)


# --------------------------------------------------------------------------------------------- what is said
def seen(w, capsys):
    """What `status` and `top` print."""
    assert cli.cmd_status(argparse.Namespace(json=False)) == 0
    status = capsys.readouterr().out
    st = w.api("GET", "/state")
    v = top.view(st, cli._active_jobs(st), top.Agents(), w.now, {l["id"]: l.get("held_by") for l in w.api("GET", "/leases")})
    return status, " ".join(t.strip() for _k, t, _r in top.lines(v, 80))


def test_every_view_says_who_since_when_what_and_the_two_commands(w, monkeypatch, capsys):
    monkeypatch.setattr(cli, "api", w.api)
    big = w.ask("big build", 16, 2)
    w.pause(big)
    w.after(42 * 60)
    keeps = "paused by hand 42 min ago, keeps 16 cores and 2 GB"
    todo = "`loadcap resume %s` or `loadcap stop %s`" % (big, big)
    status, in_top = seen(w, capsys)
    assert "big build [%s]" % keeps in status and keeps in in_top
    small = w.ask("small test", 4)
    words = "%s; 1 job waits for it: %s" % (keeps, todo)
    status, in_top = seen(w, capsys)
    assert "big build [%s]" % words in status
    assert all(part in in_top for part in run_wait.paused_parts(w.core.paused[big], big, w.now)) and "held by 'big build' (paused)" in in_top
    assert run_wait.describe(w.lease(small), w.now).endswith("held by 'big build' (%s); %s" % (words, run_wait.ASK))
    w.ask("another", 4)
    assert "; 2 jobs wait for it: " in seen(w, capsys)[0]
    # for the dashboard and for scripts
    st = w.api("GET", "/state")
    p = next(j for j in st["jobs"] if j["id"] == big)["paused"]
    assert (p["since"], p["by"], p["waiting"], p["waiting_since"]) == (START, "user", 2, START + 42 * 60)
    assert [j["paused"] for j in st["jobs"] if j["id"] != big] == [None, None]
    assert cli.cmd_status(argparse.Namespace(json=True)) == 0
    jobs = {j["id"]: j for j in cli.json.loads(capsys.readouterr().out)["jobs"]}
    assert jobs[big]["paused"] == p and "paused" not in jobs[small]
    # (none of that leaves the machine)
    assert "waits for it" not in str(w.core.public_snapshot()) and "resume j_" not in str(sandbox_status.view(w.core, {}))


def test_one_that_goes_on_by_itself_asks_for_nothing(w):
    hot = w.ask("hot", 16)
    w.pause(hot, "heat")
    asks = w.ask("asks", 4)
    w.after(3600)
    p = w.core.paused[hot]
    assert run_wait.paused(p, hot, w.now) == "paused by the fan limit 1 h 0 min ago, keeps 16 cores and 1 GB, goes on by itself; 1 job waits for it"
    assert w.events() == [] and hint(w, asks) == []


def hint(w, jid, times=1):
    """The lines of the waiting command that say that nothing moves."""
    out = io.StringIO()
    line = run_wait.Waiting(out=out, clock=lambda: w.now)
    for _ in range(times):
        line.update(w.lease(jid))
        w.after(60)
    return [l for l in out.getvalue().splitlines() if "won't move by itself" in l]


def test_after_ten_minutes_with_somebody_waiting_it_is_said_once(w):
    big = w.ask("big build", 16, 2)
    w.pause(big)
    w.after(3600)                               # (nobody waits: a pause may last)
    small = w.ask("small test", 4)
    w.after(run_wait.HINT_S - 1)
    assert w.events() == [] and hint(w, small) == []
    w.now -= 60
    w.after(1)
    said = "'big build' holds up the queue: paused by hand 1 h 10 min ago, keeps 16 cores and 2 GB; 1 job waits for it: " \
           "`loadcap resume %s` or `loadcap stop %s`" % (big, big)
    assert w.events() == [said]
    line, = hint(w, small, times=5)
    assert re.search(r"'big build' was paused 1 h 10 min ago.*`loadcap resume %s`.*`loadcap stop %s`" % (big, big), line)
    w.after(3600)
    assert w.events() == [said]
    again = coordinator(w.core.db.path, 18, 60.0)            # (nor after a restart)
    again.schedule()
    assert w.events() == [said] and again.paused[big]["waiting"] == 1
    w.core.request_resume(big)                  # (another pause is another story)
    w.pause(big)
    w.ask("late", 4)
    w.after(run_wait.HINT_S)
    assert len(w.events()) == 2


# ------------------------------------------------------------------------------------------- for `loadcap report`
@pytest.mark.parametrize("release, look, cancel, expected", [(3.5, 4.2, True, "the slot device"), (2.2, 3.9, False, "CPU cores")])
def test_a_wait_counts_the_time_up_to_each_change_and_its_end(w, release, look, cancel, expected):
    slot = w.ask("device holder", 1, slots=["device"])
    build = w.ask("build", 17)
    test = w.ask("test", 2, slots=["device"])
    w.after(2)
    w.now = START + release
    w.core.cancel(slot)             # the slot is free, but there is only one core
    w.after(look - release)
    w.now = START + 5.5
    w.core.cancel(test if cancel else build)
    assert w.core.job(test)["waited_for"] == expected and not w.core._waits


@pytest.mark.parametrize("paused_first, expected", [(True, "'build', which was paused"), (False, "CPU cores")])
def test_interrupted_wait_counts_time_before_the_holder_pauses_or_resumes(w, paused_first, expected):
    build = w.ask("build", 17)
    if paused_first:
        w.pause(build)
    test = w.ask("test", 2)
    w.after(2)
    w.now = START + 3.5
    if paused_first:
        w.core.request_resume(build)
    else:
        w.pause(build)
    w.now = START + 5.5
    w.core.cancel(test)
    assert w.core.job(test)["waited_for"] == expected


def test_what_a_job_waited_for_most_of_the_time_is_kept(w):
    big = w.ask("big build", 16)
    small, other = w.ask("small test", 4), w.ask("other", 4)
    w.after(100)
    w.pause(big)
    w.after(1)
    w.after(300)
    assert w.core.job(small)["waited_for"] is None                      # (it waits still)
    w.core.cancel(big)
    assert [w.core.job(j)["waited_for"] for j in (big, small, other)] == [None, "'big build', which was paused", "'big build', which was paused"]
    w.ask("fills", 9)
    gone, late = w.ask("gone", 4), w.ask("late", 1)
    w.after(50)
    w.core.cancel(gone)
    assert [w.core.job(j)["waited_for"] for j in (gone, late)] == ["CPU cores", "the jobs ahead of it"] and w.core._waits == {}
