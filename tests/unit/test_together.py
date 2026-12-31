"""The parts of the queue in combination: named slots, limits by situation, disk space, pauses."""
import os
import subprocess
import sys

import pytest

from loadcap.core import Core, disk, when
import made_up
from test_order import B, World, w  # noqa: F401 (fixture)
from test_paused_in_queue import WAITER, core  # noqa: F401 (fixture)

TESTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def always(w, **caps):        # noqa: F811
    """A rule that is in force at every time of the day."""
    w.core.update_settings({"limit_rules": {"00:00-23:59": caps or None}})


def test_a_job_that_only_a_rule_holds_back_keeps_its_slot_from_nobody(w, monkeypatch):      # noqa: F811
    monkeypatch.setattr(when.time, "strftime", lambda fmt: "12:00")
    always(w, max_cpu_cores=4)
    big, small, third = w.ask(8, slots=["sim"]), w.ask(2, slots=["sim"]), w.ask(1, slots=["sim"])
    assert "it waits until that is over" in w.row(big)["reason"] and w.runs(small)
    assert w.row(third)["reason"] == "waiting for the slot sim, held by 'a job'"
    always(w)                 # the rule is over: now it waits for the slot, and is the next to get it
    assert w.row(big)["reason"] == "waiting for the slot sim, held by 'a job'"
    w.core.release_lease(small)
    assert w.runs(big) and not w.runs(third)


def test_a_job_that_would_start_now_without_the_rule_keeps_no_slot_either(w, monkeypatch):     # noqa: F811
    monkeypatch.setattr(when.time, "strftime", lambda fmt: "12:00")
    always(w, max_cpu_cores=4)
    w.ask(3)
    waits = w.ask(3, slots=["sim"])
    assert "your limit" in w.row(waits)["reason"] and w.runs(w.ask(1, slots=["sim"]))


def test_no_part_of_the_core_hides_a_method_of_another():
    """Core is put together from mixins: the same name in two of them would replace one without a word."""
    where = {}
    for part in Core.__mro__[1:-1]:
        for name in vars(part):
            if not name.startswith("__"):
                where.setdefault(name, []).append(part.__name__)
    assert {n: parts for n, parts in where.items() if len(parts) > 1} == {}


def ask(c, cores, slots=(), **more):
    """-> (job id, a function that gives its lease)"""
    jid, got = made_up.ask(c, "job", cores, job={"waiter": WAITER, "claims": True, "cwd": more.pop("cwd", None)}, slots=list(slots), **more)
    return jid, lambda: made_up.lease(c, got["lease_id"])


def test_a_paused_job_keeps_its_slot_from_nobody_and_gets_it_at_its_old_place(core, monkeypatch):        # noqa: F811
    monkeypatch.setattr("loadcap.core.jobs.waiter_known", lambda who: (who["pid"], who["birth"]) if who else (None, None))
    core.update_settings({"slots": {"sim": {"values": ["A"]}}})
    first, lease = ask(core, 2, ["sim"])
    assert lease()["slots"] == {"sim": "A"}
    core.request_pause(first)               # (before its command started: the slot goes to the next one)
    second, other = ask(core, 2, ["sim"])
    third, last = ask(core, 2, ["sim"])
    assert lease()["reason"].startswith("paused; ") and other()["slots"] == {"sim": "A"} and last()["status"] == "queued"
    assert core.check_lease({"cpu_cores": 1, "ram_gb": 1, "slots": "sim"})["reason"].startswith("waiting for the slot sim")
    core.request_resume(first)
    core.cancel(second)
    assert lease()["status"] == "granted" and lease()["slots"] == {"sim": "A"} and last()["status"] == "queued"


def test_a_lower_cap_refuses_a_job_behind_a_held_one_and_the_paused_one_too(core):      # noqa: F811
    holder, _ = ask(core, 8)
    paused, lease = ask(core, 6)
    core.request_pause(paused)
    _, big = ask(core, 5)
    _, small = ask(core, 2)
    core.update_settings({"max_cpu_cores": 4})
    assert [x()["status"] for x in (lease, big, small)] == ["refused", "refused", "queued"]
    core.cancel(holder)
    assert small()["status"] == "granted"


def test_a_job_that_waits_for_disk_space_keeps_its_slot_from_nobody(core, monkeypatch):     # noqa: F811
    monkeypatch.setattr(core, "disk_look", lambda path: {"dev": 1, "mount": "/", "free": 3.0, "total": 100.0})
    _, waits = ask(core, 2, ["sim"], disk_gb=10)
    _, small = ask(core, 2, ["sim"])
    assert waits()["reason"].startswith(disk.DISK) and small()["status"] == "granted"
    assert next(l for l in core.explain_waits([waits(), small()]) if l["id"] == waits()["id"]).get("held_by") is None


def test_a_reason_ends_with_the_rule_also_behind_others(w, monkeypatch):        # noqa: F811
    monkeypatch.setattr(when.time, "strftime", lambda fmt: "12:00")
    w.ask(14)
    always(w, max_cpu_cores=4)
    first, big = w.ask(3), w.ask(8)
    assert "it waits until that is over" in w.row(big)["reason"]
    always(w)
    assert w.row(first)["reason"].startswith("waiting for CPU cores") and w.row(big)["reason"] == "waiting"


@pytest.mark.parametrize("folder, name", [(TESTS, "order_sim"), (os.path.join(TESTS, "unit"), "liveness_sim")])
def test_a_simulation_never_works_in_the_users_own_folder(tmp_path, folder, name):
    """Imported by another program and without LOADCAP_HOME it takes a temporary one by itself."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOADCAP_")}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONPATH=os.pathsep.join([folder, os.path.dirname(TESTS)]))
    code = "import %s; from loadcap.core import config; print(config.DATA)" % name
    out = subprocess.run([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, timeout=60, check=True).stdout.decode().strip()
    assert not out.startswith(str(tmp_path)) and not (tmp_path / ".loadcap").exists()


@pytest.fixture
def ruled(w, monkeypatch):        # noqa: F811
    """At most 8 of the 16 cores while a rule is in force, and it is."""
    monkeypatch.setattr(when.time, "strftime", lambda fmt: "12:00")
    always(w, max_cpu_cores=8)
    return w


@pytest.mark.parametrize("turns", [False, True])
def test_small_jobs_that_keep_coming_pass_a_job_under_a_rule_only_for_a_while(ruled, turns):
    """Two of 4 cores always run, and one that needs all 8 waits: it starts once the last two that passed it have ended."""
    w = ruled        # noqa: F811
    w.core.update_settings({"take_turns": turns})
    small = [w.ask(4, agent=B), w.ask(4, agent=B)]
    big, passed = w.ask(8), 0
    for _ in range(12):
        small.append(w.ask(4, agent=B))
        w.clock["now"] += 100
        w.core.release_lease(small.pop(0))
        if w.runs(big):
            break
        passed += w.runs(small[-1])
        if w.runs(small[-1]):       # (and it says what is in use now, not what was when it was looked at)
            assert w.row(big)["reason"].startswith("waiting for CPU cores (8 of 8 asked for, your limit")
        else:
            assert w.row(small[-1])["reason"] == "waiting" and w.line()[0] == big and not w.core.queue()[0]["held_back"]
    assert w.runs(big) and 5 <= passed <= 7 and not w.runs(small[-1])


def test_who_comes_back_after_max_wait_has_been_passed_for_as_long_as_before(ruled):
    w, place = ruled, {"key": "0" * 32, "agent": True}        # noqa: F811
    w.ask(4)
    big = w.ask(8, job_id=w.job("big"))
    assert w.runs(w.ask(1)) and w.row(big)["passed"]
    w.clock["now"] += when.RULE_PATIENCE_S - 60
    assert w.core.leave_queue(big, {"place": place})["kept_s"]
    again = w.ask(8, job_id=w.job("big"), place=place)
    w.clock["now"] += 60
    assert not w.runs(w.ask(1)) and not w.core.queue()[0]["held_back"] and w.line()[0] == again


def test_a_job_bigger_than_the_rule_never_holds_up_others(ruled):
    w = ruled        # noqa: F811
    big = w.ask(9)
    for _ in range(3):
        assert w.runs(w.ask(1))
        w.clock["now"] += when.RULE_PATIENCE_S
    assert "it waits until that is over" in w.row(big)["reason"] and w.core.queue()[0]["held_back"]


def test_the_patience_under_a_rule_begins_with_the_first_that_passes_and_survives_a_new_start(ruled):
    w = ruled        # noqa: F811
    w.ask(4)
    big = w.ask(8)
    w.clock["now"] += 10 * when.RULE_PATIENCE_S
    w.core.schedule()
    assert not w.row(big)["passed"] and w.runs(w.ask(1))
    w.clock["now"] += when.RULE_PATIENCE_S - 5
    assert w.runs(w.ask(1))
    w.clock["now"] += 5
    other = Core(w.core.db)                 # (a coordinator that has just started)
    other.mac, other.situation = w.core.mac, w.core.situation
    w.core = other
    assert w.core.check_lease({"cpu_cores": 1, "ram_gb": 1})["reason"] == "1 lease(s) are already waiting ahead of it"
    last = w.ask(1)
    assert not w.runs(last) and w.row(big)["reason"].startswith("waiting for CPU cores (6 of 8 asked for")
    always(w)
    assert w.runs(big) and w.runs(last)
