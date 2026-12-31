"""Whom the guard asks to stop first, and the word to the starter of a job that uses far more memory than it asked for.
All samples and footprints are made up: no test here uses memory."""
import argparse
import os
import threading
import types

import pytest

from loadcap import cli, core as core_pkg, job_memory, run_cmd, top
from loadcap.core import Core, over_use, real_use, scheduler
from loadcap.db import DB
from test_guard_queued import sample as small_sample

GB = 1073741824


def sample(avail=30.0, swap=0.0, total=64.0):
    return dict(small_sample(avail, swap), ram_total_gb=total, cores=64)


class Jobs(object):
    """Running jobs with made-up memory, each started 10 s after the one before."""

    def __init__(self, core, monkeypatch):
        self.core, self.used = core, {}         # job id -> GB per process, or None: it can't be measured
        self.clock = 1.9e9
        monkeypatch.setattr(core_pkg, "now", lambda: self.clock)
        # (else a computer that stalls for 0.1 s takes a reading for a slow one, which then counts for longer)
        monkeypatch.setattr(scheduler, "time", types.SimpleNamespace(perf_counter=lambda: self.clock))
        pids = {}
        monkeypatch.setattr(core, "_alive", lambda j: None if j["id"] not in self.used else True)
        monkeypatch.setattr(core, "_job_procs", lambda j: None if self.used.get(j["id"]) is None else [
            types.SimpleNamespace(pid=pids.setdefault((j["id"], n), 900000 + len(pids))) for n in range(len(self.used[j["id"]]))])
        monkeypatch.setattr(core_pkg, "proc_footprint", lambda pid: next(
            int(self.used[jid][n] * GB) for (jid, n), p in pids.items() if p == pid))
        self.pids = pids

    def add(self, label, asked, *used, prio=2, lease=True, **kw):
        c = self.core
        self.clock += 10
        sid = c.register_session({"name": label, "priority": prio})["session_id"]
        jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": label, "resume_cmd": "true"}, **kw))["job_id"]
        if lease:
            c.db.insert("leases", {"id": "l_" + jid, "session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": asked,
                                   "status": "granted", "granted_at": self.clock, "created_at": self.clock})
        c.db.update("jobs", "id", jid, {"state": "running", "reported": 1, "created_at": self.clock})
        if used:
            self.used[jid] = None if used == (None,) else list(used)
        return jid

    def more(self, j, jid=None, cpu=1):
        """Another lease of 10 GB for the session of job j, or for that job itself (jid)."""
        self.core.db.insert("leases", {"id": "l_2", "session_id": j["session_id"], "job_id": jid, "backend": "mac", "cpu_cores": cpu,
                                       "ram_gb": 10, "status": "granted", "created_at": self.clock + 1})

    def tick(self, avail=1.0, n=1, seconds=10, swap=0.0):
        for _ in range(n):
            self.clock += seconds
            self.core.guard_tick(sample(avail, swap))

    def asked(self):
        rows = self.core.db.q("SELECT msg, job_id FROM events WHERE msg LIKE 'Guard asked%' ORDER BY id")
        return [self.core.job(r["job_id"])["label"] for r in rows]

    def end(self, label):
        """The job has stopped, as the guard asked it to."""
        jid = self.core.db.one("SELECT id FROM jobs WHERE label=?", (label,))["id"]
        self.used.pop(jid, None)
        self.core.report_state(jid, {"state": "finished", "exited": True, "end_reason": "failed"})

    def order(self):
        """The guard asks one after another, and nothing ever frees enough."""
        while True:
            n = len(self.asked())
            self.tick(n=3)
            if len(self.asked()) == n:
                return self.asked()
            self.end(self.asked()[-1])


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    c = Core(DB(str(tmp_path / "g.db")))
    c.update_settings({"ram_headroom_gb": 8})
    c.guard_tick(sample())
    return Jobs(c, monkeypatch)


# ------------------------------------------------------------------------------------------- whom the guard asks
def test_the_job_that_is_the_reason_goes_before_newer_small_ones(jobs):
    """4 GB asked for, 65 GB used, and small test runs that are newer: only the big one is asked."""
    jobs.add("train", 4, 65.0)
    for n in range(4):
        jobs.add("tests %d" % n, 2, 0.5)
    jobs.tick(n=5)
    assert jobs.asked() == ["train"]
    guard = jobs.core.guard
    assert guard["last_action"].endswith("GB headroom): it asked for 4 GB, uses 65 GB"), guard["last_action"]
    assert guard["asked"]["why"] == "it asked for 4 GB, uses 65 GB"


def test_two_offenders_the_biggest_excess_first_whatever_the_priority(jobs):
    jobs.add("much over", 4, 30.0, prio=1)
    jobs.add("fair", 25, 20.0, prio=3)
    jobs.add("over", 2, 12.0, prio=3)
    assert jobs.order() == ["much over", "over", "fair"]


@pytest.mark.parametrize("asked, used", [(20, 24.0), (2, 4.5)])
def test_a_little_more_than_asked_for_is_no_reason(jobs, asked, used):
    """Less than half as much again, or less than a sixteenth of the machine's memory: today's order."""
    jobs.add("a little over", asked, used, prio=1)
    jobs.add("low", 10, 9.0, prio=3)
    assert jobs.order() == ["low", "a little over"]
    assert "asked for" not in jobs.core.guard["last_action"]


def test_what_counts_as_much_goes_by_the_machine():
    assert [over_use.much_gb(t) for t in (None, 8, 16, 64, 128)] == [1, 1, 1, 4, 8]


def test_a_stop_that_frees_next_to_nothing_comes_after_the_others(jobs):
    """Nobody uses more than it asked for. The small ones are newer and less important."""
    jobs.add("big", 40, 38.0, prio=1)
    jobs.add("medium", 4, 3.0, prio=3)
    jobs.add("small", 2, 0.4, prio=3)
    jobs.tick(n=3)
    assert jobs.asked() == ["medium"]
    jobs.end("medium")
    jobs.tick(n=3)
    assert jobs.asked() == ["medium", "big"]
    assert jobs.core.guard["asked"]["why"] == "it uses 38 GB, and those before it next to nothing"
    jobs.end("big")
    jobs.tick(n=3)
    assert jobs.asked() == ["medium", "big", "small"]       # (nothing bigger is left)


def test_small_jobs_are_left_alone_while_the_big_one_does_not_go(jobs):
    """The big one can't be force-stopped (its process isn't known to be the job's)."""
    jobs.add("big", 4, 65.0)
    jobs.add("small", 2, 0.5)
    jobs.tick(n=60)
    assert jobs.asked() == ["big"] and jobs.core.guard["status"] == "tripped"
    told = [r["payload"] for r in jobs.core.db.q("SELECT payload FROM outbox WHERE kind='command'")]
    assert [t["label"] for t in told] == ["big"] and "still running (it asked for 4 GB, uses 65 GB)" in told[0]["text"]
    jobs.end("big")
    jobs.tick(avail=40.0, n=5)
    assert jobs.core.guard["status"] == "ok" and jobs.core.guard["asked"] is None and jobs.asked() == ["big"]


def test_small_jobs_that_hold_much_together_are_asked_when_the_big_one_does_not_go(jobs):
    jobs.add("big", 4, 10.0)
    for n in range(5):
        jobs.add("small %d" % n, 2, 0.9)
    jobs.tick(n=12)
    assert jobs.asked() == ["big", "small 4"]
    jobs.end("small 4")                             # (3.6 GB are left in the others: not much any more)
    jobs.tick(n=12)
    assert jobs.asked() == ["big", "small 4"]


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("less", [{"avail": 4.0}, {"avail": 5.0, "swap": 1024.0}])
def test_the_guard_does_not_stay_idle_while_memory_goes_on_shrinking(jobs, frozen, less):
    """The big one can't be stopped, or is frozen and nothing could start it again."""
    a = jobs.add("big", 4, 10.0, **({"resume_cmd": None} if frozen else {}))
    if frozen:
        jobs.core._frozen[a] = {}
    jobs.add("old", 2, 0.5)
    jobs.add("new", 2, 0.5)
    first = [] if frozen else ["big"]
    jobs.tick(avail=5.0, n=20)
    assert jobs.asked() == first
    jobs.tick(n=20, **less)
    assert jobs.asked() == first + ["new"]          # one, and then again only when it goes on
    jobs.tick(avail=2.0, n=20)
    assert jobs.asked() == first + ["new", "old"]
    jobs.core._frozen.clear()


def test_a_peak_that_is_over_is_no_reason(jobs):
    """Readings are kept for 5 s for the queue. The guard measures again before it asks anybody."""
    a = jobs.add("had a peak", 2, 16.0, prio=1)
    b = jobs.add("low", 4, 2.0, prio=3)
    assert jobs.core._job_rss_gb(jobs.core.job(a)) == 16
    jobs.used.update({a: [0.1], b: [12.0]})
    jobs.tick(n=2, seconds=2)
    assert jobs.asked() == ["low"] and jobs.core.guard["asked"]["why"] == "it asked for 4 GB, uses 12 GB"


def test_a_small_client_of_a_daemon_is_not_passed_over(jobs):
    """The memory of `docker build` is in the daemon, where nobody sees whose it is."""
    jobs.add("big", 12, 10.0, prio=1)
    jobs.add("web image", 4, 0.05, prio=3, resume_cmd="make image", size_keys=["a" * 32], size_name="docker")
    jobs.tick(n=2)
    assert jobs.asked() == ["web image"] and jobs.core.guard["asked"]["why"] == ""


@pytest.mark.parametrize("label, cmd, first", [
    ("web image", "docker build -t web .", "client"), ("x", "loadcap run -q --max-ram 8 -- env A=1 docker build .", "client"),
    ("x", "cd app && ./gradlew assemble", "client"), ("x", "docker-compose -f a.yml build", "client"), ("docker build --label 'cut o", None, "client"),
    ("tests of docker docs", "npm test", "big")])
def test_after_a_restart_its_own_words_say_it(jobs, label, cmd, first):
    a = jobs.add("big", 12, 10.0, prio=1)
    jobs.add(label, 4, 0.05, prio=3, resume_cmd=cmd)
    jobs.tick(n=2)
    assert jobs.asked() == [jobs.core.job(a)["label"] if first == "big" else label]


def test_two_leases_of_one_job_count_together(jobs):
    a = jobs.add("two leases", 2, 13.0)
    c, j = jobs.core, jobs.core.job(a)
    assert c._over_asked(j) == (2, 13)
    jobs.more(j, a, 3)
    assert c._asked_gb(j) == 12 and c._over_asked(j) is None
    use = c.use_view(c.db.one("SELECT * FROM leases WHERE id='l_2'"))
    assert (use["asked_cpu_cores"], use["asked_ram_gb"]) == (4, 12)


def two_leases(jobs, used):
    a = jobs.add("two leases", 2, used)
    jobs.more(jobs.core.job(a), a)
    return jobs.core.db.q("SELECT * FROM leases WHERE job_id=? ORDER BY created_at", (a,))


def test_the_queue_counts_what_a_job_with_two_leases_holds_once(jobs):
    assert jobs.core._held_gb(two_leases(jobs, 9.0)) == 9


@pytest.mark.parametrize("used, promised", [(1.0, [1, 10]), (9.0, [0, 3]), (15.0, [0, 0])])
def test_what_a_job_with_two_leases_may_still_take(jobs, used, promised):
    """12 GB less what it holds already, never below 0."""
    assert [jobs.core._promised_gb(g) for g in two_leases(jobs, used)] == promised


def macos(jobs, available=40.0, free=40.0, programs=24.0):
    """What macOS reports (GB)."""
    jobs.core.mac = dict(jobs.core.mac, ram_available_gb=available, ram_free_gb=free, ram_file_gb=0.0, ram_app_gb=programs)


def fits(jobs, ram):
    jobs.clock += 6             # (a reading counts for 5 s)
    return jobs.core.check_lease({"cpu_cores": 1, "ram_gb": ram})["status"] == "granted"


def test_the_queue_counts_what_workers_share_once(jobs, shared):
    """Nine workers show the same 6 GB. The other 26 of the 32 GB that their job asked for may still come."""
    a = jobs.add("workers", 32, *[6.0] * 9)
    macos(jobs)
    assert not fits(jobs, 20) and fits(jobs, 6)
    assert jobs.core._promised_gb(jobs.core.db.one("SELECT * FROM leases WHERE job_id=?", (a,))) == pytest.approx(26)
    jobs.used[a] = [14.0] + [6.0] * 8       # (one has taken 8 GB for itself, and they are no longer free)
    macos(jobs, 32.0, 32.0, 32.0)
    assert fits(jobs, 6) and not fits(jobs, 6.1)


def test_what_workers_hold_for_themselves_is_not_kept_free_a_second_time(jobs, shared):
    """Eight test workers that share next to nothing hold all that their job asked for."""
    a = jobs.add("tests", 16, *[2.0] * 8)
    shared["data"] = 0.1
    macos(jobs, 24.0, 24.0, 40.0)
    assert fits(jobs, 15) and not fits(jobs, 16)
    n = len(shared["counted"])
    assert fits(jobs, 15) and len(shared["counted"]) == n       # (nothing has changed: not counted again)
    jobs.pids.update({k: pid + 1000 for k, pid in jobs.pids.items()})       # (others have taken their place)
    assert fits(jobs, 15) and jobs.core._held_gb([{"job_id": a}]) == pytest.approx(15.3, abs=0.01)


def test_memory_that_cannot_be_looked_through_counts_as_shared(jobs, shared, monkeypatch):
    jobs.add("workers", 32, *[6.0] * 9)
    macos(jobs)
    monkeypatch.setattr(job_memory.Mac, "parts", lambda self, pid: (0, []))
    assert not fits(jobs, 20) and fits(jobs, 6)


def test_a_count_that_takes_long_is_not_made_again_at_once(jobs, shared):
    """Until then only what is surely the job's own counts: that is the cautious side."""
    a = jobs.add("workers", 32, *[6.0] * 9)
    shared["took"] = 0.2
    g = jobs.core.db.one("SELECT * FROM leases WHERE job_id=?", (a,))

    def promised(*used):
        jobs.used[a] = list(used)
        jobs.clock += 6
        return jobs.core._promised_gb(g)
    assert promised(*[6.0] * 9) == pytest.approx(26) and len(shared["counted"]) == 9
    assert promised(*[8.0] * 9) == pytest.approx(24)            # (surely 8: the biggest)
    assert promised(*[7.0] * 9) == pytest.approx(25) and len(shared["counted"]) == 9
    jobs.clock += 9 * 0.2 * over_use.REST
    assert promised(*[8.0] * 9) == pytest.approx(8) and len(shared["counted"]) == 18


def compilers(jobs, shared, asked=16):
    """A build with eight compilers of 1.5 GB that share nothing. -> (its id, a function: others have taken their place)"""
    a = jobs.add("build", asked, *[1.5] * 8)
    shared.update(data=0.0, took=0.03)

    def others():
        jobs.pids.update({k: pid + 1000 for k, pid in jobs.pids.items() if k[0] == a})
    return a, others


def test_a_job_that_fits_starts_beside_one_whose_processes_come_and_go(jobs, shared, monkeypatch):
    """All the compilers are others at every look. What the last count found is true of none of them, so the one that decides
    on the start counts too; and it doesn't begin with who was there 4 s ago."""
    a, others = compilers(jobs, shared)
    macos(jobs, 17.0, 17.0, 30.0)               # (8 of headroom, 4 for the rest of what the build asked for: 5 are left)
    mac = {k: v for k, v in jobs.core.mac.items() if k.startswith("ram_") and k != "ram_total_gb"}

    def ram():                                  # (between the first look and the one that decides)
        others()
        return mac
    monkeypatch.setattr(jobs.core, "ram_now", ram)
    jobs.core._job_rss_gb(jobs.core.job(a))
    jobs.clock += 4
    others()
    assert jobs.core.check_lease({"cpu_cores": 1, "ram_gb": 4})["status"] == "granted"
    assert len(shared["counted"]) == 16
    for _ in range(3):                          # (that was one in advance: no more of them until both are paid for)
        jobs.clock += 6
        others()
        assert jobs.core.check_lease({"cpu_cores": 1, "ram_gb": 4})["status"] == "queued" and len(shared["counted"]) == 16
    jobs.clock += 2 * 8 * 0.03 * over_use.REST
    assert jobs.core.check_lease({"cpu_cores": 1, "ram_gb": 4})["status"] == "granted"


def test_the_word_to_the_starter_does_not_count_all_the_time(jobs, shared):
    """A pool that renews its workers looks like a runaway each time. The coordinator does nothing else while it counts."""
    a = jobs.add("pool", 8, *[6.0] * 9)
    shared["took"] = 0.1
    for _ in range(12):
        jobs.clock += 5
        jobs.core.over_tick()
        jobs.pids.update({k: pid + 1000 for k, pid in jobs.pids.items()})
    assert len(shared["counted"]) == 2 * 9 and not jobs.core._over_said
    jobs.used[a] = [20.0] + [6.0] * 8           # (that needs no count)
    jobs.clock += 5
    jobs.core.over_tick()
    assert list(jobs.core._over_said) == [a]


def test_what_a_job_said_at_its_start_counts_last(jobs):
    a = jobs.add("no lease", 0, 9.0, lease=False)
    c, j = jobs.core, dict(jobs.core.job(a), resources={"ram_gb": 3})
    assert c._asked_gb(j) == 3
    jobs.more(j)
    assert c._asked_gb(j) == 10


@pytest.fixture
def group(tmp_path, monkeypatch):
    """(a core with a job that has a process group, a function: what is measured for that job)"""
    c = Core(DB(str(tmp_path / "g.db")))
    c.groups["j"] = {"pgid": 900001, "started": 0, "child": None, "adopted": True}
    monkeypatch.setattr(c, "_group_state", lambda jid: "alive")
    return c, lambda: c._job_rss_gb({"id": "j", "backend": "mac", "pid": None})


def test_a_group_that_cannot_be_listed_is_not_measured(group, monkeypatch):
    c, read = group
    for members in (None, []):                      # (the second: it is there, and none of its processes shows)
        monkeypatch.setattr(core_pkg, "group_members", lambda pgid: members)
        c._rss.clear()
        assert read() is None


def test_a_process_that_ends_while_its_group_is_measured_does_not_matter(group, monkeypatch):
    monkeypatch.setattr(core_pkg, "group_members", lambda pgid: [os.getpid(), 2 ** 30])
    monkeypatch.setattr(core_pkg, "proc_footprint", lambda pid: 2 * GB)
    assert group[1]() == 2


def test_memory_is_measured_again_after_the_clock_was_set_back(group, monkeypatch):
    clock, gb, read = [1.9e9], [20], group[1]
    monkeypatch.setattr(core_pkg, "group_members", lambda pgid: [os.getpid()])
    monkeypatch.setattr(core_pkg, "proc_footprint", lambda pid: gb[0] * GB)
    monkeypatch.setattr(core_pkg, "now", lambda: clock[0])
    assert read() == 20
    clock[0], gb[0] = clock[0] - 3600, 28
    assert read() == 28


@pytest.mark.parametrize("platform, first", [("darwin", "one"), ("linux", "workers")])
def test_on_macos_the_order_goes_by_what_one_process_surely_uses(jobs, monkeypatch, platform, first):
    """Eight workers of 6 GB may all show the same 6 GB."""
    monkeypatch.setattr(over_use.sys, "platform", platform)
    jobs.add("one", 2, 36.0)
    jobs.add("workers", 2, *[6.0] * 8)
    jobs.tick(n=2)
    assert jobs.asked() == [first]


@pytest.mark.parametrize("broken", ["_job_rss_gb", "_asked_gb"])
def test_when_measuring_fails_priority_and_age_decide(jobs, monkeypatch, broken):
    jobs.add("over", 4, 65.0)
    jobs.add("new", 2, 0.5)
    jobs.add("important", 2, 0.5, prio=1)
    monkeypatch.setattr(jobs.core, broken, lambda *_a: 1 / 0)
    assert jobs.order() == ["new", "over", "important"]


def test_nothing_measurable_lowest_priority_then_newest(jobs):
    jobs.add("old", 4, None)
    jobs.add("important", 4, None, prio=1)
    jobs.add("no process", 4)
    jobs.add("new", 4, None)
    jobs.add("low", 4, None, prio=3)
    assert jobs.order() == ["low", "new", "no process", "old", "important"]


def test_a_job_that_cannot_be_measured_is_neither_first_nor_passed_over(jobs):
    jobs.add("fair", 30, 28.0)
    jobs.add("no process", 4)
    jobs.add("small", 2, 0.5)
    jobs.add("over", 4, 20.0, prio=1)
    assert jobs.order() == ["over", "no process", "fair", "small"]


def test_a_job_without_a_lease_asked_for_nothing(jobs):
    jobs.add("fair", 30, 28.0)
    a = jobs.add("no lease", 0, 9.0, lease=False)
    jobs.tick(n=2)
    assert jobs.asked() == ["no lease"] and jobs.core.guard["asked"]["why"] == "it asked for nothing, uses 9 GB"
    # ...unless its session holds one that names no job
    jobs.more(jobs.core.job(a))
    assert jobs.core._over_asked(jobs.core.job(a)) is None


def test_a_frozen_job_that_nothing_could_start_again_is_not_asked(jobs):
    a = jobs.add("frozen", 4, 40.0, resume_cmd=None)
    jobs.core._frozen[a] = {}
    jobs.add("small", 2, 0.5)
    jobs.tick(n=4)
    assert jobs.asked() == []                       # (its flag asks the user to decide)
    assert [f["rule"] for f in jobs.core.db.q("SELECT rule FROM flags")] == ["frozen_no_resume"]
    jobs.core._frozen.clear()


@pytest.fixture
def shared(jobs, monkeypatch):
    """On macOS: shared["data"] GB are the same memory in all processes that hold any, the rest is their own. counted: the
    processes that were looked at for that, and each took so many seconds."""
    how, page = {"data": 6.0, "counted": [], "took": 0.0}, 4096
    monkeypatch.setattr(job_memory, "kernel_page", lambda: page)

    class Mac(job_memory.Mac):
        def __init__(self):
            pass

        def parts(self, pid):
            how["counted"].append(pid)
            jobs.clock += how["took"]
            gb = next((jobs.used[jid][n] for (jid, n), p in jobs.pids.items() if p == pid), 0)       # (0: it has ended)
            data = min(gb, how["data"])
            return int((gb - data) * GB / page), [("the data", int(data * GB / page))]
    monkeypatch.setattr(job_memory, "Mac", Mac)
    monkeypatch.setattr(over_use.sys, "platform", "darwin")
    monkeypatch.setattr(over_use, "time", types.SimpleNamespace(perf_counter=lambda: jobs.clock))
    return how


def test_memory_that_workers_share_counts_once(jobs, shared, monkeypatch):
    """Eight workers forked from one that holds 6 GB: the footprint shows 54 GB."""
    counted = shared["counted"]
    a = jobs.add("workers", 8, *[6.0] * 9)
    jobs.add("low", 10, 9.0, prio=3)
    jobs.tick(n=2)
    assert jobs.asked() == ["low"] and len(counted) == 9
    jobs.clock += 60
    assert jobs.core._over_asked(jobs.core.job(a)) is None and len(counted) == 9        # (not counted again for nothing)
    one = jobs.add("one process", 4, 0.1, 30.0)                                         # (one alone is far over: no need to count)
    assert jobs.core._over_asked(jobs.core.job(one)) == (4, pytest.approx(30.1)) and len(counted) == 9
    # status, the learned size and the queue have the same number
    c = jobs.core
    lease = c.db.one("SELECT * FROM leases WHERE job_id=?", (a,))
    c.groups[a] = {"pgid": 900001, "started": 0, "child": None, "adopted": True}
    c._learning[a] = {"ram": 0.0, "n": 0, "due": 0.0}
    monkeypatch.setattr(real_use, "group_times", lambda pgid: {pgid: (1.0, 0.0)})
    c.use_tick()
    c.learn_tick()
    use = c.use_view(lease)
    assert (use["used_ram_gb"], use["over_ram_gb"], c._learning[a]["ram"], c._promised_gb(lease)) == (6, None, 6, 2)
    # a worker that writes has its copy for itself, and the footprint stays the same: so it is counted again now and then
    del counted[:]
    jobs.clock += 130
    assert c._used_gb(c.job(a)) == 6 and len(counted) == 9
    shared["data"] = 1.0
    jobs.clock += 130
    assert c._over_asked(c.job(a)) == (8, 46)           # (9 x 5 of their own, and 1 that they share)


@pytest.mark.parametrize("then", [[54.0], [27.0, 27.0], [6.0] * 5 + [12.0, 12.0]], ids=["one", "two", "two of the workers"])
def test_that_workers_shared_their_memory_says_nothing_about_what_comes_after_them(jobs, shared, then):
    """The same job, and 54 GB as before, but now they are its own."""
    a = jobs.add("workers", 8, *[6.0] * 9)
    jobs.add("fair", 10, 9.0, prio=3)
    assert jobs.core._over_asked(jobs.core.job(a)) is None
    jobs.used[a] = then
    jobs.tick(n=2)
    assert jobs.asked() == ["workers"]


def test_a_job_that_ends_while_its_memory_is_counted_is_not_far_over(jobs, shared, monkeypatch):
    """The count can outlast the reading, which is 5 s old at most. The guard would forget its rules, and stop the newest job."""
    a = jobs.add("workers", 8, *[6.0] * 9)
    parts = job_memory.Mac.parts

    def last(self, pid):
        got = parts(self, pid)
        if len(shared["counted"]) == 9:
            jobs.used[a], jobs.clock = None, jobs.clock + 6
        return got
    monkeypatch.setattr(job_memory.Mac, "parts", last)
    assert jobs.core._over_asked(jobs.core.job(a)) is None and len(shared["counted"]) == 9


# ------------------------------------------------------------------------------------------- what people see
def test_status_and_top_name_the_job_and_the_reason(jobs, monkeypatch, capsys):
    jobs.add("train", 4, 65.0)
    jobs.tick(n=2)
    st = jobs.core.build_state()
    monkeypatch.setattr(cli, "api", lambda *_a, **_k: st)
    assert cli.cmd_status(argparse.Namespace(json=False)) == 0
    assert "Memory guard active: only 1.0 GB free, under the 8 GB headroom, asked 'train' to stop, it asked for 4 GB, uses 65 GB\n" \
        in capsys.readouterr().out
    v = top.view(st, cli._active_jobs(st), types.SimpleNamespace(of=lambda j: None), jobs.clock)
    assert "memory guard: asked 'train' to stop | it asked for 4 GB, uses 65 GB" in [t for _k, t, _r in top.lines(v, 100)]


def test_what_a_job_uses_stays_on_the_machine(jobs):
    jobs.add("train", 4, 65.0)
    jobs.core.over_tick()
    jobs.tick(n=2)
    public = str(jobs.core.public_snapshot())
    assert "train" in public and "65 GB" not in public


def test_a_job_that_the_guard_stopped_is_not_said_to_have_failed_by_itself(jobs):
    jid = jobs.add("train", 4, 30.0)
    jobs.tick(n=3)
    assert jobs.asked() == ["train"]
    jobs.core.report_state(jid, {"state": "finished", "exited": True, "wrapper": True, "end_reason": "failed", "reason": "ended from outside (SIGTERM)"})
    assert (jobs.core.job(jid)["end_reason"], jobs.core.job(jid)["reason"]) == ("failed", "guard")


# ------------------------------------------------------------------------------------------- before memory is short
def test_whoever_started_a_job_that_uses_far_more_is_told_once(jobs):
    c = jobs.core
    a, b, fair = jobs.add("train", 4, 7.0), jobs.add("tests", 2, 5.5), jobs.add("fair", 10, 14.5)
    c.over_tick()
    assert not c._over_said                         # not twice as much, or not 4 GB more
    jobs.used[a] = [9.0]
    for _ in range(3):
        jobs.clock += 3600
        c.over_tick()
    flags = c.heartbeat(c.job(a)["session_id"], {})["flags"]
    assert [f["msg"] for f in flags] == ["'train' asked for 4 GB, uses 9 GB: next time run it with --ram 9, or end it at a limit with "
                                         "--max-ram 9. When memory runs short, the guard stops such jobs first. Now: `loadcap stop %s` ends it" % a]
    assert c.job(a)["state"] == "running" and not c._stops
    said = c.heartbeat(c.job(a)["session_id"], {"keepalive": True})["over_ram"]
    assert said[a].startswith("asked for 4 GB, uses 9 GB: ")
    assert "over_ram" not in c.heartbeat(c.job(b)["session_id"], {}) and "over_ram" not in c.heartbeat(c.job(fair)["session_id"], {})
    jobs.end("train")
    c.over_tick()
    assert not c._over_said and not c._once


@pytest.mark.parametrize("cap, asked, used, ram, advice", [
    (0, 20, 57.5, 56, "GB: next time run it with --ram 56, or end it at a limit with --max-ram 58. When"),
    (0, 20, 63.5, 56, "GB: next time run it with --ram 56. When"),
    (10, 4, 15.0, 10, "GB: next time run it with --ram 10, or end it at a limit with --max-ram 15. When"),
    (10, 10, 25.0, None, "GB: next time end it at a limit with --max-ram 25. When"),
    (10, 10, 63.5, None, "GB: no job can ask for more here. When")])
def test_nobody_is_told_to_ask_for_more_than_the_queue_takes(jobs, cap, asked, used, ram, advice):
    """64 GB, of which 8 stay free: --ram 58 would be refused, and so would more than the user's cap."""
    c, a = jobs.core, jobs.add("train", asked, used)
    c.update_settings({"max_ram_gb": cap})
    c.over_tick()
    assert advice in c._over_said[a][1]
    c._use[a] = {"seen": [], "ram": used}
    assert c.use_view(c.db.one("SELECT * FROM leases WHERE job_id=?", (a,)))["over_ram_gb"] == ram
    assert not c._refusal({"backend": "mac", "ram_gb": ram or asked, "cpu_cores": 1, "gpu": 0})


def test_a_job_that_has_a_memory_limit_is_not_told_to_set_one(jobs):
    a = jobs.add("train", 4, 9.0)
    jobs.core.limits_declared(a, {"max_ram": 20})
    jobs.core.over_tick()
    assert jobs.core._over_said[a][1] == "asked for 4 GB, uses 9 GB: next time run it with --ram 9. When memory runs short, the guard " \
                                         "stops such jobs first. Now: `loadcap stop %s` ends it" % a


def printed(monkeypatch, capsys, tmp_path, answer, *flags):
    """What `loadcap run` prints when its heartbeats are answered so. The command here ends after three of them."""
    beats, done = [], threading.Event()

    def api(method, path, body=None, timeout=None, **_kw):
        if path.endswith("/heartbeat"):
            beats.append(path)
            if len(beats) >= 3:
                done.set()
            return answer
        if "/inbox" in path:
            assert path.endswith("?peek=1"), "a command in the inbox isn't for loadcap run"
            return {"notes": [{"text": "use fewer\x1b[2J cores"}, {"text": "please"}]}
        if path == "/jobs":
            return {"job_id": "j_1", "state": "running"}
        if path == "/leases":
            return {"lease_id": "l_1", "status": "granted"} if method == "POST" else []
        if path == "/state":            # (asked for in a session that was given: how many cores all jobs may have)
            return {"settings": {}, "mac": {"cores": 8, "ram_total_gb": 16}}
        return {"session_id": "s_1", "id": "j_1", "state": "running"} if method != "GET" else {"id": "j_1", "state": "running"}

    real = threading.Event

    class Event(real):
        def wait(self, timeout=None):
            return real.wait(self, 0.01 if timeout == 20.0 else timeout)

    class Proc(object):
        pid = 999999

        def wait(self):
            assert done.wait(20)
            return 0

        def poll(self):
            return None
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path))
    monkeypatch.delenv("LOADCAP_JOB_ID", raising=False)
    monkeypatch.setattr(cli, "api", api)
    monkeypatch.setattr(run_cmd, "ensure_up", lambda: True)
    monkeypatch.setattr(run_cmd.threading, "Event", Event)
    monkeypatch.setattr(run_cmd, "_keep_awake_while", lambda pid: None)
    monkeypatch.setattr(cli.run_memory.Limit, "popen", lambda self, cmd, env=None, own_group=True, first=None: Proc())
    monkeypatch.setattr(cli.system, "in_own_group", lambda p: False)
    monkeypatch.setattr(cli.signal, "signal", lambda *_a: None)
    with pytest.raises(SystemExit) as end:
        cli.main(["run", "--cpu", "1", "--ram", "4"] + list(flags) + ["--", "true"])
    assert end.value.code == 0
    return capsys.readouterr().err


@pytest.mark.parametrize("quiet", [False, True])
def test_loadcap_run_prints_it_once(monkeypatch, capsys, tmp_path, quiet):
    err = printed(monkeypatch, capsys, tmp_path, {"over_ram": {"j_1": "asked for 4 GB, uses 9 GB: next time ..."}}, *["--quiet"] * quiet)
    assert err.count("loadcap run: this command asked for 4 GB, uses 9 GB") == (0 if quiet else 1), err


@pytest.mark.parametrize("session, said", [([], ["use fewer [2J cores", "please"]), (["--session", "s_1"], [])])
def test_loadcap_run_prints_a_note_from_the_dashboard_once(monkeypatch, capsys, tmp_path, session, said):
    """Its session is its own, so nobody else would read the note. In a session that was given, the agent reads it."""
    monkeypatch.delenv("LOADCAP_SESSION_ID", raising=False)
    err = printed(monkeypatch, capsys, tmp_path, {"unread_notes": 2}, *session)
    assert [x for x in err.splitlines() if "note" in x] == ["loadcap run: note from the dashboard: " + n for n in said]
