"""Waiting for free disk space: the setting keep_disk_gb and `loadcap run --disk`, on made-up volumes."""
# ruff: noqa: F811 (fixtures that are imported)
import asyncio
import os
import threading
import time

import pytest

from loadcap import app, cli, run_cmd, run_wait, sandbox_queue, service
from loadcap.core import ApiError, disk
from made_up import coordinator
from test_run_retry import run, runs, world  # noqa: F401 (fixtures)

VOLUME = ("C:" if os.name == "nt" else "") + "/Volumes/usb"         # (an absolute path is recorded, any other is not)
HOME, USB = disk.HOME, VOLUME + "/app"


@pytest.fixture
def free(monkeypatch):
    """The free GB of each volume, by the folder that is asked about. An exception is raised instead."""
    at = {HOME: 50.0, USB: 50.0}

    def measure(path):
        gb = at.get(path, at[HOME])
        if isinstance(gb, Exception):
            raise gb
        usb = path.startswith(VOLUME)
        return gb if isinstance(gb, dict) else {"dev": 2 if usb else 1, "mount": "/Volumes/usb" if usb else "/", "free": gb, "total": 500.0}
    monkeypatch.setattr(disk, "measure", measure)
    monkeypatch.setattr(disk, "LOOK_S", 0.0)
    return at


@pytest.fixture
def core(tmp_path, free):
    return coordinator(tmp_path / "d.db")


def settle(c):
    """The looks that are under way end."""
    for hit in list(c._disks.values()):
        hit["thread"].join()


def look(c, path):
    c.disk_look(path)
    settle(c)
    return c.disk_look(path)


def ask(c, cwd=None, label="build", settled=True, **more):
    sid = c.register_session({"name": "a"})["session_id"]
    jid = c.create_job({"session_id": sid, "label": label, "cwd": cwd})["job_id"]
    if settled:
        c.disk_looking(dict(more, job_id=jid))      # (as app.disk_known does)
        settle(c)
    return c.request_lease(dict({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1}, **more))


def lease(c, r):
    c.schedule()
    settle(c)
    c.schedule()
    return c.db.one("SELECT * FROM leases WHERE id=?", (r["lease_id"],))


def told(c):
    return [e for e in c.db.q("SELECT * FROM events") if "disk space" in e["msg"]]


def test_nobody_who_sets_nothing_waits_or_is_measured(core, free, monkeypatch):
    free[HOME] = 0.0
    monkeypatch.setattr(disk, "measure", lambda path: pytest.fail("looked at a disk"))
    r = ask(core)
    assert r["status"] == "granted"
    core.release_lease(r["lease_id"])
    assert not core._disks


def test_a_job_waits_says_which_volume_and_starts_when_there_is_room(core, free):
    core.update_settings({"keep_disk_gb": 5})
    free[HOME] = 3.19
    r = ask(core, "/Users/x/app")
    words = "waiting for disk space: 3.1 GB free on /, 5 GB kept free"
    assert (r["status"], r["reason"]) == ("queued", words)
    assert [q["reason"] for q in core.build_state()["queue"]] == [words]
    for free[HOME] in (3.0, 2.0):       # (said once, not with every look)
        lease(core, r)
    e, = told(core)
    assert e["private"] and e["level"] == "warn" and "'build' is " + words == e["msg"]
    free[HOME] = 5.0
    assert lease(core, r)["status"] == "granted"


def test_it_is_never_published(core, free):
    core.update_settings({"keep_disk_gb": 5})
    free[HOME] = 1.0
    ask(core)
    assert "disk" not in str(core.public_snapshot())


def test_the_volume_of_the_job_and_the_one_of_the_home_folder_count(core, free):
    core.update_settings({"keep_disk_gb": 5})
    free[USB] = 0.25
    assert ask(core, USB)["reason"] == "waiting for disk space: 256 MB free on /Volumes/usb, 5 GB kept free"
    free[USB], free[HOME] = 50.0, 4.0
    assert "free on /, " in ask(core, USB)["reason"]


def test_it_keeps_its_age_and_holds_up_nobody(core, free):
    core.update_settings({"keep_disk_gb": 5})
    free[USB] = 1.0
    first = ask(core, USB)
    asked = lease(core, first)["created_at"]
    assert ask(core)["status"] == "granted"         # (on another volume, behind it)
    assert core.check_lease({"cpu_cores": 1, "ram_gb": 1})["status"] == "granted"
    full = ask(core, cpu_cores=8)                   # an ordinary wait still holds up those behind it
    assert full["status"] == "queued" and ask(core)["status"] == "queued"
    row = lease(core, first)
    assert row["created_at"] == asked and core.queue()[0]["id"] == first["lease_id"]


def test_what_running_jobs_asked_for_on_that_volume_is_taken_off(core, free):
    free[USB] = 25.0
    a = ask(core, USB, disk_gb=10)
    assert (a["status"], a["disk_gb"]) == ("granted", 10)
    assert ask(core, disk_gb=45)["status"] == "granted"             # another volume
    core.update_settings({"keep_disk_gb": 8})
    b = ask(core, USB, disk_gb=10)
    assert b["reason"] == ("waiting for disk space: 25 GB free on /Volumes/usb, needs 10 GB, 10 GB asked for by running jobs, "
                           "8 GB kept free")
    assert ask(core, USB)["status"] == "granted"                    # it asked for nothing, and 8 GB are free
    core.release_lease(a["lease_id"])
    assert lease(core, b)["status"] == "granted"


def test_returning_a_disk_reservation_does_not_give_back_what_the_build_wrote(core, free, monkeypatch):
    """Two worktrees on the same volume. The last write and the release fall between two looks at the disk."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(disk.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(disk, "LOOK_S", 2.0)
    core.update_settings({"keep_disk_gb": 5})
    other = VOLUME + "/other"
    free[USB] = free[other] = 11.5
    first = ask(core, USB, disk_gb=4)
    next_build = ask(core, other, disk_gb=3)
    assert "4 GB asked for by running jobs" in next_build["reason"]
    free[USB] = free[other] = 7.5
    core.release_lease(first["lease_id"])
    assert lease(core, next_build)["reason"] == "waiting for disk space: 7.5 GB free on /Volumes/usb, needs 3 GB, 5 GB kept free"
    free[USB] = free[other] = 8.0
    clock["t"] += disk.LOOK_S
    assert lease(core, next_build)["status"] == "granted"


def test_a_folder_that_disappears_on_release_keeps_its_running_build_on_the_right_volume(core, free, monkeypatch):
    """One worktree is gone when another build ends. Its reservation still counts until its own build ends."""
    monkeypatch.setattr(disk.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(disk, "LOOK_S", 2.0)
    other = VOLUME + "/other"
    free[USB] = free[other] = 10.0
    first = ask(core, USB, disk_gb=4)
    running = ask(core, other, disk_gb=4)
    large = ask(core, USB, disk_gb=7)
    small = ask(core, USB, disk_gb=6)
    assert (first["status"], running["status"], large["status"], small["status"]) == ("granted", "granted", "queued", "queued")
    free[other] = FileNotFoundError("worktree removed")
    core.report_state(lease(core, first)["job_id"], "finished")
    assert lease(core, large)["status"] == "queued"
    assert lease(core, small)["status"] == "granted"
    assert ask(core, disk_gb=50)["status"] == "granted"     # (nothing reserved on the home volume)


def test_a_look_started_before_release_cannot_bring_back_the_old_free_space(core, free, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(disk.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(disk, "LOOK_S", 2.0)
    first = ask(core, USB, disk_gb=40)
    clock["t"] += disk.LOOK_S
    seen, go, quick = threading.Event(), threading.Event(), disk.measure

    def slow(path):
        v = quick(path)
        seen.set()
        go.wait(30)
        return v
    monkeypatch.setattr(disk, "measure", slow)
    try:
        assert core.disk_look(USB)["free"] == 50 and seen.wait(5)
        before = core._disks[USB]["thread"]
        free[USB] = 10
        core.release_lease(first["lease_id"])
        assert core.disk_look(USB) == disk.LOOKS
        assert core._disks[USB]["thread"] is before
    finally:
        go.set()
    settle(core)
    assert look(core, USB)["free"] == 10


def test_only_a_granted_reservation_expires_its_volumes_readings(core, free, monkeypatch):
    monkeypatch.setattr(disk, "LOOK_S", 60)
    first = ask(core, USB, disk_gb=40)
    waiting = ask(core, USB, disk_gb=20)
    plain = ask(core, USB)
    assert (first["status"], waiting["status"], plain["status"]) == ("granted", "queued", "granted")
    here, home = core.disk_look(USB), core.disk_look(HOME)
    core.release_lease(waiting["lease_id"])
    core.release_lease(plain["lease_id"])
    assert core.disk_look(USB) is here
    thread = core._disks[USB]["thread"]
    core.release_lease(first["lease_id"])
    assert core._disks[USB]["thread"] is thread and core.disk_look(HOME) is home


def test_a_very_long_folder_is_looked_at_and_not_the_home_folder_instead(core, free):
    deep = VOLUME + "/" + "abc/" * 250               # (1013 characters: node_modules in node_modules in a worktree)
    free[deep] = 1.0
    r = ask(core, deep, disk_gb=5)
    assert r["reason"] == "waiting for disk space: 1 GB free on /Volumes/usb, needs 5 GB"
    free[deep] = OSError(63, "File name too long")
    core._disks.clear()
    why = lease(core, r)["reason"]
    assert why.endswith("can't be read") and "/Volumes/usb/abc" in why and len(why) < 200
    # longer than any system can look at: said, and not measured somewhere else
    r = ask(core, VOLUME + "/" + "abc/" * 2000, disk_gb=5)
    assert (r["status"], r["reason"]) == ("queued", "waiting for disk space: the path of its folder is too long to look at its volume; "
                                                    "start it from another folder, or without --disk")
    assert ask(core, disk_gb=5)["status"] == "granted"  # (a client that names no folder: the home folder, as documented)


def test_a_relaunch_asks_for_the_same_space(core):
    r = ask(core, disk_gb=7)
    jid = lease(core, r)["job_id"]
    assert core.job(jid)["resources"]["disk_gb"] == 7


def test_a_volume_that_cant_be_measured(core, free):
    core.update_settings({"keep_disk_gb": 5})
    free[USB] = OSError(5, "Input/output error")
    assert ask(core, USB)["status"] == ask(core, USB)["status"] == "granted"
    assert ["Input/output error" in e["msg"] for e in told(core)] == [True]         # once
    r = ask(core, USB, disk_gb=1)
    assert r["reason"] == "waiting for disk space: the free space of the volume of %s can't be read" % USB
    free[USB] = 50.0
    assert lease(core, r)["status"] == "granted"


def test_nothing_is_kept_free_where_nobody_can_write(core, free):
    core.update_settings({"keep_disk_gb": 5})
    free[USB] = {}
    assert ask(core, USB)["status"] == "granted"
    free[HOME] = 1.0
    assert ask(core, USB)["status"] == "queued"


def test_a_drive_that_hangs_stops_nothing(core, monkeypatch):
    gone, calls = threading.Event(), []

    def hangs(path):
        calls.append(path)
        gone.wait(30)
        return {"dev": 1, "mount": "/", "free": 9.0, "total": 10.0}
    monkeypatch.setattr(disk, "measure", hangs)
    clock = {"t": 1000.0}
    monkeypatch.setattr(disk.time, "monotonic", lambda: clock["t"])
    try:
        assert core.disk_look("/net") == disk.LOOKS and not told(core)      # (not known yet, which is no failure)
        clock["t"] += disk.PATIENCE_S
        assert [core.disk_look("/net") for _ in range(5)] == [None] * 5
        assert calls == ["/net"]            # no second thread beside the one that hangs
    finally:
        gone.set()
    core._disks["/net"]["thread"].join()
    assert core.disk_look("/net")["free"] == 9.0


def test_a_slow_drive_is_judged_by_its_last_answer(core, free, monkeypatch):
    assert look(core, USB)["free"] == 50.0
    settle(core)
    go = threading.Event()
    monkeypatch.setattr(disk, "measure", lambda path: go.wait(30) and {"free": 1.0})
    assert core.disk_look(USB)["free"] == 50.0 and not told(core)
    go.set()


def test_slow_folders_do_not_hold_up_the_scheduler(core, free, monkeypatch):
    """Six worktrees on a drive that takes half a second for each answer: every round took three seconds."""
    go, quick = threading.Event(), disk.measure
    monkeypatch.setattr(disk, "measure", lambda path: go.wait(30) and quick(path))
    monkeypatch.setattr(disk, "PATIENCE_S", 60)         # (a busy computer needs more than half a second for these lines)
    with monkeypatch.context() as m:
        m.setattr(threading.Thread, "join", lambda *a: pytest.fail("the scheduler waits for a folder"))
        slow = [ask(core, "%s%d" % (USB, i), settled=False, disk_gb=5) for i in range(6)]
        core.schedule()
        assert {(r["status"], r["reason"]) for r in slow} == {("queued", disk.LOOKS)}
    go.set()
    assert [lease(core, r)["status"] for r in slow] == ["granted"] * 6 and not told(core)


@pytest.mark.parametrize("answers", [True, False])
def test_nobody_takes_the_room_of_a_job_while_the_first_answer_is_due(core, free, monkeypatch, answers):
    """It waited all day for a rule to end, or was paused: its volume is looked at now, and it is its turn. A drive that doesn't
    answer holds up those behind it no longer than that."""
    go, quick, clock = threading.Event(), disk.measure, {"t": 1000.0}
    monkeypatch.setattr(disk, "measure", lambda path: (path != USB or go.wait(30)) and quick(path))
    monkeypatch.setattr(disk.time, "monotonic", lambda: clock["t"])
    assert look(core, HOME)
    try:
        first = ask(core, USB, settled=False, disk_gb=5, cpu_cores=8)
        assert core.wait_ahead({"cpu_cores": 1, "ram_gb": 1})["ahead"] == 1         # (and nobody is told that there is room)
        behind = ask(core, settled=False, cpu_cores=8)
        assert (first["reason"], behind["status"], behind["reason"]) == (disk.LOOKS, "queued", "waiting")
        assert [q["held_back"] for q in core.queue()] == [False, False]
        if answers:
            go.set()
            settle(core)
        clock["t"] += disk.PATIENCE_S
        core.schedule()
        assert [q["id"] for q in core.queue()] == [(behind if answers else first)["lease_id"]]
    finally:
        go.set()


def test_a_look_at_a_disk_takes_no_patience_from_a_guess(core, free, monkeypatch):
    """A guessed size gets smaller after 30 minutes at the front. A drive that is slow once must not set that back to 0."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(disk.time, "monotonic", lambda: clock["t"])
    ask(core, cpu_cores=6)
    guess = ask(core, disk_gb=5, cpu_cores=8, guessed=["cpu_cores"])["lease_id"]
    core._guess_first[guess] -= 1000
    settle(core)        # (one of its looks that ends after the clock moved would be a new answer)
    since, go, quick = core._guess_first[guess], threading.Event(), disk.measure
    monkeypatch.setattr(disk, "measure", lambda path: go.wait(30) and quick(path))
    clock["t"] += disk.FRESH_S
    try:
        core.schedule()
        assert core.db.one("SELECT reason FROM leases WHERE id=?", (guess,))["reason"] == disk.LOOKS
        assert core._guess_first == {guess: since}
    finally:
        go.set()
    settle(core)
    core.schedule()
    assert core._guess_first == {guess: since}


def test_nothing_starts_past_the_setting_while_the_first_answer_is_due(core, free, monkeypatch):
    go, quick = threading.Event(), disk.measure
    monkeypatch.setattr(disk, "measure", lambda path: go.wait(30) and quick(path))
    monkeypatch.setattr(disk, "PATIENCE_S", 60)
    core.update_settings({"keep_disk_gb": 5})
    free[HOME] = 1.0
    r = ask(core, settled=False)
    assert (r["status"], r["reason"]) == ("queued", disk.LOOKS) and not told(core)
    go.set()
    assert lease(core, r)["reason"] == "waiting for disk space: 1 GB free on /, 5 GB kept free" and len(told(core)) == 1


def test_a_request_waits_for_the_first_answer_and_the_coordinator_goes_on(core, free, monkeypatch):
    """`loadcap run --disk` is not told to queue only because nobody has looked at its folder before."""
    go, quick, done = threading.Event(), disk.measure, []
    monkeypatch.setattr(disk, "measure", lambda path: go.wait(30) and quick(path))
    monkeypatch.setattr(disk, "PATIENCE_S", 30)
    monkeypatch.setattr(app, "core", core)

    async def both():
        asked = asyncio.ensure_future(app.disk_known({"disk_gb": 5}))
        for _ in range(3):
            await asyncio.sleep(0)
            done.append(asked.done())
        go.set()
        return await asked
    assert asyncio.run(both()) == {"disk_gb": 5} and done == [False] * 3
    assert ask(core, settled=False, disk_gb=5)["status"] == "granted"
    assert not core.disk_looking({}) and not core.disk_looking({"backend": "kaggle", "disk_gb": 5})


def test_the_next_command_is_judged_by_what_the_last_one_left_free(core, free, monkeypatch):
    """`loadcap run --disk 40` twice in a row: nobody waited, so nobody has looked since the first one asked."""
    clock, quick = {"t": 1000.0}, disk.measure
    monkeypatch.setattr(disk.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(disk, "LOOK_S", 2.0)        # (with 0 the last question would start another look, and have to win a race with it)
    core.release_lease(ask(core, disk_gb=40)["lease_id"])
    go = threading.Event()
    monkeypatch.setattr(disk, "measure", lambda path: go.wait(30) and quick(path))
    clock["t"] += disk.FRESH_S - 1
    free[HOME] = 20.0
    assert core.disk_looking({"disk_gb": 40})
    go.set()
    settle(core)
    assert not core.disk_looking({"disk_gb": 40})
    assert ask(core, settled=False, disk_gb=40)["reason"] == "waiting for disk space: 20 GB free on /, needs 40 GB"


@pytest.mark.parametrize("hangs", [False, True])
def test_an_old_answer_does_not_count_for_ever(core, free, monkeypatch, hangs):
    """The drive is unplugged: what was free on it once lets no job with --disk start, however often it is asked for."""
    clock, end = {"t": 1000.0}, threading.Event()
    monkeypatch.setattr(disk.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(disk, "LOOK_S", 2.0)
    assert look(core, USB)["free"] == 50.0 and look(core, HOME)
    if hangs:
        monkeypatch.setattr(disk, "measure", lambda path: end.wait(30) and {})
    free[USB] = OSError(6, "Device not configured")
    try:
        seen = []
        for _ in range(33):
            clock["t"] += 3
            seen.append(core.disk_look(USB))
            hangs or settle(core)
        assert seen[0]["free"] == 50.0 and seen[8]["free"] == 50.0 and seen[9:] == [None] * 24      # (27 s, 30 s)
        assert len(told(core)) == 1
        monkeypatch.setattr(disk, "PATIENCE_S", 0)          # (or it waits for the home folder, last looked at long ago)
        assert ask(core, USB, settled=False, disk_gb=1)["reason"].endswith("can't be read")
    finally:
        end.set()


@pytest.mark.parametrize("bad", ["5", True, None, -1, [5], float("nan"), float("inf")])
def test_only_a_number_is_taken(core, bad):
    with pytest.raises(ApiError) as e:
        core.update_settings({"keep_disk_gb": bad})
    assert e.value.status == 400 and core.settings()["keep_disk_gb"] == 0


def test_the_real_volume_of_this_folder(tmp_path):
    v = disk.measure(str(tmp_path))
    assert 0 <= v["free"] <= v["total"] and os.path.isabs(v["mount"])
    assert disk.size(4.99, down=True) == "4.9 GB" and disk.size(0.5) == "512 MB"


# ----------------------------------------------------------------------------------------------- loadcap run
def test_the_line_says_that_waiting_may_not_help():
    line = run_wait.describe({"reason": "waiting for disk space: 3.1 GB free on /, 5 GB kept free", "position": 1, "cpu_cores": 2.0,
                              "ram_gb": 2.0}, time.time())
    assert line == ("loadcap run: queued, number 1 in the queue (waiting for disk space: 3.1 GB free on /, 5 GB kept free); "
                    + run_wait.DISK_TIP)


@pytest.mark.parametrize("disk_gb, asked, tip", [
    (999, "999 GB", "ask for less with --disk"),
    (498, "498 GB and 5 GB kept free", "ask for less with --disk, keep less free with `loadcap limits --keep-disk`, or run it on a larger volume")])
def test_a_volume_that_is_too_small_gets_no_advice_to_clean_up(core, free, monkeypatch, capsys, disk_gb, asked, tip):
    """More than the whole volume holds: nothing that is deleted would help, and keeping less free only where the job alone would fit."""
    core.update_settings({"keep_disk_gb": 5})
    r = ask(core, "/Users/x/app", disk_gb=disk_gb)
    assert r["reason"] == "waiting for disk space: asked for %s, but / has 500 GB in all: waiting can't help" % asked
    line = run_wait.describe(dict(r, position=1), time.time())
    monkeypatch.setattr(cli, "api", lambda method, path: core.build_state())
    assert cli.cmd_status(None) == 0
    for text in (line, capsys.readouterr().out):
        assert tip in text and "free some space" not in text and ("keep less free" in text) == ("keep less free" in tip)
    assert "needs 490 GB" in ask(core, "/Users/x/app", disk_gb=490)["reason"]       # (that much can become free)


def test_keeping_more_free_than_the_volume_has_says_so(core, free):
    """A small image, or /tmp in memory: no job there could ever start, and the line said "free some space"."""
    core.update_settings({"keep_disk_gb": 5})
    free[USB] = {"dev": 2, "mount": "/Volumes/usb", "free": 1.9, "total": 2.0}
    r = ask(core, USB)
    assert (r["status"], r["reason"]) == ("queued", "waiting for disk space: 5 GB kept free, but /Volumes/usb has 2 GB in all: waiting can't help")
    assert "--keep-disk" in run_wait.disk_tip(r["reason"])
    core.update_settings({"keep_disk_gb": 1})
    assert lease(core, r)["status"] == "granted"


def test_giving_up_says_it_too(world, run, free):
    world.free()
    world.core.update_settings({"keep_disk_gb": 5})
    free[HOME] = 1.0
    rc, ran, err = run("--max-wait", "9")
    assert (rc.code, ran) == (75, 0) and "1 GB free on /" in err and run_wait.DISK_TIP in err.splitlines()[-2]


def test_a_wait_for_the_disk_space_that_the_projects_file_asks_for_names_the_file(world, run, free, tmp_path, home, monkeypatch):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "repo" / ".loadcap.json").write_text('{"commands": {"sh": {"disk": 90}}}')
    monkeypatch.chdir(tmp_path / "repo")
    world.free()
    rc, ran, err = run("--max-wait", "9")
    assert (rc.code, ran) == (75, 0) and err.count(".loadcap.json asks for 90 GB of free disk space; with --disk 0") == 1
    assert run("--disk", "0")[:2] == (5, 1)


def test_run_asks_for_space(world, run, free):
    world.free()
    assert run("--disk", "10GB")[:2] == (5, 1)
    assert world.mine("leases")[-1]["disk_gb"] == 10


def not_started(result, why):
    rc, ran, err = result
    rc = getattr(rc, "code", rc)
    line, = [x for x in err.splitlines() if "NOT started" in x]
    return (rc, ran) == (69, 0) and why in line and "Leave out --disk" in line


def test_an_older_coordinator_that_ignores_it_starts_nothing(world, run, monkeypatch):
    world.free()
    real = cli.api
    monkeypatch.setattr(cli, "api", lambda method, path, *a, **k: {
        x: v for x, v in real(method, path, *a, **k).items() if x != "disk_gb"} if path == "/leases" and method == "POST"
        else real(method, path, *a, **k))
    assert not_started(run("--disk", "10"), "an older version")
    assert world.mine()[-1]["state"] == "finished" and world.mine("leases")[-1]["status"] == "released"


def test_without_the_coordinator_in_a_sandbox_and_inside_a_job_it_starts_nothing(world, run, free, monkeypatch):
    outer = {"id": "l_1", "cpu_cores": 2, "ram_gb": 2, "gpu": False, "disk_gb": 4}
    monkeypatch.setattr(run_cmd.run_nested, "outer_lease", lambda ask: outer)
    assert not_started(run("--disk", "10"), "inside a loadcap job")
    assert run("--disk", "4")[:2] == (5, 1)
    monkeypatch.setattr(run_cmd, "ensure_up", lambda: False)
    monkeypatch.setattr(service, "problem", "it has stopped")
    monkeypatch.setattr(sandbox_queue, "connect", lambda: None)

    def go():
        args = cli.build_parser().parse_args(["run", "--disk", "10", "--", "never-run"])
        return cli.cmd_run(args)
    assert go() == 69
    monkeypatch.setenv("LOADCAP_OFFLINE", "1")      # (`loadcap run` sets it there: not for the tests after this one)
    monkeypatch.setattr(sandbox_queue, "connect", lambda: type("Box", (), {})())
    assert go() == 69
