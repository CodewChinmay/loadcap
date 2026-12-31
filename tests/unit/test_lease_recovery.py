"""What a job asked for survives a coordinator that is killed at the worst moment."""
import subprocess
import sys
import time

import pytest

from made_up import ask, coordinator

SIZES = {"cpu_cores": 2.0, "ram_gb": 3.0, "disk_gb": 4.0, "guessed": ["ram_gb"], "slots": ["sim"]}
KEPT = {"cpu_cores": 2.0, "ram_gb": 3.0, "disk_gb": 4.0, "guessed": "ram_gb", "slots": {"sim": None}}


@pytest.fixture
def core(tmp_path):
    return started(str(tmp_path / "r.db"))


def started(path):
    c = coordinator(path)
    c.disk_look = lambda folder: {"dev": 1, "mount": "/", "free": 50.0, "total": 100.0}
    c.update_settings({"slots": {"sim": {"values": ["A"]}}})
    return c


def job(c, **size):
    jid, got = ask(c, **dict({"cpu_cores": None, "ram_gb": None}, **size))
    return jid, got["lease_id"]


def test_a_lease_and_its_note_on_the_job_are_written_together(core, monkeypatch):
    update = core.db.update

    def killed(table, key_col, key, fields):
        if "resources" in fields:
            raise KeyboardInterrupt()
        return update(table, key_col, key, fields)
    monkeypatch.setattr(core.db, "update", killed)
    with pytest.raises(KeyboardInterrupt):
        job(core, **SIZES)
    assert core.db.q("SELECT * FROM leases") == []


@pytest.mark.parametrize("size, kept", [(SIZES, KEPT), ({"slots": ["sim"]}, {"slots": {"sim": None}}), ({"disk_gb": 4}, {"disk_gb": 4.0})])
def test_a_job_without_the_note_gets_all_of_it_back(core, size, kept):
    """(a database of an older coordinator, or one that was killed between the two)"""
    jid, _ = job(core, **size)
    core.db.x("UPDATE jobs SET resources=NULL")
    again = started(core.db.path)
    again.on_startup()
    found = again.job(jid)["resources"]
    assert {k: found[k] for k in kept} == kept


def test_a_relaunch_asks_for_the_slot_again(core, monkeypatch):
    monkeypatch.setattr("loadcap.core.jobs.ALLOW_RELAUNCH", True)
    monkeypatch.setattr(core, "launch_mac_job", lambda j: (True, ""))
    jid, lid = job(core, **SIZES)
    core.db.x("UPDATE jobs SET resources=NULL, exited=1, state='needs_relaunch', resume_cmd='true' WHERE id=?", (jid,))
    core.release_lease(lid)
    _, other = job(core, slots=["sim"])
    core.request_resume(jid)
    l = core.db.one("SELECT * FROM leases WHERE job_id=? ORDER BY rowid DESC", (jid,))
    assert l["status"] == "queued" and l["reason"].startswith("waiting for the slot sim") and l["disk_gb"] == 4
    core.release_lease(other)
    assert core.db.one("SELECT slots FROM leases WHERE id=?", (l["id"],))["slots"] == {"sim": "A"}


def test_a_notebook_that_goes_quiet_keeps_its_place_as_long_as_its_kernel_holds_the_memory(core):
    kernel = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        jid, lid = job(core, ram_gb=3)
        core.progress(jid, {"pid": kernel.pid, "self_pid": True, "step": 1})
        core.report_state(jid, {"state": "finished", "exited": True, "end_reason": "done"})
        core.db.x("UPDATE sessions SET last_heartbeat = last_heartbeat - 3600")
        core.last_wake_at -= 3600
        core.reap()
        assert core.db.one("SELECT status FROM leases WHERE id=?", (lid,))["status"] == "granted"
    finally:
        kernel.kill()
        kernel.wait()
    for _ in range(100):            # (Windows can take a moment to forget a process that has ended)
        core._linger_tick()
        if core.db.one("SELECT status FROM leases WHERE id=?", (lid,))["status"] == "released":
            break
        time.sleep(0.1)
    else:
        pytest.fail("the lease outlived the kernel")
