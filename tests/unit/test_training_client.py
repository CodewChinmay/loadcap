"""The training client (loadcap/client.py): which checkpoints it keeps and which it goes on from."""
import itertools
import json
import os
import sys
import time

import pytest

from loadcap import client


@pytest.fixture
def training(tmp_path, monkeypatch):
    """A training in one folder. Each call is the command entered once more."""
    for k in [k for k in os.environ if k.startswith("LOADCAP_")]:
        monkeypatch.delenv(k)
    clock = itertools.count(time.time())        # (a second later each time: no two saves at once on a fast machine)
    monkeypatch.setattr(client, "_now", lambda: next(clock))
    started = []

    def start(**kw):
        ctl = client.Controller(**dict({"label": "demo", "checkpoint_dir": str(tmp_path / "ckpt"), "offline": True}, **kw))
        started.append(ctl)
        return ctl
    yield start
    for ctl in started:
        ctl._stop.set()
        ctl._restore_sigterm()


def train(ctl, state, epochs, metric=None):
    for _ in range(epochs):
        for _ in range(10):
            ctl.step(state)
        ctl.epoch_end(state, metric=metric)


def names(ctl):
    return [os.path.basename(p) for p in ctl.checkpoints()]


def best_step(ctl):
    with open(os.path.join(ctl.dir, "best.pt.json")) as f:
        return json.load(f)["step"]


def test_a_validation_value_that_is_no_number_is_never_the_best(training):
    ctl, state = training(), {"step": 0}
    train(ctl, state, 1, metric=float("nan"))
    assert ctl.best is None
    train(ctl, state, 1, metric=0.5)
    assert best_step(ctl) == 20
    train(ctl, state, 1, metric=float("nan"))
    assert (ctl.best, best_step(ctl)) == (0.5, 20)


def test_a_best_that_is_no_number_in_an_older_checkpoint_is_replaced(training):
    ctl, state = training(), {"step": 0}
    ctl.best = float("nan")
    train(ctl, state, 1)
    again, state = training(), {"step": 0}
    assert again.restore(state)
    train(again, state, 1, metric=0.5)
    assert (again.best, best_step(again)) == (0.5, 20)


def test_a_training_from_the_start_in_the_same_folder_keeps_its_own_checkpoints(training):
    first, state = training(), {"step": 0}
    train(first, state, 4)
    first.finish(state)
    second, state = training(), {"step": 0, "of": "second"}         # (restore() isn't called)
    train(second, state, 1)
    assert "ckpt-10.pt" in names(second)
    train(second, state, 1)
    assert names(second) == ["ckpt-30.pt", "ckpt-40.pt", "ckpt-10.pt", "ckpt-20.pt"]     # (the first one's aren't lost either)
    third, state = training(), {"step": 0}                          # the second one crashed
    assert third.restore(state)
    assert (state["step"], state["of"]) == (20, "second")
    train(third, state, 3)
    assert names(third) == ["ckpt-40.pt", "ckpt-50.pt"]


def test_checkpoints_that_do_not_say_when_they_were_saved_are_ordered_by_step(training):
    ctl, state = training(keep=3), {"step": 0}
    train(ctl, state, 3)
    for p in ctl.checkpoints()[:2]:         # (an older client.py wrote them)
        with open(p + ".json") as f:
            sc = json.load(f)
        sc.pop("saved_at", None)
        with open(p + ".json", "w") as f:
            json.dump(sc, f)
    assert names(ctl) == ["ckpt-10.pt", "ckpt-20.pt", "ckpt-30.pt"]


def test_a_checkpoint_whose_process_was_killed_before_its_sidecar_is_the_newest(training):
    ctl, state = training(), {"step": 0}
    train(ctl, state, 2)
    last = ctl.checkpoints()[-1]
    os.unlink(last + ".json")
    os.utime(last, (client._now(),) * 2)
    again, state = training(), {"step": 0}
    assert again.restore(state) and state["step"] == 20


@pytest.fixture
def under_run(monkeypatch):
    """The next training starts in a new `loadcap run`, which opened a session for itself unless `chosen` names one."""
    def run(job, chosen=None):
        monkeypatch.setenv("LOADCAP_JOB_ID", job)
        monkeypatch.setenv("LOADCAP_SESSION_ID", chosen or "s_of_" + job)
        monkeypatch.setenv("LOADCAP_RUN", "%d:%s" % (os.getppid(), "" if chosen else "s_of_" + job))
    return run


def owned_by(ctl, **fields):
    path = os.path.join(ctl.dir, client.OWNER_FILE)
    with open(path) as f:
        owner = json.load(f)
    with open(path, "w") as f:
        json.dump(dict(owner, **fields), f)


def test_the_same_loadcap_run_again_after_a_crash_goes_on_from_the_last_checkpoint(training, under_run):
    under_run("j_1")
    first, state = training(), {"step": 0}
    train(first, state, 2)
    under_run("j_2")
    again, state = training(), {"step": 0}
    assert again.restore(state) and state["step"] == 20
    assert again.job_id == "j_2"


def test_the_same_loadcap_run_again_after_a_stop_goes_on_from_the_last_checkpoint(training, under_run):
    under_run("j_1", chosen="s_agent")
    first, state = training(), {"step": 0}
    train(first, state, 2)
    with pytest.raises(SystemExit):
        first._exit("SIGTERM: saved and stopped")
    under_run("j_2", chosen="s_agent")
    again, state = training(), {"step": 0}
    assert again.restore(state) and state["step"] == 20


@pytest.mark.parametrize("job, goes", [
    ({"state": "paused", "exited": 1}, True), ({"state": "needs_relaunch", "exited": 1}, True),
    ({"state": "paused", "exited": 0}, False), ({"state": "running", "exited": 0}, False)])     # (its script does something else now)
def test_the_same_loadcap_run_again_removes_the_stopped_entry_that_it_goes_on_from(training, under_run, monkeypatch, job, goes):
    """Resume on that entry, or Resume all, began the finished training again from step 0."""
    asked = []

    def http(method, url, body=None, **_):
        asked.append((method, url.split("/jobs/")[-1]))
        return dict(job) if asked[-1] == ("GET", "j_1") else {"desired": "running"}
    monkeypatch.setattr(client, "_http", http)
    under_run("j_1")
    training(offline=False, url="http://127.0.0.1:1")._stop.set()
    under_run("j_2")
    training(offline=False, url="http://127.0.0.1:1")._stop.set()
    assert [x for x in asked if x[1].endswith("/cancel")] == [("POST", "j_1/cancel")] * goes


def test_a_pause_before_training_names_no_step(training, capsys, monkeypatch):
    """Its checkpoints are read after the pause: "at step 0" looked as if they were lost."""
    ctl, state = training(), {"step": 0}
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    monkeypatch.setattr(ctl, "_poll_control", lambda: ctl.control)
    ctl._wait_paused("user", True)
    assert capsys.readouterr().err == "[loadcap] paused (user) before training; waiting for resume\n[loadcap] resumed\n"
    train(ctl, state, 1)
    ctl._wait_paused("user", True)
    assert "paused (user) at step 10; waiting" in capsys.readouterr().err


def test_a_second_loadcap_run_is_refused_while_the_first_one_trains(training, under_run):
    under_run("j_1")
    first = training()
    owned_by(first, pid=os.getppid(), started=client._proc_start(os.getppid()))
    under_run("j_2")
    with pytest.raises(RuntimeError, match="in use by another run"):
        training()
    assert training(allow_foreign=True).run_id != first.run_id


def test_a_loadcap_run_after_a_finished_training_or_of_another_session_is_a_new_one(training, under_run):
    under_run("j_1")
    first, state = training(), {"step": 0}
    train(first, state, 2)
    first.finish(state)
    under_run("j_2")
    second, state = training(), {"step": 0}
    assert not second.restore(state)
    train(second, state, 1)
    owned_by(second, updated_at=0)
    under_run("j_3", chosen="s_agent")
    assert not training().restore({"step": 0})


def test_the_kept_control_of_the_job_before_is_not_the_new_jobs(training, under_run):
    under_run("j_1")
    first, state = training(), {"step": 0}
    train(first, state, 1)
    first._set_control({"desired": "paused", "reason": "user"})
    under_run("j_2")
    again = training()
    assert again.run_id == first.run_id and again._known_hold() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="Linux has a number for it, not a text")
def test_a_process_is_the_same_one_in_every_language_and_time_zone(monkeypatch):
    """Else a second start of the same training, from an agent say, is not refused: the folder's owner looks like another process."""
    said = set()
    for lang, zone in (("en_GB.UTF-8", "Asia/Tokyo"), ("C", "America/New_York"), ("de_DE.UTF-8", "UTC")):
        monkeypatch.setenv("LC_ALL", lang)
        monkeypatch.setenv("TZ", zone)
        said.add(client._proc_start(os.getpid()))
    assert len(said) == 1 and said != {""}


def test_a_training_that_an_older_client_started_is_still_alive(training, monkeypatch):
    """After an upgrade while it trains: 0.5.0 wrote when it started in the language and time zone of its terminal."""
    monkeypatch.setenv("LC_ALL", "en_GB.UTF-8")
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    first, ppid = training(), os.getppid()
    owned_by(first, pid=ppid, started=client._proc_start(ppid, fixed=False))
    with pytest.raises(RuntimeError, match="already being written to"):
        training()
    owned_by(first, pid=ppid, started="Thu  1 Jan 00:00:00 1970")       # (the number belongs to another program now)
    assert training().run_id == first.run_id
