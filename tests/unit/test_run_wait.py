"""The line `loadcap run` prints while its lease is queued, and the fields GET /leases has for it."""
import io

import pytest

from loadcap import cli, process_id, run_wait, top
from made_up import ask, coordinator

LEASE = {"id": "l", "status": "queued", "reason": "would leave 2.9 GB free, under the 8 GB headroom", "position": 2,
         "waiting_since": 1000.0, "cpu_cores": 2.0, "ram_gb": 9.0, "free": {"cpu_cores": 3, "ram_gb": 4.2},
         "held_by": [{"job_id": "j", "label": "cargo\nbuild\x1b[31m", "since": 400.0}, {"job_id": "k", "label": "b", "since": 1.0}]}


def test_the_line_says_where_what_and_who_in_one_line():
    assert run_wait.describe(LEASE, 1065.0) == (
        "loadcap run: queued for 1 min, number 2 in the queue (would leave 2.9 GB free, under the 8 GB headroom); "
        "needs 2 cores and 9 GB, free for jobs: 3 cores and 4.2 GB; held by 'cargo build [31m' (running 11 min) and 1 more")
    assert run_wait.describe(dict(LEASE, held_by=[]), 1000.0).endswith("; no loadcap job is running")
    paused = dict(LEASE, held_by=[dict(LEASE["held_by"][0], state="paused")])       # ("running 11 min" hid what to do about it)
    assert run_wait.describe(paused, 1065.0).endswith("(paused: it keeps them until it is resumed or stopped)")
    old = {"reason": "waiting for CPU cores (18 of 18 in use)", "cpu_cores": 2.0, "ram_gb": 2.0}       # an older coordinator
    assert run_wait.describe(old, 5.0) == "loadcap run: queued (waiting for CPU cores (18 of 18 in use)); needs 2 cores and 2 GB"


def test_the_same_build_in_another_worktree_is_named_with_its_folder(tmp_path):
    """ "held by 'npm run build'", said to an `npm run build`, sounded as if it waited for itself."""
    core = coordinator(tmp_path / "s.db", 8, 60.0)

    def held_by(label, cwd, cores=8, **lease):
        jid, _ = ask(core, label, cores, 1, **lease)
        core.db.update("jobs", "id", jid, {"cwd": cwd})
        row = next(l for l in core.leases_answer(lambda rows: rows) if l["job_id"] == jid)
        line = run_wait.describe(row, row["created_at"] + 1) if row["status"] == "queued" else ""
        in_top = top.view(core.build_state(), cli._active_jobs(core.build_state()), top.Agents(), row["created_at"], {row["id"]: row.get("held_by")})
        assert not line or line.partition("; held by ")[2].partition(" (")[0] in str(in_top["waiting"])
        return line.partition("; held by ")[2].partition(" (")[0]
    assert held_by("npm run build", "/src/app/fix-login") == ""
    assert held_by("npm run build", "/src/app/main") == "'npm run build' in fix-login"
    assert held_by("npm run build", "/src/app/fix-login") == "'npm run build'"      # (the same folder: it says nothing new)
    assert held_by("npm test", "/src/app/main") == "'npm run build'"


@pytest.mark.parametrize("most, words", [(1, "1 job"), (2, "2 jobs")])
def test_a_wait_for_the_number_of_jobs_names_that_limit_and_no_sizes(tmp_path, most, words):
    """ "one Mac job at a time (your setting)); needs 4 cores and 4 GB, free for jobs: 14 cores" gave the wrong thing to look for."""
    core = coordinator(tmp_path / "s.db", 18, 60.0)
    core.update_settings({"max_mac_jobs": most})
    for n in range(most):
        ask(core, "build %d" % n, 4, 4)
    jid, _ = ask(core, "last", 4, 4)
    row = next(l for l in core.leases_answer(lambda rows: rows) if l["job_id"] == jid)
    assert run_wait.describe(row, row["created_at"]).startswith(
        "loadcap run: queued, number 1 in the queue (waiting for a running job to end: your limit is %s at once); held by 'build 0'" % words)
    by_the_clock = dict(row, reason="at most %d job at a time from 22:00 to 07:00 (your rule)" % most)
    assert "(at most %d job at a time from 22:00 to 07:00 (your rule)); held by 'build 0'" % most in run_wait.describe(by_the_clock, row["created_at"])
    assert run_wait.what_for(row["reason"]) == "a running job to end, at your limit of jobs at once"


@pytest.mark.parametrize("before, since, says", [
    (None, 400.0, "(running 10 min)"), (0, 400.0, "(running 10 min)"),
    (1500.0, 400.0, "(running 10 min; before, it took up to 25 min)"),
    (601.0, 400.0, "(running 10 min; before, it took up to 11 min)"),       # (not "10 min": that would be over now)
    (42.3, 990.0, "(running 10 s; before, it took up to 43 s)"),
    (4000.0, 990.0, "(running 10 s; before, it took up to 1 h 7 min)"),
    (599.0, 400.0, "(running 10 min, longer than before)")])
def test_the_line_says_how_long_the_holder_took_before(before, since, says):
    held = dict(LEASE["held_by"][0], label="next build", since=since, took_s=before)
    assert run_wait.describe(dict(LEASE, held_by=[held]), 1000.0).endswith("; held by 'next build' " + says)
    slot = dict(LEASE, reason="waiting for the slot db, held by 'next build'", held_by=[held])
    assert run_wait.describe(slot, 1000.0).endswith("; 'next build' has held it for " + says[len("(running "):-1])


def test_a_line_at_once_every_30_s_and_when_the_reason_changes():
    t, out = [0.0], io.StringIO()
    w = run_wait.Waiting(out=out, clock=lambda: t[0])
    lines = lambda: len(out.getvalue().splitlines())  # noqa: E731
    w.update(LEASE)
    assert lines() == 1
    for t[0] in range(2, 30, 2):        # only a number moves
        w.update(dict(LEASE, reason="would leave 3.%d GB free, under the 8 GB headroom" % (t[0] % 10)))
    assert lines() == 1
    t[0] = 30.0
    w.update(LEASE)
    assert lines() == 2
    t[0] = 33.0
    w.update(dict(LEASE, position=1))   # changed, but too soon after the last line
    assert lines() == 2
    t[0] = 36.0
    w.update(dict(LEASE, position=1))
    assert lines() == 3
    quiet = run_wait.Waiting(quiet=True, out=out, clock=lambda: t[0])
    quiet.update(LEASE)
    assert lines() == 3


def test_far_back_in_a_long_queue_a_line_every_30_s_is_enough():
    t, out = [0.0], io.StringIO()
    w = run_wait.Waiting(out=out, clock=lambda: t[0])
    lines = lambda: len(out.getvalue().splitlines())  # noqa: E731
    words = ("waiting", "waiting for the jobs ahead of it; agents take turns")      # (which of them changes with the jobs ahead too)
    behind = lambda place, holder: dict(LEASE, reason=words[place % 2], position=place, held_by=[{"job_id": holder, "label": holder, "since": 1.0}])  # noqa: E731
    for i in range(29):                 # each second a job ahead of it ends and the next one starts
        t[0] = float(i)
        w.update(behind(40 - i, "j%d" % i))
    assert lines() == 1
    t[0] = 30.0
    w.update(behind(10, "j30"))
    assert lines() == 2 and "number 10 in the queue" in out.getvalue()
    t[0] = 36.0
    w.update(behind(1, "j36"))          # the next one to start: said soon
    assert lines() == 3
    t[0] = 42.0
    w.update(behind(1, "j42"))          # and what it waits for then
    assert lines() == 4


def test_start_line_counts_from_the_first_update():
    t, out = [0.0], io.StringIO()
    waiting = run_wait.Waiting(out=out, clock=lambda: t[0])
    waiting.update(LEASE)
    t[0] = 30.0
    waiting.update(LEASE)
    t[0] = 34.0
    waiting.over()
    assert out.getvalue().splitlines()[2:] == ["loadcap run: starting now, after 34 s in the queue"]


def test_no_start_line_without_a_wait_or_when_quiet():
    out = io.StringIO()
    run_wait.Waiting(out=out).over()
    quiet = run_wait.Waiting(quiet=True, out=out)
    quiet.update(LEASE)
    quiet.over()
    assert out.getvalue() == ""


def test_when_other_programs_hold_the_memory_the_line_says_what_ends_the_wait():
    reason = ("needs 2.0 GB, and other programs leave 0.1 GB for a job: waiting is unlikely to help. Close some of them (an agent asks its user first), or ask for less RAM if the command needs less")
    lease = {"reason": reason, "waiting_since": 1000.0, "position": 1, "cpu_cores": 2, "ram_gb": 2.0, "held_by": [],
             "free": {"cpu_cores": 6, "ram_gb": 0.0}}
    assert run_wait.describe(lease, 1045.0) == "loadcap run: queued for 45 s, number 1 in the queue (" + reason + "); " \
        "it starts by itself once about 1.9 GB more is free. Ctrl-C ends the wait"
    # (rounded in the reason, the two can be equal)
    assert "about 0.1 GB more" in run_wait.describe(dict(lease, reason=reason.replace("0.1 GB", "2.0 GB")), 1045.0)


def test_behind_a_job_that_waits_too_the_line_says_what_for():
    """The second of two terminals on a computer without free memory: nothing runs, and "the jobs ahead of it" explains nothing."""
    first = {"id": "a", "status": "queued", "backend": "mac", "position": 1, "reason": "swap/RAM guard is active: only 0.4 GB free, under the 1.5 GB headroom"}
    second = {"id": "b", "status": "queued", "backend": "mac", "position": 2, "reason": "waiting", "cpu_cores": 2, "ram_gb": 2.0, "held_by": [],
              "free": {"cpu_cores": 2, "ram_gb": 0.0}}
    out = io.StringIO()
    run_wait.Waiting(out=out).update(second, [first, second])
    assert out.getvalue().rstrip().endswith("; no loadcap job is running; the first in the queue waits too (the memory guard is active: only 0.4 GB free, "
                                            "under the 1.5 GB headroom); this one starts by itself when it is its turn")
    assert run_wait.first_waits(first, [first, second]) == run_wait.first_waits(second, [second]) == ""
    # (a job runs: the line names that one, or says that its end changes nothing)
    assert run_wait.first_waits(dict(second, held_by=LEASE["held_by"]), [first, second]) == run_wait.first_waits(dict(second, held_by=None), [first]) == ""


def test_the_line_names_the_job_that_holds_it_up_not_one_that_lets_others_pass():
    first = {"id": "a", "status": "queued", "backend": "mac", "position": 1, "held_back": True, "reason": "paused; `loadcap resume a` lets it go on"}
    second = {"id": "b", "status": "queued", "backend": "mac", "position": 2, "held_back": False, "held_by": [],
              "reason": "would leave 1.0 GB free, under the 2.4 GB headroom; it starts alone if that stays so for 30 s"}
    third = {"id": "c", "status": "queued", "backend": "mac", "position": 3, "held_back": False, "held_by": [], "reason": "waiting"}
    rows = [first, second, third]
    assert run_wait.first_waits(third, rows).startswith("; number 2 in the queue waits too (would leave 1.0 GB free, ")
    # (this one has said what it waits for itself: it isn't behind the first, and a rule by the clock isn't "its turn")
    rule = dict(third, held_back=True, reason="asks for 4 CPU cores, and your limit is 2 from 09:00 to 18:00: it waits until that is over")
    assert run_wait.first_waits(second, rows) == run_wait.first_waits(rule, [first, second, rule]) == ""


def test_the_line_for_a_job_that_starts_below_the_headroom():
    assert run_wait.alone({"alone": None}) is run_wait.alone({}) is run_wait.alone(None) is None
    assert run_wait.alone({"alone": 0.42}).startswith("loadcap run: runs below the RAM headroom") and "as little as 0.4 GB" in run_wait.alone({"alone": 0.42})


def test_get_leases_names_the_place_the_free_room_and_the_holder(tmp_path):
    c = coordinator(tmp_path / "w.db")
    sid = c.register_session({"name": "a"})["session_id"]
    jid = c.create_job({"session_id": sid, "label": "big build"})["job_id"]
    size = {"session_id": sid, "backend": "mac", "cpu_cores": 7, "ram_gb": 20}
    c.request_lease(dict(size, job_id=jid))
    waiting = [c.request_lease(size)["lease_id"] for _ in range(2)]
    rows = {l["id"]: l for l in c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at"))}
    assert [rows[i]["position"] for i in waiting] == [1, 2]
    assert rows[waiting[0]]["free"] == {"ram_gb": 12.0, "cpu_cores": 1}
    held = rows[waiting[0]]["held_by"]
    assert len(held) == 1 and held[0]["label"] == "big build" and held[0]["since"] and held[0]["ram_gb"] == 20
    assert held[0]["state"] == c.job(jid)["state"]
    assert all("free" not in l for l in rows.values() if l["status"] == "granted")


@pytest.mark.parametrize("ram, asks, free, reason", [
    (10.04, 1.1, 1.0, "would leave 7.9 GB free, under the 8 GB headroom"),          # 1.07 GB are free
    (9.05, 0.1, 0.0, "would leave 7.9 GB free, under the 8 GB headroom")])
def test_what_is_nearly_enough_never_reads_as_enough(tmp_path, ram, asks, free, reason):
    """It lacks a few MB, and only the job that runs can give them back: that one is named."""
    c = coordinator(tmp_path / "w.db", free=ram)
    c.update_settings({"ram_headroom_gb": 8})
    size = {"session_id": c.register_session({"name": "a"})["session_id"], "cpu_cores": 1}
    runs = c.request_lease(dict(size, ram_gb=0.97, job_id=c.create_job({"session_id": size["session_id"], "label": "build"})["job_id"]))
    assert runs["status"] == "granted" and c.request_lease(dict(size, ram_gb=asks))["reason"] == reason
    row = c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at"))[1]
    assert row["free"]["ram_gb"] == c.free_view()["ram_gb"] == free
    assert [h["label"] for h in row["held_by"]] == ["build"]


@pytest.mark.parametrize("resource, amount, needs", [
    ("cpu", 0.1 + 0.2, "more than 0.3 cores"), ("ram", 0.1 + 0.2, "more than 0.3 GB"), ("ram", 308 / 1024, "308 MB")])
def test_a_fraction_over_a_limit_names_the_holder_and_shows_the_shortage(tmp_path, resource, amount, needs):
    c = coordinator(tmp_path / "w.db")
    c.update_settings({"max_cpu_cores" if resource == "cpu" else "max_ram_gb": 1})
    ask(c, "build", **{resource: 0.7})
    _, wait = ask(c, "test", **{resource: amount})
    assert wait["status"] == "queued"
    row = c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at"))[1]
    words = run_wait.describe(row, row["created_at"])
    assert needs in words and "held by 'build'" in words


@pytest.mark.parametrize("resource, held, amount, shown", [
    ("cpu", 0.1 + 0.2, 1.7, "less than 1.7 cores"), ("ram", 0.1 + 0.2, 1.7, "and 1.6 GB"),
    ("cpu", 1.0000001, 1, "less than 1 core"), ("cpu", 1, 1.000001, "more than 1 core"),
    ("ram", 1.00000001, 1, "and 0.9 GB")])
def test_the_free_balance_never_rounds_up_to_the_request(tmp_path, resource, held, amount, shown):
    c = coordinator(tmp_path / "w.db")
    c.update_settings({"max_cpu_cores" if resource == "cpu" else "max_ram_gb": 2})
    ask(c, "build", **{resource: held})
    assert ask(c, "test", **{resource: amount})[1]["status"] == "queued"
    row = c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at"))[1]
    words = run_wait.describe(row, row["created_at"])
    assert shown in words and "held by 'build'" in words and " 1 cores" not in words


@pytest.mark.parametrize("available, held, free", [(10.2, 1, 1.2), (10.1, 0.9, 1.2), (10.2, 2, 0.2)])
def test_a_job_that_asks_for_just_what_is_free_starts(tmp_path, available, held, free):
    """As floats, 10.2 - 1 - 1.2 is less than 8."""
    c = coordinator(tmp_path / "w.db", free=available)
    c.update_settings({"ram_headroom_gb": 8})
    assert ask(c, ram=held)[1]["status"] == "granted" and c.free_view()["ram_gb"] == free
    assert c.check_lease({"cpu_cores": 1, "ram_gb": free})["status"] == ask(c, ram=free)[1]["status"] == "granted"


@pytest.mark.parametrize("asks, settings, by", [
    ({"cpu_cores": 9}, {}, ["five cores", "big memory"]),
    ({"cpu_cores": 4}, {"max_cpu_cores": 6}, ["five cores", "big memory"]),
    ({"cpu_cores": 4}, {"rule": {"max_cpu_cores": 2}}, None),               # its end cannot help: too big for the limit now
    ({"cpu_cores": 4, "guessed": ["cpu_cores"]}, {"rule": {"max_cpu_cores": 2}}, ["five cores", "big memory"]),    # (it is cut)
    ({"ram_gb": 30}, {}, ["big memory", "five cores"]),                     # who holds most of what it lacks
    ({"cpu_cores": 1, "gpu": True}, {}, ["big memory"]),
    ({"cpu_cores": 1}, {"max_mac_jobs": 2}, ["five cores", "big memory"]),
    ({"cpu_cores": 1, "slots": ["sim"]}, {}, ["big memory"])])
def test_only_who_can_help_is_named_as_the_holder(tmp_path, monkeypatch, asks, settings, by):
    c = coordinator(tmp_path / "w.db", cores=14, free=50.0)
    monkeypatch.setattr(c.situation, "state", lambda name: (True, ""))
    sid = c.register_session({"name": "a"})["session_id"]

    def ask(label, **size):
        jid = c.create_job({"session_id": sid, "label": label})["job_id"]
        return c.request_lease(dict({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1}, **size))["lease_id"]
    ask("five cores", cpu_cores=5, ram_gb=2)
    ask("big memory", ram_gb=20, gpu=True, slots=["sim"])
    rule = settings.pop("rule", None)
    c.update_settings(dict(settings, limit_rules={"active": rule}))
    lid = ask("waits", **asks)

    def held():
        return next(l for l in c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at")) if l["id"] == lid)["held_by"]
    assert held() is None if by is None else [h["label"] for h in held()] == by
    c.guard["status"] = "tripped"           # (while the guard is active, nobody's end lets it start)
    assert held() is None


@pytest.mark.parametrize("asks, by", [(6, ["build"]), (30, None)])
def test_a_job_is_not_the_holder_of_what_other_programs_have(tmp_path, monkeypatch, asks, by):
    c = coordinator(tmp_path / "w.db", free=20.0)
    sid = c.register_session({"name": "a"})["session_id"]
    c.request_lease({"session_id": sid, "cpu_cores": 1, "ram_gb": 3, "job_id": c.create_job({"session_id": sid, "label": "build"})["job_id"]})
    monkeypatch.setattr(c, "_lease_held_gb", lambda g, **_: 3.0)
    monkeypatch.setattr(c, "_held_gb", lambda mine: 3.0 if mine else 0)
    c.mac = dict(c.mac, ram_available_gb=11.0)          # (8 are kept free, the build has 3 and other programs 50)
    c.request_lease({"session_id": sid, "cpu_cores": 1, "ram_gb": asks})
    row = c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at"))[1]
    assert "GB free, under the" in row["reason"]
    assert row["held_by"] is None if by is None else [h["label"] for h in row["held_by"]] == by
    line = run_wait.describe(row, row["created_at"])
    assert ("other programs hold the memory. Close some of them" in line) == (by is None)


def test_a_guess_that_will_be_cut_when_the_running_job_ends_is_not_told_to_close_programs(tmp_path, monkeypatch):
    """Two unknown commands with 2 of 8 GB free: the second asks for 2 GB next to the first, and for 1 GB once that has ended."""
    c = coordinator(tmp_path / "w.db", cores=8, free=2.2)
    c.mac = dict(c.mac, ram_total_gb=8.0)
    c.update_settings({"ram_headroom_gb": 1.5})
    monkeypatch.setattr("loadcap.core.alone.ALONE_AFTER_S", 0)
    monkeypatch.setattr(c, "_lease_held_gb", lambda g, **_: 0.4)
    monkeypatch.setattr(c, "_held_gb", lambda mine: 0.4 if mine else 0)
    sid = c.register_session({"name": "a"})["session_id"]
    guess = {"session_id": sid, "cpu_cores": 2, "ram_gb": 2, "guessed": ["cpu_cores", "ram_gb"]}
    for label in ("first", "second"):
        c.request_lease(dict(guess, job_id=c.create_job({"session_id": sid, "label": label})["job_id"]))
        c.mac["ram_available_gb"] = 1.8
    first, second = c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at"))
    assert first["status"] == "granted" and [h["label"] for h in second["held_by"]] == ["first"]
    monkeypatch.setattr(c, "used_before", lambda jid: (3.0, False))        # (known to need more than there will be: not cut so far)
    assert c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at"))[1]["held_by"] is None


def test_a_command_that_is_about_to_start_holds_no_memory_that_its_end_could_give(tmp_path):
    """For the 2 s until a small job had its process, the big one was "held by" it, and then "the end of the running jobs won't be enough"."""
    c = coordinator(tmp_path / "w.db", free=20.0)
    sid = c.register_session({"name": "a"})["session_id"]
    jid = c.create_job({"session_id": sid, "label": "small", "waiter": process_id.myself(), "claims": True})["job_id"]
    c.request_lease({"session_id": sid, "cpu_cores": 1, "ram_gb": 3, "job_id": jid})
    c.mac = dict(c.mac, ram_available_gb=11.5)
    c.request_lease({"session_id": sid, "cpu_cores": 1, "ram_gb": 11})
    assert c.explain_waits(c.db.q("SELECT * FROM leases ORDER BY created_at"))[1]["held_by"] is None


def test_one_that_small_jobs_pass_does_not_say_the_same_after_each_of_them():
    t, out = [0.0], io.StringIO()
    w = run_wait.Waiting(out=out, clock=lambda: t[0])
    idle = dict(LEASE, position=1, held_by=[], reason="needs 8.0 GB, and other programs leave 6.0 GB for a job: waiting is unlikely to help. Close some of them")
    beside = dict(LEASE, position=1, held_by=None, reason="would leave -5.0 GB free, under the 2.4 GB headroom")
    for n in range(20):
        t[0] = 6.0 * n
        w.update(beside if n % 2 else idle)
    assert out.getvalue().count("\n") == 4              # (120 s: one each 30 s, not one for each job)


def test_ago_switches_to_days_at_24_hours():
    assert run_wait.ago(59) == "59 s"
    assert run_wait.ago(3600) == "1 h 0 min"
    assert run_wait.ago(86400 - 1) == "23 h 59 min"
    assert run_wait.ago(86400) == "1 d 0 h"
    assert run_wait.ago(21 * 86400 + 600) == "21 d 0 h"
    assert run_wait.ago(21 * 86400 + 7200) == "21 d 2 h"


@pytest.mark.parametrize("reason, words", [
    ("waiting", "the jobs ahead of it"), ("waiting for CPU cores (16 of 18 asked for)", "CPU cores"),
    ("waiting for CPU cores (4 of your cap of 6 asked for)", "CPU cores"), ("waiting for RAM (3.0 of your cap of 8 GB asked for)", "memory"),
    ("would leave 2.9 GB free, under the 8 GB headroom; it starts alone if that stays so for 30 s", "memory"),
    ("needs 6.0 GB, and other programs leave 4.1 GB for a job: waiting is unlikely to help. Close some of them (an agent asks its user first), or ask for less RAM if the command needs less", "memory"),
    ("waiting for the slot db-2, held by 'ui' (paused)", "the slot db-2"), (run_wait.DISK + ": 3 GB free on /, 10 GB kept free", "disk space"),
    ("looking how much disk space is free", "disk space"),
    ("waiting for CPU cores (2 of 4 asked for, your limit from 08:00 to 23:59)", "your limit from 08:00 to 23:59"),
    ("asks for 6 CPU cores, and your limit is 4 while you are at the computer: it waits until that is over", "your limit while you are at the computer"),
    ("at most 1 job at a time on battery (your rule)", "at most 1 job at a time on battery (your rule)"), ("", ""), (None, "")])
def test_what_a_wait_was_for_has_no_numbers_that_move(reason, words):
    assert run_wait.what_for(reason) == words


def test_the_guard_has_one_name(tmp_path):
    """`loadcap limits` and the docs call it the memory guard. The scheduler's own words stay: older dashboards and relays look for them."""
    c = coordinator(tmp_path / "w.db")
    c.guard.update(status="tripped", reason="only 3.0 GB free, under the 8 GB headroom")
    sid = c.register_session({"name": "a"})["session_id"]
    lease = c.request_lease({"session_id": sid, "cpu_cores": 1, "ram_gb": 1})
    assert lease["reason"].startswith("swap/RAM guard is active: ")
    assert run_wait.why(lease) == "the memory guard is active: only 3.0 GB free, under the 8 GB headroom"
    assert run_wait.what_for(lease["reason"]) == "the memory guard, which was active"
    waiting = {"jobs": [{"id": "j_1", "state": "running"}], "leases": [{"job_id": "j_1", "status": "queued"}],
               "queue": [{"job_id": "j_1", "position": 1, "reason": lease["reason"]}]}
    assert cli._active_jobs(waiting)[0][3] == run_wait.why(lease)       # (`loadcap status` and `loadcap top`)


def test_no_negative_amount_of_free_memory():
    lease = dict(LEASE, reason="would leave -5.5 GB free, under the 1.5 GB headroom")
    assert run_wait.why(lease) == "waiting for 7.0 GB more free memory, next to the 1.5 GB headroom"
    assert run_wait.needs(dict(lease, reason=run_wait.why(lease))) == run_wait.needs(lease) == "needs 2 cores and 9 GB"
    assert run_wait.what_for(lease["reason"]) == "memory"
    assert run_wait.why(LEASE) == LEASE["reason"]


def test_a_long_reason_keeps_its_end():
    reason = "needs 14.0 GB, and other programs leave 12.2 GB for a job: waiting is unlikely to help. Close some of them or lower the " \
             "headroom (an agent asks its user first), or ask for less RAM if the command needs less"
    assert len(reason) > 200 and run_wait.said(reason) == reason


@pytest.mark.parametrize("reason,ends", [
    ("swap/RAM guard is active: only 0.4 GB free, under the 1.5 GB headroom", "it starts by itself once enough memory is free"),
    ("needs 4.0 GB, and other programs leave 2.2 GB for a job: waiting is unlikely to help", "it starts by itself once about 1.8 GB more is free"),
    ("swap/RAM guard is active: swap in use (300 MB)", None), ("would leave 2.9 GB free, under the 8 GB headroom", None), (None, None)])
def test_what_ends_a_wait_for_memory(reason, ends):
    assert run_wait.ends(reason) == ends
    assert (ends or "by itself") in run_wait.describe(dict(LEASE, reason=reason, held_by=[]), 1065.0) or not ends


def test_status_and_top_say_it_too():
    from loadcap import top
    reason = "swap/RAM guard is active: only 0.4 GB free, under the 1.5 GB headroom"
    st = {"jobs": [{"id": "j_1", "state": "queued", "label": "npm test", "pid": None}], "leases": [dict(LEASE, id="l", job_id="j_1", reason=reason)],
          "queue": [{"id": "l", "job_id": "j_1", "position": 1, "reason": reason}], "mac": {"cores": 8}, "settings": {}}
    (job, state, position, words), = cli._active_jobs(st)
    assert "it starts by itself once enough memory is free" in cli._about(job, state, position, words, st)
    assert "it starts by itself once enough memory is free" in top._why_there(job, True, state, position, words, None, 2000.0)
