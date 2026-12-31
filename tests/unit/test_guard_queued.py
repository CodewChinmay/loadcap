"""The guard and jobs that still wait for their lease: such a job (a queued `loadcap run`) is registered, but
its command has not started. It holds no memory, so stopping it frees none, and nothing can confirm a stop."""
import subprocess
import sys
import types

import pytest

from loadcap import system
from loadcap.core import guard
from made_up import ask


def sample(avail, swap=0.0, pressure="normal"):
    return {"cpu_pct": 10.0, "cores": 4, "ram_total_gb": 16.0, "ram_available_gb": avail, "ram_used_pct": 50.0,
            "pressure": pressure, "swap_used_mb": swap, "swap_total_mb": 3072.0, "gpu_pct": None, "ts": 0.0}


@pytest.fixture
def core(tmp_path):
    import loadcap.core as core_mod
    from loadcap.db import DB
    c = core_mod.Core(DB(str(tmp_path / "guard.db")))
    c.update_settings({"ram_headroom_gb": 2.4})
    c.guard_tick(sample(14.0))
    return c


def _wrapped_job(c, label):
    """What `loadcap run` does before it starts the command: a session, a job, a lease."""
    return ask(c, label, 2, 2, job={"resume_cmd": "true"})


def test_the_guard_asks_the_running_job_and_not_a_queued_one(core):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        running, lease = _wrapped_job(core, "running")
        assert lease["status"] == "granted"
        core.progress(running, {"pid": proc.pid, "self_pid": True, "self_pgid": True, "step": 0})
        _, second = _wrapped_job(core, "running too")
        queued, waiting = _wrapped_job(core, "queued")          # 4 of 4 cores are leased
        assert second["status"] == "granted" and waiting["status"] == "queued"
        for _ in range(4):
            core.guard_tick(sample(1.0))
        assert core.guard["status"] == "tripped"
        assert core.job(queued)["desired"] == "running" and not core.job(queued)["exit_after_save"]
    finally:
        proc.kill()
        proc.wait()


def test_swap_growth_does_not_block_a_queue_with_nothing_running(core):
    core.guard_tick(sample(1.0))
    core.guard_tick(sample(1.0))                                 # tripped: what asks now has to wait
    _, a = _wrapped_job(core, "a")
    _, b = _wrapped_job(core, "b")
    assert a["status"] == b["status"] == "queued"
    for _ in range(10):                                          # memory is free again; the swap that was used stays used
        core.guard_tick(sample(14.0, swap=120.0))
        core.schedule()
    assert core.guard["status"] != "tripped", core.guard
    got = {r["status"] for r in core.db.q("SELECT status FROM leases")}
    assert got == {"granted"}, got


@pytest.mark.parametrize("grows_when_short", [True, False])
def test_a_growing_page_file_never_counts_on_windows(core, monkeypatch, grows_when_short):
    """Windows writes idle programs to the page file all the time: more of it says nothing, also while it reports pressure."""
    monkeypatch.setattr(system, "SWAP_GROWS_WHEN_SHORT", grows_when_short)
    seen = set()
    for swap in (60.0, 500.0, 500.0, 900.0, 900.0):
        core.guard_tick(sample(14.0, swap=swap, pressure="warn"))
        seen.add(core.guard["status"])
    assert ("tripped" in seen) == grows_when_short, seen
    core.guard_tick(sample(1.0, swap=900.0))
    core.guard_tick(sample(1.0, swap=900.0))
    assert core.guard["status"] == "tripped"        # short of RAM: everywhere


def test_a_little_too_little_memory_does_not_read_as_enough(core):
    """It said "only 2.4 GB free, under the 2.4 GB headroom"."""
    for _ in range(3):
        core.guard_tick(sample(2.36))
    assert core.guard["status"] == "tripped" and core.guard["reason"] == "only 2.3 GB free, under the 2.4 GB headroom"
    core.headroom_changed()
    assert core.guard["reason"] == "only 2.3 GB free, under the 2.4 GB headroom"


def test_strict_is_refused_where_swap_is_always_in_use(core, monkeypatch):
    from loadcap.core.validate import ApiError
    monkeypatch.setitem(system.UNSUPPORTED, "strict", "not here")
    with pytest.raises(ApiError, match="not here"):
        core.update_settings({"guard_mode": "strict"})
    assert core.settings()["guard_mode"] == "growth"


def test_a_job_says_what_it_needs_also_while_the_guard_is_active_for_what_other_programs_hold(core):
    """The guard trips a few seconds into the wait, for up to a minute, and its reason says nothing about how the wait ends."""
    for _ in range(2):
        core.guard_tick(sample(0.4))
    assert core.guard["status"] == "tripped"
    big, small = ask(core, "big", ram=2)[1], ask(core, "small", ram=0.05)[1]
    core.schedule()
    assert core.db.one("SELECT reason FROM leases WHERE id=?", (big["lease_id"],))["reason"].startswith(
        "needs 2.0 GB, and other programs leave 0.0 GB for a job")
    core.release_lease(big["lease_id"], "gone")
    core.guard_tick(sample(0.6))                # it would fit: only the guard keeps it
    core.schedule()
    row = core.db.one("SELECT status, reason FROM leases WHERE id=?", (small["lease_id"],))
    assert (row["status"], row["reason"]) == ("queued", "swap/RAM guard is active: only 0.6 GB free, under the 2.4 GB headroom")


@pytest.mark.parametrize("ours", [True, False])
def test_the_guard_lets_go_after_a_minute_only_when_no_job_is_there(core, monkeypatch, ours):
    """Other programs hold the memory then, and nothing can be stopped. A job of ours can."""
    clock = [1000.0]
    monkeypatch.setattr(guard, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    if ours:
        assert _wrapped_job(core, "running")[1]["status"] == "granted"
    for _ in range(3):
        core.guard_tick(sample(1.0))
    assert core.guard["status"] == "tripped"
    core.guard["last_action_at"] = None         # (else it would hold on for ten minutes for that reason)
    clock[0] += guard.GUARD_IDLE_S + 1
    core.guard_tick(sample(1.0))
    assert (core.guard["status"] == "tripped") is ours
