"""The line `loadcap run` prints while its lease is queued, and the fields GET /leases has for it."""
import io

import pytest

from loadcap import run_wait
from loadcap.core import Core
from loadcap.db import DB

LEASE = {"id": "l", "status": "queued", "reason": "would leave 2.9 GB free, under the 8 GB headroom", "position": 2,
         "waiting_since": 1000.0, "cpu_cores": 2.0, "ram_gb": 9.0, "free": {"cpu_cores": 3, "ram_gb": 4.2},
         "held_by": [{"job_id": "j", "label": "cargo\nbuild\x1b[31m", "since": 400.0}, {"job_id": "k", "label": "b", "since": 1.0}]}


def test_the_line_says_where_what_and_who_in_one_line():
    assert run_wait.describe(LEASE, 1065.0) == (
        "loadcap run: queued for 1 min, number 2 in the queue (would leave 2.9 GB free, under the 8 GB headroom); "
        "needs 2 cores and 9 GB, free for jobs: 3 cores and 4.2 GB; held by 'cargo build [31m' (running 11 min) and 1 more")
    assert run_wait.describe(dict(LEASE, held_by=[]), 1000.0).endswith("; no loadcap job is running")
    old = {"reason": "waiting for CPU cores (18 of 18 in use)", "cpu_cores": 2.0, "ram_gb": 2.0}       # an older coordinator
    assert run_wait.describe(old, 5.0) == "loadcap run: queued (waiting for CPU cores (18 of 18 in use)); needs 2 cores and 2 GB"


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
    reason = ("needs 2.0 GB, and other programs leave 0.1 GB for a job: waiting is unlikely to help, close some of them, ask for less RAM")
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
    assert out.getvalue().rstrip().endswith("; no loadcap job is running; the first in the queue waits too (swap/RAM guard is active: only 0.4 GB free, "
                                            "under the 1.5 GB headroom); this one starts by itself when it is its turn")
    assert run_wait.first_waits(first, [first, second]) == run_wait.first_waits(second, [second]) == ""
    # (a job runs: the line names that one, or says that its end changes nothing)
    assert run_wait.first_waits(dict(second, held_by=LEASE["held_by"]), [first, second]) == run_wait.first_waits(dict(second, held_by=None), [first]) == ""


def test_the_line_for_a_job_that_starts_below_the_headroom():
    assert run_wait.alone({"alone": None}) is run_wait.alone({}) is run_wait.alone(None) is None
    assert run_wait.alone({"alone": 0.42}).startswith("loadcap run: runs below the RAM headroom") and "as little as 0.4 GB" in run_wait.alone({"alone": 0.42})


def test_get_leases_names_the_place_the_free_room_and_the_holder(tmp_path):
    c = Core(DB(str(tmp_path / "w.db")))
    c.mac = dict(c.mac, cores=8, ram_total_gb=64.0, ram_available_gb=40.0)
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
    assert all("free" not in l for l in rows.values() if l["status"] == "granted")


def test_ago_switches_to_days_at_24_hours():
    assert run_wait.ago(59) == "59 s"
    assert run_wait.ago(3600) == "1 h 0 min"
    assert run_wait.ago(86400 - 1) == "23 h 59 min"
    assert run_wait.ago(86400) == "1 d 0 h"
    assert run_wait.ago(21 * 86400 + 600) == "21 d 0 h"
    assert run_wait.ago(21 * 86400 + 7200) == "21 d 2 h"


@pytest.mark.parametrize("reason,ends", [
    ("swap/RAM guard is active: only 0.4 GB free, under the 1.5 GB headroom", "it starts by itself once enough memory is free"),
    ("needs 4.0 GB, and other programs leave 2.2 GB for a job: waiting is unlikely to help", "it starts by itself once about 1.8 GB more is free"),
    ("swap/RAM guard is active: swap in use (300 MB)", None), ("would leave 2.9 GB free, under the 8 GB headroom", None), (None, None)])
def test_what_ends_a_wait_for_memory(reason, ends):
    assert run_wait.ends(reason) == ends
    assert (ends or "by itself") in run_wait.describe(dict(LEASE, reason=reason, held_by=[]), 1065.0) or not ends


def test_status_says_it_too(monkeypatch, capsys):
    from loadcap import cli
    reason = "swap/RAM guard is active: only 0.4 GB free, under the 1.5 GB headroom"
    st = {"jobs": [{"id": "j_1", "state": "queued", "label": "npm test", "pid": None}], "leases": [dict(LEASE, id="l", job_id="j_1", reason=reason)],
          "queue": [{"id": "l", "job_id": "j_1", "position": 1, "reason": reason}], "mac": {"cores": 8}, "settings": {}}
    monkeypatch.setattr(cli, "api", lambda *a, **kw: st)
    cli.cmd_status(None)
    assert reason + ", it starts by itself once enough memory is free]" in capsys.readouterr().out


def test_no_line_says_that_less_than_nothing_would_stay_free(tmp_path):
    c = Core(DB(str(tmp_path / "w.db")))
    c.mac = dict(c.mac, cores=8, ram_total_gb=64.0, ram_available_gb=40.0)
    sid = c.register_session({"name": "a"})["session_id"]
    c.request_lease({"session_id": sid, "cpu_cores": 1, "ram_gb": 30})
    lease = c.request_lease({"session_id": sid, "cpu_cores": 1, "ram_gb": 30})
    assert (lease["status"], lease["reason"]) == ("queued", "would leave 0.0 GB free, under the 8 GB headroom")


def test_a_waiting_guess_is_shown_with_the_size_that_its_reason_speaks_of(tmp_path):
    """One line said "needs 1.0 GB, and other programs leave 0.9 GB" and the next, of the same wait, "needs 2 cores and 2 GB"."""
    c = Core(DB(str(tmp_path / "w.db")))
    c.mac = dict(c.mac, cores=8, ram_total_gb=8.0, ram_available_gb=1.4)
    sid = c.register_session({"name": "a"})["session_id"]
    ids = [c.request_lease({"session_id": sid, "cpu_cores": 2, "ram_gb": 2, "guessed": ["ram_gb"]})["lease_id"] for _ in range(2)]
    first = c._guess_head
    rows = c.explain_waits(c.db.q("SELECT * FROM leases WHERE status='queued' ORDER BY created_at"))
    assert rows[0]["reason"].startswith("would leave 0.4 GB free") and rows[0]["ram_gb"] == 1.0
    # (what it asks for is kept, and so is how long the first one has waited)
    assert c.db.one("SELECT ram_gb FROM leases WHERE id=?", (ids[0],))["ram_gb"] == 2.0 and c._guess_head == first and first[0] == ids[0]
