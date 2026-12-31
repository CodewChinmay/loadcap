"""The dashboard's History gets the finished jobs that GET /state leaves out (web/src/older.js), from a real core's GET /jobs."""
import pytest

from loadcap.core import Core, snapshot
from loadcap.db import DB

from test_dashboard_limits import js, pytestmark  # noqa: F401  (skipped without node)


@pytest.fixture
def history(tmp_path, monkeypatch):
    """(core, ids of the finished jobs, newest first): the state has the newest three, an old one of a tab and an old one with a lease."""
    monkeypatch.setattr(snapshot, "MOST_FINISHED", 3)
    c = Core(DB(str(tmp_path / "h.db")))
    sid = c.register_session({"name": "s"})["session_id"]
    tab = c.create_tab({"session_id": sid, "title": "t"})["tab_id"]
    ids = [c.create_job({"session_id": sid, "backend": "mac", "label": "j%d" % i, "tab_id": tab if i == 6 else None})["job_id"] for i in range(10)]
    c.request_lease({"session_id": sid, "job_id": ids[8], "backend": "mac", "cpu_cores": 1, "ram_gb": 0.1})
    at = c.job(ids[0])["created_at"]
    for i, jid in enumerate(ids):
        c.db.update("jobs", "id", jid, {"state": "finished", "ended_at": at - 10 * i})
    return c, ids


def test_older_jobs_begin_where_the_state_ends(history):
    c, ids = history
    st = c.build_state()
    sent = {j["id"] for j in st["jobs"]}
    assert sent == set(ids[:3]) | {ids[6], ids[8]} and st["jobs_left_out"] == 5
    rows = c.jobs_page("finished", js("L.sentUntil($0)", st, module="older.js"), 200)
    assert [j["id"] for j in rows] == ids[3:], "nothing between the newest ones and the single older ones is missing"


def test_reading_goes_on_until_there_is_something_new(history):
    c, ids = history
    rows, now = c.jobs_page("finished", None, 200), c.job(ids[0])["created_at"]
    # 200 known jobs before them: a whole page without news, then the last one
    known = [dict(rows[0], id="k%d" % i, ended_at=now + 300 - i) for i in range(200)]
    read = "(async () => { const asked = []; const r = await L.readOlder(async (b) => { asked.push(b); return $0.filter((j) => L.endOf(j) < b).slice(0, 200); }, " \
           "$1, new Set($2), $3); return { ids: r.rows.map((j) => j.id), before: r.before, asked: asked.length }; })()"
    got = js(read, known + rows, now + 1000, [k["id"] for k in known] + ids[:3], now + 400, module="older.js")
    assert got == {"ids": ids[3:], "before": None, "asked": 2}
    week = js(read, rows, now + 1, [], now + 8 * 86400, module="older.js")
    assert week["ids"] == [], "History has the last 7 days only"
    assert js("L.readOlder(async () => null, 1, new Set(), 1)", module="older.js") is None


def test_reading_ties_across_the_state_and_two_pages():
    read = """(async () => {
      const jobs = Array.from({length: 401}, (_, i) => ({id: String(i), state: 'finished', updated_at: 10.25}));
      const state = {jobs: jobs.slice(0, 200)};
      const known = new Set(state.jobs.map(j => j.id));
      const get = async (time, id) => jobs.filter(j => j.updated_at < time ||
        (j.updated_at === time && Number(j.id) > Number(id))).slice(0, L.PAGE_MAX);
      const first = await L.readOlder(get, L.sentUntil(state), known, 11);
      const last = await L.readOlder(get, first.before, known, 11);
      return [first.rows.map(j => j.id), last.rows.map(j => j.id), last.before];
    })()"""
    assert js(read, module="older.js") == [[str(i) for i in range(200, 400)], ["400"], None]


def test_a_repeated_page_stops_the_read():
    read = """(async () => {
      const page = Array.from({length: L.PAGE_MAX}, (_, i) => ({id: String(i), updated_at: 10}));
      let calls = 0;
      const result = await L.readOlder(async () => ++calls <= 2 ? page : [], 11, new Set(page.map(j => j.id)), 12);
      return [calls, result];
    })()"""
    assert js(read, module="older.js") == [2, None]
