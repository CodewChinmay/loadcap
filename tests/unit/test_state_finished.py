"""GET /state lists the newest finished jobs only, and says how many it leaves out."""
from loadcap.core import Core, snapshot
from loadcap.core.snapshot import MOST_FINISHED
from loadcap.db import DB


def test_the_state_has_all_open_jobs_and_the_newest_finished_ones(tmp_path):
    c = Core(DB(str(tmp_path / "s.db")))
    sid = c.register_session({"name": "s"})["session_id"]

    def job(label):
        return c.create_job({"session_id": sid, "backend": "mac", "label": label})["job_id"]
    assert c.build_state()["jobs_left_out"] == 0
    running, holds = job("running"), job("finished, but holds a lease")
    c.request_lease({"session_id": sid, "job_id": holds, "backend": "mac", "cpu_cores": 1, "ram_gb": 0.1})
    done = [job("j%d" % i) for i in range(MOST_FINISHED + 5)]
    at = c.job(done[0])["created_at"]
    c.db.update("jobs", "id", holds, {"state": "finished", "ended_at": at - 100})
    for i, jid in enumerate(done):          # (the first one created is the last to end)
        c.db.update("jobs", "id", jid, {"state": "finished", "ended_at": at - i / 100.0})
    st = c.build_state()
    assert {j["id"] for j in st["jobs"]} == {running, holds} | set(done[:MOST_FINISHED])
    assert st["jobs_left_out"] == 5
    full = c.build_state(all_jobs=True)
    assert len(full["jobs"]) == MOST_FINISHED + 7 and full["jobs_left_out"] == 0
    assert len(c.public_snapshot()["jobs"]) == MOST_FINISHED + 7, "the public page has the whole week, as before"


def test_a_tab_keeps_its_newest_finished_job(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot, "MOST_FINISHED", 2)
    c = Core(DB(str(tmp_path / "s.db")))
    sid = c.register_session({"name": "s"})["session_id"]
    kept, deleted = [c.create_tab({"session_id": sid, "title": t})["tab_id"] for t in ("kept", "deleted")]
    ids = {}
    for i, (label, tab) in enumerate((("older", kept), ("newest", kept), ("gone", deleted), ("a", None), ("b", None))):
        ids[label] = c.create_job({"session_id": sid, "tab_id": tab, "backend": "mac", "label": label})["job_id"]
        c.db.update("jobs", "id", ids[label], {"state": "finished", "ended_at": c.job(ids[label])["created_at"] + i})
    c.db.x("DELETE FROM tabs WHERE id=?", (deleted,))
    st = c.build_state()
    assert {j["label"] for j in st["jobs"]} == {"newest", "a", "b"} and st["jobs_left_out"] == 2
