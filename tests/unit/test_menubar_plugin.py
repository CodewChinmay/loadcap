"""The menu bar plugin (packaging/integrations/menubar), with a made-up curl, loadcap and osascript in front of it."""
import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PLUGIN = os.path.join(ROOT, "packaging", "integrations", "menubar", "loadcap.10s.sh")
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("jq") or not shutil.which("bash"), reason="needs bash and jq")
IDLE = {"running": 0, "paused": 0, "waiting": [], "cores": [0.0, 18], "ram_gb": [0.0, 56.0]}


def job(jid, label, state, position=None, reason=None, **more):
    return dict({"id": jid, "label": label, "state": state, "position": position, "reason": reason}, **more)


@pytest.fixture
def plugin(tmp_path):
    def run(*args, line=None, status=None, fails=False, **env):
        """line None: nobody answers. -> (exit code, lines printed, what loadcap was called with)"""
        for name, text in (("line", line), ("status", status)):
            (tmp_path / name).write_text(json.dumps(text) if text is not None else "")
        (tmp_path / "calls").write_text("")
        for name, body in (("curl", 'test -s "$D/line" && cat "$D/line"'), ("osascript", 'for a; do last=$a; done; echo "NOTE $last"'),
                           ("loadcap", 'echo "$LOADCAP_PORT $*" >> "$D/calls"\n[ "$1" = status ] && exec cat "$D/status"\n'
                                       'echo "something"; echo "Undo: loadcap limits --cpu 4"; exit %d' % fails)):
            (tmp_path / name).write_text("#!/bin/sh\n%s\n" % body)
            os.chmod(str(tmp_path / name), 0o755)
        done = subprocess.run([PLUGIN] + list(args), stdout=subprocess.PIPE, universal_newlines=True, encoding="utf-8", timeout=60,
                              env=dict({"D": str(tmp_path), "HOME": str(tmp_path), "PATH": "%s:%s" % (tmp_path, os.environ["PATH"]),
                                        "LOADCAP_PORT": "54321"}, **env))
        return done.returncode, done.stdout.splitlines(), (tmp_path / "calls").read_text().splitlines()
    return run


def test_jobs_with_their_clicks(plugin):
    code, out, _ = plugin(
        line=dict(IDLE, running=1, paused=1, waiting=[{"position": 1, "cwd": "/w"}], cores=[5.0, 9], ram_gb=[2.5, 32.0]),
        status={"snapshot_status": "fresh", "jobs": [
            job("j_c", "cargo build", "queued", 1, "waiting for CPU cores"),
            job("j_a", "ui tests", "running", asked={"cpu_cores": 3.0, "ram_gb": 1.5}),
            job("j_b", "next build", "paused", reason="user")]})
    assert code == 0 and out[0] == "▶ 1 +1 ‖ 1"
    assert out[2:4] == ["1 running, 1 waiting, 1 paused", "Asked for: 5 of 9 cores, 2.5 of 32 GB"]
    titles = [x.split(" | ")[0] for x in out]
    assert titles[5:7] == ["▶ ui tests, 3 cores, 1.5 GB", "--Pause"] and titles[9:11] == ["‖ next build (paused)", "--Resume"]
    assert titles[14:16] == ["1. cargo build", "--waiting for CPU cores"]
    assert 'shell="%s" param1=54321 terminal=false refresh=true param2=pause param3=j_a' % PLUGIN in out[6]


def test_a_label_cannot_add_a_command_to_the_menu(plugin):
    _, out, _ = plugin(line=dict(IDLE, running=1), status={"snapshot_status": "fresh", "jobs": [
        job("j_a", "cat x | shell=/bin/evil\n--more | href=http://x", "running", reason="a | shell=/bin/evil")]})
    lines = [x for x in out if "evil" in x or "more" in x]
    assert len(lines) == 2 and all("shell=" not in x.split("|", 1)[1] and "href=" not in x.split("|", 1)[1] for x in lines)


def test_xbar_gets_no_parameter_that_only_swiftbar_has(plugin):
    """xbar shows an error instead of the menu for a parameter it doesn't know. SwiftBar would turn :bolt: in a label into a symbol."""
    queue = {"line": dict(IDLE, running=1), "status": {"snapshot_status": "fresh", "jobs": [job("j_a", "test :bolt:", "running")]}}
    label = [next(x for x in plugin(**dict(queue, **env))[1] if "bolt" in x) for env in ({}, {"SWIFTBAR": "1"})]
    assert label == ["▶ test :bolt: | emojize=false ansi=false length=70", "▶ test :bolt: | emojize=false ansi=false length=70 symbolize=false"]


def test_an_idle_queue_costs_no_start_of_loadcap(plugin):
    _, out, calls = plugin(line=IDLE)
    assert out[0] == "▷" and calls == []


@pytest.mark.parametrize("line, status, first", [(None, None, "▷ off"), ({"detail": "Not Found"}, None, "▷ ?"),
                                                 (dict(IDLE, running=1), {"snapshot_status": "unavailable"}, "▷ ?")])
def test_no_answer_is_not_shown_as_an_empty_queue(plugin, line, status, first):
    code, out, _ = plugin(line=line, status=status)
    assert code == 0 and out[0] == first


def test_a_click(plugin):
    assert plugin("54321", "pause", "j_a") == (0, [], ["54321 pause j_a"])
    assert plugin("54321", "limits", "50%") == (0, ["NOTE Undo: loadcap limits --cpu 4"], ["54321 limits 50%"])
    code, out, _ = plugin("54321", "pause", "j_a", fails=True)
    assert code == 1 and out[0] == "NOTE something"
