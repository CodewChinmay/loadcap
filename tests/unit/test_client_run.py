"""The training client (loadcap/client.py) in the command of a `loadcap run`: real processes on an isolated coordinator."""
import json
import os
import shlex
import sys
import time
import types

import pytest

from loadcap import client
from instance import Instance
from test_run_endings import Real


# trains two steps, or crashes after the first save; `gate`: a file it waits for once its training is over
TRAIN = """
import os, sys, time
from loadcap import client as lc
folder, crash, gate = sys.argv[1:4]
ctl = lc.init(label="t", checkpoint_dir=folder)
state = {"step": 0}
print("from", ctl.restore(state) and ctl.step_n, flush=True)
ctl.step(state)
ctl.save(state)
if crash == "crash":
    os._exit(3)
ctl.finish(state)
end = time.time() + 120
while gate and not os.path.exists(gate) and time.time() < end:
    time.sleep(0.1)
"""


@pytest.fixture
def real():
    with Instance() as inst:
        r = Real(inst)
        yield r
        r.close()


@pytest.fixture
def train(tmp_path):
    script = tmp_path / "train.py"
    script.write_text(TRAIN)
    return lambda folder, crash="", gate="": [sys.executable, str(script), str(tmp_path / folder), crash, str(gate)]


def test_finish_ends_the_training_and_not_the_command(real, train, tmp_path):
    """What the command does afterwards (an evaluation, the next training) still has its cores and its slot."""
    first, second = tmp_path / "first", tmp_path / "second"
    p = real.run("sweep", "sh", "-c", shlex.join(train("one", gate=first)) + " && " + shlex.join(train("two", gate=second)))
    for folder, gate in (("one", first), ("two", second)):
        owner = tmp_path / folder / ".loadcap_owner.json"
        real.until(lambda: owner.exists() and json.loads(owner.read_text())["released"])        # finish() is through
        j = real.job("sweep")
        assert (j["state"], j["desired"], j["step"]) == ("running", "running", 1)
        assert [(l["job_id"], l["status"]) for l in real.ask("GET", "/leases")] == [(j["id"], "granted")]
        assert j["can_stop_after_save"] is False        # (nothing saves any more)
        gate.write_text("")
    assert p.wait(30) == 0
    j = real.job("sweep")
    assert (j["state"], j["end_reason"]) == ("finished", "done") and real.ask("GET", "/leases") == []


def test_a_run_that_is_still_written_to_is_not_taken_over(tmp_path, monkeypatch):
    monkeypatch.setenv("LOADCAP_JOB_ID", "j_first")
    first = client.Controller(label="t", checkpoint_dir=str(tmp_path), offline=True)
    first._stop.set()
    owner = tmp_path / ".loadcap_owner.json"
    o = json.loads(owner.read_text())
    ppid = os.getppid()
    owner.write_text(json.dumps(dict(o, pid=ppid, started=client._proc_start(ppid))))       # (another live process)
    monkeypatch.setenv("LOADCAP_JOB_ID", "j_second")
    with pytest.raises(RuntimeError, match="in use by another run"):
        client.Controller(label="t", checkpoint_dir=str(tmp_path), offline=True)


def test_a_start_while_loadcap_is_not_running(tmp_path, monkeypatch, capsys):
    """After a finish() there is no pause to miss: it trains at once. An interrupted one waits, and says what to do."""
    waited = []
    monkeypatch.setattr(client, "time", types.SimpleNamespace(**dict(vars(time), sleep=waited.append)))
    monkeypatch.setattr(client.Controller, "_hold_at_start", lambda self: None)
    if os.name == "nt":         # (it says only after 2 s that nobody listens, and there are 14 requests)
        def refused(*_a, **_k):
            raise ConnectionRefusedError()
        monkeypatch.setattr(client, "_http", refused)

    def start():
        c = client.Controller(label="t", checkpoint_dir=str(tmp_path), url="http://127.0.0.1:9")
        c._stop.set()
        return c
    c = start()
    c.job_id = "j_1"
    c.finish()
    waited.clear()
    capsys.readouterr()
    c = start()
    assert c.job_id == "j_1" and not waited and not c._should_pause()
    assert "training continues" in capsys.readouterr().err
    c = start()                             # (the one before did not finish)
    said = capsys.readouterr().err
    assert sum(waited) == client.CONTROL_RETRY_S and c._should_pause() and "training continues" not in said
    assert "trying for 2 min" in said and said.count("`loadcap start`, or train without it: LOADCAP_OFFLINE=1") == 2
