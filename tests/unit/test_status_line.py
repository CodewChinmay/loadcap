"""`loadcap status --line`: the line, that it never fails, never starts anything and loads next to nothing."""
import json
import os
import socket
import subprocess
import sys
import threading

import pytest

from loadcap import cli, limits_cmd, status_line
from loadcap.core import Core
from loadcap.db import DB

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
IDLE = {"running": 0, "paused": 0, "waiting": [], "cores": [0, 18], "ram_gb": [0, 56]}


@pytest.fixture
def answers(monkeypatch):
    """A made-up coordinator: answers(bytes) sends them to whoever asks next; answers(None) says nothing."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    monkeypatch.setenv("LOADCAP_PORT", str(s.getsockname()[1]))
    monkeypatch.setattr(status_line, "WAIT_S", 20.0)        # (this machine may be busy)
    asked, over = [], threading.Event()

    def serve(reply):
        c, _ = s.accept()
        asked.append(c.recv(1000))
        if reply is None:
            over.wait(20)
        else:
            c.sendall(reply)
        c.close()

    def start(reply):
        threading.Thread(target=serve, args=(reply,), daemon=True).start()
        return asked
    yield start
    over.set()
    s.close()


def http(doc, status="200 OK"):
    return ("HTTP/1.1 %s\r\nconnection: close\r\n\r\n%s" % (status, doc if isinstance(doc, str) else json.dumps(doc))).encode()


def test_the_line():
    assert status_line.words(IDLE) == "loadcap idle"
    d = dict(IDLE, running=2, waiting=[{"position": 1, "cwd": None}], cores=[10.0, 18], ram_gb=[24.0, 56.0])
    assert status_line.words(d) == "loadcap 2 running, 1 waiting \u00b7 10/18 cores \u00b7 24/56 GB"
    assert status_line.words(dict(IDLE, paused=1, cores=[2.5, 4])) == "loadcap 1 paused \u00b7 2.5/4 cores \u00b7 0/56 GB"


def test_a_512_mb_reservation_and_limit_do_not_read_as_zero():
    d = dict(IDLE, paused=1, waiting=[{"position": 1, "cwd": None}], cores=[1, 1], ram_gb=[0.5, 0.5])
    assert status_line.words(d) == "loadcap 1 waiting, 1 paused \u00b7 1/1 cores \u00b7 0.5/0.5 GB"


@pytest.mark.parametrize("mb, shown", [([32], "0.03125"), ([768], "0.75"), ([256, 512], "0.75")])
def test_the_line_counts_only_granted_local_memory_before_rounding(tmp_path, mb, shown):
    c = Core(DB(str(tmp_path / "w.db")))
    c.mac = dict(c.mac, cores=8, ram_total_gb=64.0, ram_available_gb=60.0)
    cap = sum(mb) / 1024
    c.update_settings({"max_ram_gb": cap})
    sid = c.register_session({"name": "a"})["session_id"]

    def ask(size, backend="mac"):
        return c.request_lease({"session_id": sid, "backend": backend, "cpu_cores": 1, "ram_gb": size / 1024})

    c.release_lease(ask(16)["lease_id"])
    for size in mb:
        assert ask(size)["status"] == "granted"
    assert ask(16)["status"] == "queued"
    assert ask(16, "colab")["status"] == "granted"
    d = c.line_view()
    assert status_line.words(d).endswith("%s/%s GB" % (shown, shown))
    assert d["ram_gb"] == [cap, cap]
    assert limits_cmd.memory(c.build_state())["asked"] == round(cap, 1)


def test_a_one_mb_cap_cut_stays_visible_while_a_paused_job_holds_memory():
    d = dict(IDLE, running=1, paused=2, cores=[2, 8], ram_gb=[128 + 22 / 1024, 128 + 21 / 1024])
    asked, cap = status_line.words(d).split()[-2].split("/")
    assert float(asked) > float(cap)


def test_it_says_when_this_project_waits(tmp_path, monkeypatch):
    for d in ("shop/.git", "shop/web", "shop/api", "other/.git"):   # (tmp_path may itself be in a checkout)
        (tmp_path / d).mkdir(parents=True)
    waiting = [{"position": n, "cwd": str(tmp_path / d)} for n, d in ((1, "other"), (3, "shop/api"), (2, "shop/web"))]
    line = lambda: status_line.words(dict(IDLE, waiting=waiting)).split(" \u00b7")[0]     # noqa: E731
    monkeypatch.chdir(tmp_path / "shop" / "api")
    assert line() == "loadcap 3 waiting (this project: 2nd)"
    monkeypatch.chdir(tmp_path / "other")
    assert line() == "loadcap 3 waiting (this project: 1st)"
    assert "(this project: 2nd)" in status_line.words(dict(IDLE, waiting=waiting), str(tmp_path / "shop"))     # (for Codex's footer)
    monkeypatch.chdir(tmp_path)             # (a folder with projects in it is none of them)
    assert line() == "loadcap 3 waiting"
    # a worktree belongs to its repository; a submodule is a project of its own
    for d, points_to in (("wt", tmp_path.as_posix() + "/shop/.git/worktrees/wt"), ("near", "../shop/.git/worktrees/near"),
                         ("shop/sub", "../.git/modules/sub")):
        (tmp_path / d).mkdir()
        (tmp_path / d / ".git").write_text("gitdir: %s\n" % points_to)
    for d, place in (("wt", " (this project: 2nd)"), ("near", " (this project: 2nd)"), ("shop/sub", "")):
        monkeypatch.chdir(tmp_path / d)
        assert line() == "loadcap 3 waiting" + place
    waiting[:] = [{"position": 1, "cwd": str(tmp_path / "wt")}]
    monkeypatch.chdir(tmp_path / "shop")
    assert line() == "loadcap 1 waiting (this project: 1st)"
    assert [status_line._nth(n) for n in (3, 4, 11, 12, 21, 112)] == ["3rd", "4th", "11th", "12th", "21st", "112th"]


def test_a_folder_outside_git_is_its_own_project(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "exists", lambda path: False)
    assert status_line._project(str(tmp_path)) == os.path.realpath(tmp_path)


def test_whatever_happens_is_a_word(answers, monkeypatch):
    asked = answers(http(dict(IDLE, running=1)))
    assert status_line.line().startswith("loadcap 1 running")
    assert asked[0].startswith(b"GET /line HTTP/1.0\r\nHost: 127.0.0.1:")
    answers(http('{"detail":"Not Found"}', "404 Not Found"))        # an older coordinator
    assert status_line.line() == "loadcap needs a restart"
    answers(http("<h1>Not Found</h1>", "404 File not found"))       # another program on the port
    assert status_line.line() == "loadcap off"
    answers(http('{"error":"internal error"}', "500 Internal Server Error"))       # 0.5.0, after `brew upgrade` has removed its folder
    assert status_line.line() == "loadcap needs a restart"
    for bad in (http("[]"), http("{"), b"", b"SSH-2.0\r\n", http({"running": 1}), http("no", "403 Forbidden")):
        answers(bad)
        assert status_line.line() == "loadcap doesn't answer"
    monkeypatch.setattr(status_line, "WAIT_S", 0.05)
    answers(None)
    assert status_line.line() == "loadcap doesn't answer"
    for url in ("https://example.invalid", "http://127.0.0.1:x", "nonsense"):
        monkeypatch.setenv("LOADCAP_URL", url)
        assert status_line.line() == "loadcap doesn't answer"


def test_on_windows_a_port_where_nobody_listens_is_not_refused_in_time(monkeypatch):
    def late(address, timeout):
        raise socket.timeout("timed out")
    monkeypatch.setattr(status_line.socket, "create_connection", late)
    for windows, url, want in ((True, "http://127.0.0.1:9", "loadcap off"), (True, "http://localhost:9", "loadcap off"),
                               (True, "http://10.0.0.1:9", "loadcap doesn't answer"), (False, "http://127.0.0.1:9", "loadcap doesn't answer")):
        monkeypatch.setattr(status_line, "WINDOWS", windows)
        monkeypatch.setenv("LOADCAP_URL", url)
        assert status_line.line() == want


def _closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return str(s.getsockname()[1])


def test_when_it_is_off_it_says_so_starts_nothing_and_loads_little(tmp_path):
    env = dict(os.environ, LOADCAP_PORT=_closed_port(), LOADCAP_HOME=str(tmp_path / "h"), PYTHONPATH=ROOT)
    code = ("import sys, runpy, atexit; sys.argv = ['loadcap', 'status', '--line']\n"
            "atexit.register(lambda: print(sorted(m for m in sys.modules if m.startswith('loadcap') or m in "
            "('argparse', 'urllib.request', 'http.client', 'psutil', 'subprocess')), file=sys.stderr))\n"
            "runpy.run_module('loadcap', run_name='__main__')")
    p = subprocess.run([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert (p.returncode, p.stdout.decode().strip()) == (0, "loadcap off")
    loaded = p.stderr.decode()
    assert "loadcap.status_line" in loaded
    for m in ("loadcap.cli", "loadcap.service", "argparse", "urllib.request", "http.client", "psutil", "subprocess"):
        assert "'%s'" % m not in loaded
    assert not (tmp_path / "h").exists()


def test_the_other_ways_in(monkeypatch, capsys):
    """An installation from before has a command that starts cli.main; and only one of --json and --line."""
    monkeypatch.setattr(status_line, "line", lambda: "loadcap idle")
    with pytest.raises(SystemExit) as e:
        cli.main(["status", "--line"])
    assert e.value.code == 0 and capsys.readouterr().out == "loadcap idle\n"
    with pytest.raises(SystemExit) as e:
        cli.main(["status", "--line", "--json"])
    assert e.value.code == 2


@pytest.mark.skipif(os.name == "nt", reason="a pipe that is closed first is made with sh")
def test_a_reader_that_has_gone_and_a_plain_locale(tmp_path, answers):
    env = dict(os.environ, PYTHONPATH=ROOT, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
    answers(http(dict(IDLE, running=1)))
    patient = "import sys; from loadcap import status_line as s; s.WAIT_S = 20.0; sys.exit(s.main())"
    p = subprocess.run([sys.executable, "-c", patient], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert (p.returncode, p.stdout.decode("utf-8"), p.stderr) == (0, "loadcap 1 running \u00b7 0/18 cores \u00b7 0/56 GB\n", b"")
    r, w = os.pipe()
    os.close(r)
    try:
        p = subprocess.run([sys.executable, "-m", "loadcap", "status", "--line"], env=dict(env, LOADCAP_PORT=_closed_port()),
                           stdout=w, stderr=subprocess.PIPE, timeout=60)
    finally:
        os.close(w)
    assert (p.returncode, p.stderr) == (0, b"")


def test_the_coordinator_counts_as_status_and_limits_do(tmp_path):
    c = Core(DB(str(tmp_path / "w.db")))
    c.mac = dict(c.mac, cores=8, ram_total_gb=64.0, ram_available_gb=60.0)
    assert c.line_view()["running"] == 0
    c.update_settings({"max_cpu_cores": 6})
    sid = c.register_session({"name": "a"})["session_id"]
    one, two, three = (os.path.abspath("/w/" + d) for d in ("one", "two", "three"))
    for cwd in (one, two, three):
        jid = c.create_job({"session_id": sid, "label": "build", "cwd": cwd})["job_id"]
        c.request_lease({"session_id": sid, "backend": "mac", "cpu_cores": 4, "ram_gb": 5, "job_id": jid})
        last = jid
    d, st = c.line_view(), c.build_state()
    assert (d["running"], d["paused"], d["waiting"]) == (1, 0, [{"position": 1, "cwd": two}, {"position": 2, "cwd": three}])
    # (what runs first, then the queue in its order, as in `loadcap status`)
    assert [(j[0]["cwd"], j[1], j[2]) for j in cli._active_jobs(st)] == [(one, "running", None), (two, "queued", 1), (three, "queued", 2)]
    assert d["cores"] == [limits_cmd.cores(st)["asked"], limits_cmd.cores(st)["limit"]] == [4, 6]
    assert d["ram_gb"] == [limits_cmd.memory(st)["asked"], limits_cmd.memory(st)["limit"]]
    c.request_pause(last)           # (paused while it waits: it waits for nobody)
    d = c.line_view()
    assert (d["paused"], [x["position"] for x in d["waiting"]]) == (1, [1])
    assert sorted(j[1] for j in cli._active_jobs(c.build_state())) == ["paused", "queued", "running"]


def test_the_installed_command_takes_the_quick_way():
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
        assert '\nloadcap = "loadcap.__main__:main"\n' in f.read()
