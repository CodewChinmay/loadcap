"""Swap that grows: when it means that memory is short, and when a trip is over again. All memory here is made up, or
was recorded by bench/oversubscribed.py."""
import json
import os
import types

import pytest

from loadcap import sysmon, system
from loadcap.core import Core, guard
from loadcap.core.config import default_ram_headroom_gb
from loadcap.db import DB
from test_guard_queued import sample as small_sample

RESULTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "bench", "results")


class Machine(object):
    """One job of loadcap's runs, and the guard looks every 2 s."""

    def __init__(self, folder, monkeypatch, total):
        self.t, self.total, self.headroom = 0.0, total, default_ram_headroom_gb(total)
        monkeypatch.setattr(system, "SWAP_GROWS_WHEN_SHORT", True)      # (on Windows it never counts: test_guard_queued.py)
        monkeypatch.setattr(guard, "time", types.SimpleNamespace(monotonic=lambda: self.t))
        self.core = Core(DB(str(folder / "swap.db")))
        self.core.update_settings({"ram_headroom_gb": self.headroom})
        self.look(total / 2)
        self.sid = self.core.register_session({"name": "s"})["session_id"]
        self.job = self.core.create_job({"session_id": self.sid, "backend": "mac", "label": "job", "pid": os.getpid()})["job_id"]
        self.core.progress(self.job, {"step": 1})

    def look(self, avail, swap=0.0, pressure="normal", n=1, seconds=2):
        """-> is the guard tripped after these samples?"""
        for _ in range(n):
            self.t += seconds
            self.core.guard_tick(dict(small_sample(avail, swap, pressure), ram_total_gb=self.total))
        return self.core.guard["status"] == "tripped"

    def asked(self):
        return self.core.job(self.job)["reason"] == "guard"

    def said(self):
        return [r["msg"] for r in self.core.db.q("SELECT msg FROM events WHERE msg LIKE '%guard%' OR msg LIKE '%Guard%'")]


@pytest.fixture
def machine(tmp_path, monkeypatch):
    return lambda total=64.0: Machine(tmp_path, monkeypatch, total)


@pytest.mark.parametrize("step", [5.0, 40.0, 2000.0])
def test_swap_that_grows_with_plenty_of_ram_free_stops_nothing(machine, step):
    m = machine()
    for n in range(200):
        assert not m.look(30.0, swap=n * step)
    assert not m.asked() and m.core.guard["status"] == "ok" and not m.said(), m.said()


@pytest.mark.parametrize("step", [5.0, 40.0, 2000.0])
@pytest.mark.parametrize("pressure", ["warn", "critical"])
def test_with_memory_pressure_raised_it_acts_although_much_seems_free(machine, step, pressure):
    """Compressed memory, or a file cache that is needed: "available" can look high while the machine is short."""
    m, n = machine(), 0
    while n * step <= 64:                       # (critical pressure alone trips it as well)
        assert not m.look(30.0, swap=n * step, pressure="warn")
        n += 1
    assert not m.look(30.0, swap=n * step, pressure=pressure)
    assert m.look(30.0, swap=(n + 1) * step, pressure=pressure) and m.asked()
    assert "swap grew by" in m.core.guard["reason"] and "pressure" in m.core.guard["reason"]


def test_ram_that_runs_out_while_swap_grows_is_acted_on_at_once(machine):
    """The second sample with grown swap has always been the one that trips it."""
    m = machine()
    m.look(30.0, swap=0.0)
    assert not m.look(16.0, swap=300.0)
    assert m.look(8.9, swap=900.0) and m.asked()                # (above the headroom of 8 GB, but by less than 1 GB)
    assert m.core.guard["reason"] == "swap grew by 900 MB with only 8.9 GB free"


def test_one_short_sample_without_growth_is_not_enough(machine):
    m = machine()
    assert not m.look(8.9, pressure="warn", n=20)
    assert not m.look(7.9) and not m.look(30.0) and not m.look(7.9)
    assert m.look(7.9)


def test_what_was_put_into_swap_long_ago_does_not_count_when_memory_gets_short(machine):
    m = machine()
    m.look(30.0, swap=3000.0, n=100)
    assert not m.look(8.5, swap=3000.0, pressure="warn", n=20) and not m.asked()
    assert not m.look(8.5, swap=3100.0)
    assert m.look(8.5, swap=3100.0)                             # new growth does


def test_growth_while_memory_is_short_adds_up_however_slow(machine):
    m = machine()
    assert not any(m.look(8.5, swap=float(n), seconds=60) for n in range(65))
    m.look(8.5, swap=65.0)
    assert m.look(8.5, swap=66.0)


def test_pressure_that_comes_and_goes_is_one_trip(machine):
    m = machine()
    for n in range(20):
        m.look(30.0, swap=500.0 + n, pressure="warn" if n % 3 else "normal")
    assert len([x for x in m.said() if "tripped" in x]) == 1, m.said()
    assert m.look(30.0, swap=520.0, n=2)
    assert not m.look(30.0, swap=520.0)                         # over, and what grew until now is not held against the next job
    assert not m.look(8.5, swap=520.0, pressure="warn", n=5)


def test_after_a_trip_one_odd_sample_is_not_the_next_one(machine):
    m = machine()
    assert m.look(30.0, swap=500.0, pressure="warn", n=2)
    assert m.look(30.0, swap=500.0, n=2) and not m.look(30.0, swap=500.0)
    assert not m.look(30.0, swap=500.0, pressure="critical")
    assert m.look(30.0, swap=500.0, pressure="critical")


@pytest.mark.parametrize("total, opens", [(8.0, 1.9), (16.0, 3.0), (32.0, 5.8), (64.0, 9.0), (128.0, 9.0)])
def test_the_queue_opens_again_after_a_shortage(machine, total, opens):
    """A machine of 8 GB keeps 1.5 GB free. With other programs open it may never have 2.5 GB free again."""
    m = machine(total)
    assert m.look(m.headroom - 0.5, swap=2000.0, n=2) and m.asked()
    m.core.report_state(m.job, {"state": "finished", "exited": True, "end_reason": "failed"})
    m.look(m.headroom - 0.5, swap=2000.0, n=2)                  # (its memory is seen to be free with the next samples)
    assert m.look(opens - 0.2, swap=2000.0, n=10)
    lease = m.core.request_lease({"session_id": m.sid, "backend": "mac", "cpu_cores": 1, "ram_gb": 0.1})
    assert lease["status"] == "queued"
    assert m.look(opens, swap=2000.0, n=2) and not m.look(opens, swap=2000.0)
    assert m.core.db.one("SELECT status FROM leases WHERE id=?", (lease["lease_id"],))["status"] == "granted"


def test_linux_without_psi_goes_by_the_free_ram(machine, monkeypatch):
    def no_file():
        raise FileNotFoundError("/proc/pressure/memory")
    m = machine(16.0)
    monkeypatch.setattr(sysmon, "MAC", False)
    monkeypatch.setattr(sysmon, "LINUX", True)
    monkeypatch.setattr(sysmon, "_psi_memory", no_file)
    pressure = sysmon.sample()["pressure"]
    assert pressure == "normal"
    assert not m.look(9.0, swap=700.0, pressure=pressure, n=100)
    assert not m.look(2.9, swap=760.0, pressure=pressure, n=5)
    assert not m.look(2.9, swap=800.0, pressure=pressure)
    assert m.look(2.9, swap=800.0, pressure=pressure) and m.asked()


@pytest.mark.parametrize("name, seems_more, trips", [
    ("oversubscribed-macos-20261226/oversubscribed-macos-synthetic-1", 0, 27.89),
    ("oversubscribed-macos-20261226/oversubscribed-macos-excalidraw-1", 3, 150.17),     # (as if macOS called 3 GB more "available")
    ("oversubscribed-20261226/oversubscribed-synthetic-24gb-1", 0, 4.03),
    ("oversubscribed-20261226/oversubscribed-vscode-1", 0, 24.23)])
def test_real_shortages_are_noticed_when_they_always_were(machine, name, seems_more, trips):
    """Recorded with all jobs started at once. trips: the second at which the guard of 0.5.0 tripped, for which any growth of
    swap was enough."""
    with open(os.path.join(RESULTS, name + ".json")) as f:
        d = json.load(f)
    m, last = machine(d["machine"]["ram_total_gb"]), -9.0
    series = next(r for r in d["results"] if r["mode"] == "at-once")["series"]
    for row in (dict(zip(series["columns"], r)) for r in series["rows"]):
        if row["t_s"] - last < 1.9:
            continue
        last = row["t_s"]
        level = {2: "warn", 4: "critical"}.get(row["pressure"], "normal") if "pressure" in row else \
            "critical" if row["psi_full_avg10"] >= sysmon.PSI_CRITICAL_FULL else "warn" if row["psi_some_avg10"] >= sysmon.PSI_WARN_SOME else "normal"
        if m.look(m.total + seems_more - row["ram_in_use_gb"], row["swap_gb"] * 1024, level):
            break
    assert m.core.guard["status"] == "tripped" and last == trips


def test_when_swap_has_shrunk_growth_counts_from_there(machine):
    m = machine()
    m.core._swap_counts_from(5000.0)
    m.look(30.0, swap=100.0)
    assert m.look(30.0, swap=2000.0, pressure="warn", n=2) and "swap grew by 1900 MB" in m.core.guard["reason"]


def test_what_grew_while_no_coordinator_ran_stops_nothing(machine):
    """Started by the next `loadcap run`, days later: swap is where it is, and memory pressure is raised."""
    m = machine()
    m.look(30.0, swap=300.0, n=100)
    m.look(30.0, swap=100.0)
    m.core = Core(m.core.db)
    assert not m.look(30.0, swap=5000.0, pressure="warn", n=5) and not m.asked()
    assert m.look(30.0, swap=5100.0, pressure="warn", n=2) and m.asked()        # (this has grown now)
