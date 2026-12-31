"""Relaunching a job from its resume_cmd runs a shell command that came in over the unauthenticated local
API, so it is off unless the user turns it on outside that API (LOADCAP_ALLOW_RELAUNCH or config.json)."""
import importlib.util
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from real_runs import gone, until  # noqa: E402


def config_of(home, env_value=None):
    """loadcap/core/config.py once more, as a coordinator that starts with this home reads it. (The one in use stays as it is.
    That a real one does so: the tests with an Instance here and in test_limits_lock.py.)"""
    from loadcap.core import config
    spec = importlib.util.spec_from_file_location("loadcap.core.config_of_a_test", config.__file__)
    read = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as m:
        m.setenv("LOADCAP_HOME", str(home))
        m.setenv("LOADCAP_PORT", "7811")
        m.delenv("LOADCAP_ALLOW_RELAUNCH", raising=False)
        if env_value is not None:
            m.setenv("LOADCAP_ALLOW_RELAUNCH", env_value)
        spec.loader.exec_module(read)
    return read


def _config_in(home, env_value=None, config=None):
    """(ALLOW_RELAUNCH, RELAUNCH_SOURCE) as a fresh coordinator with this home would read them."""
    if config is not None:
        with open(os.path.join(home, "config.json"), "w") as f:
            json.dump(config, f)
    c = config_of(home, env_value)
    return c.ALLOW_RELAUNCH, c.RELAUNCH_SOURCE


def test_relaunch_is_off_on_a_fresh_install(tmp_path):
    assert _config_in(str(tmp_path)) == (False, "default")


@pytest.mark.parametrize("env_value, config, expected", [
    (None, {"allow_relaunch": True}, (True, "config.json")),
    ("1", None, (True, "LOADCAP_ALLOW_RELAUNCH")),
    ("0", {"allow_relaunch": True}, (False, "LOADCAP_ALLOW_RELAUNCH")),     # the environment wins
    (None, {"allow_relaunch": "yes"}, (False, "config.json")),              # only the JSON value true counts
])
def test_only_config_json_or_the_environment_turn_it_on(tmp_path, env_value, config, expected):
    assert _config_in(str(tmp_path), env_value=env_value, config=config) == expected


@pytest.fixture
def core(tmp_path, monkeypatch):
    import loadcap.core as core_mod
    from loadcap.db import DB
    monkeypatch.setattr(core_mod, "ALLOW_RELAUNCH", False)    # (propagates to every core module)
    return core_mod.Core(DB(str(tmp_path / "gate.db")))


def _exited_job(c, cwd, cmd):
    sid = c.register_session({"name": "agent", "cwd": cwd})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "build", "resume_cmd": cmd, "cwd": cwd})["job_id"]
    c.report_state(jid, {"state": "paused", "reason": "user", "exited": True})
    return sid, jid


def test_a_resumed_job_without_a_resume_command_is_no_longer_paused_by_you(core, tmp_path):
    sid = core.register_session({"name": "agent", "cwd": str(tmp_path)})["session_id"]
    jid = core.create_job({"session_id": sid, "backend": "mac", "label": "training", "cwd": str(tmp_path)})["job_id"]
    core.progress(jid, {"step": 5})
    core.request_stop(jid)
    core.report_state(jid, {"state": "paused", "exited": True})
    assert core.job(jid)["reason"] == "user"
    ctl = core.request_resume(jid)
    assert (ctl["state"], ctl["reason"]) == ("needs_relaunch", None)


def test_resume_of_an_exited_job_asks_its_session_instead_of_running_resume_cmd(core, tmp_path):
    import loadcap.core as core_mod
    marker = tmp_path / "ran"
    sid, jid = _exited_job(core, str(tmp_path), "touch %s" % marker)
    ctl = core.request_resume(jid)
    assert ctl["state"] == "needs_relaunch" and ctl["reason"] == core_mod.RELAUNCH_OFF, ctl
    assert core.children == {} and core.groups == {}, "the coordinator started something"
    time.sleep(0.3)
    assert not marker.exists()
    cmds = [json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
            for r in core.db.q("SELECT payload FROM outbox WHERE session_id=? AND kind='command'", (sid,))]
    assert any(c.get("kind") == "relaunch" and c.get("job_id") == jid for c in cmds), cmds
    # the backstop: even a relaunch that was queued somehow is refused
    ok, why = core.launch_mac_job(core.job(jid))
    assert not ok and why == core_mod.RELAUNCH_OFF and not marker.exists()


@pytest.fixture
def again(core, tmp_path, monkeypatch):
    """again(command) -> the id of a `loadcap run` job that had ended and that Resume has started again with it"""
    import loadcap.core as core_mod
    if os.name == "nt":
        pytest.skip("the coordinator starts nothing again there")
    monkeypatch.setattr(core_mod, "ALLOW_RELAUNCH", True)
    monkeypatch.setattr(core, "_relaunch_admit", lambda j: ("go", "", "", False))

    def f(command, max_ram=None):
        _sid, jid = _exited_job(core, str(tmp_path), command)
        core.db.update("jobs", "id", jid, {"waiter_pid": 2 ** 30, "waiter_birth": "x", "max_ram": max_ram})
        core.request_resume(jid)
        return jid
    return f


@pytest.mark.parametrize("command, max_ram, end", [
    ("exit 0", None, ("done", None)), ("exit 3", None, ("failed", None)), ("exit 122", None, ("failed", None)),
    ("exit 122", 2, ("failed", "ended at its memory limit of 2 GB"))])
def test_a_command_that_was_started_again_ends_as_a_first_run_does(core, again, monkeypatch, command, max_ram, end):
    """Not "resuming", nor "needs_relaunch": Resume would run a finished command once more."""
    if max_ram:
        monkeypatch.setattr(core, "relaunch_cmd", lambda j: (command, None))
    jid = again(command, max_ram)
    for child in list(core.children.values()):
        until(lambda: gone(child.pid), "the end of the command")       # (seen from outside: its exit code is still there)
    core.check_jobs()
    j = core.job(jid)
    assert (j["state"], j["exited"], j["end_reason"], j["reason"]) == ("finished", 1) + end


def test_one_that_was_started_again_and_ended_while_loadcap_was_away_is_over(core, again):
    """Nobody can say how it ended. "needs_relaunch" would offer to run it once more."""
    from made_up import coordinator
    jid = again("exec sleep 60")
    child, = core.children.values()
    child.kill()
    child.wait()
    after = coordinator(core.db.path)
    after.on_startup()
    core.db.update("jobs", "id", jid, {"updated_at": time.time() - 61})     # ("resuming" is given a minute)
    after.check_jobs()
    j = after.job(jid)
    assert (j["state"], j["end_reason"], j["reason"]) == ("finished", "unknown", "ended while loadcap was away: check the output")


def test_one_that_the_user_stops_again_stays_paused(core, again):
    jid = again("exec sleep 60")
    child, = core.children.values()
    core.request_stop(jid)
    child.kill()
    until = time.time() + 20
    while core.job(jid)["state"] != "paused" and time.time() < until:
        core.check_jobs()
        time.sleep(0.05)
    assert (core.job(jid)["state"], core.job(jid)["reason"]) == ("paused", "user")


@pytest.mark.parametrize("folder, before, after", [
    ("site-packages", ["ours"], None), ("site-packages", ["ours", "mine"], ["mine"]), ("clone", ["ours", "mine"], ["ours", "mine"])])
def test_a_resumed_job_does_not_get_loadcaps_own_packages(core, tmp_path, monkeypatch, folder, before, after):
    """`loadcap start` has put them into the coordinator's PYTHONPATH. (A clone stays there: its `python -m loadcap` needs it.)"""
    import loadcap.core as core_mod
    from loadcap import service
    at = {"ours": str(tmp_path / folder), "mine": str(tmp_path / "mine")}
    monkeypatch.setattr(core_mod, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(service, "package_parent", lambda: at["ours"])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(at[k] for k in before))
    (tmp_path / "say.py").write_text("import json, os; json.dump(os.environ.get('PYTHONPATH'), open('said', 'w'))")
    _, jid = _exited_job(core, str(tmp_path), '"%s" say.py' % sys.executable)
    monkeypatch.setattr(core_mod, "ALLOW_RELAUNCH", True)
    ok, why = core.launch_mac_job(core.job(jid))
    assert ok, why
    assert core.groups[jid]["child"].wait(60) == 0
    assert json.loads((tmp_path / "said").read_text()) == (os.pathsep.join(at[k] for k in after) if after else None)


def test_settings_api_cannot_turn_relaunch_on(core):
    from loadcap.core import ApiError
    before = dict(core.settings())
    with pytest.raises(ApiError) as e:
        core.update_settings({"allow_relaunch": True})
    assert e.value.status == 403 and "outside the API" in e.value.msg
    with pytest.raises(ApiError):                          # all or nothing: the rest of the patch is not applied
        core.update_settings({"allow_relaunch": True, "cpu_cap_pct": 50})
    assert core.settings() == before and "allow_relaunch" not in core.settings()


def _http(method, url, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_a_fresh_coordinator_refuses_it_over_http_and_never_runs_resume_cmd():
    from quick_queue import FrequentChecks
    with FrequentChecks() as inst:
        u = inst.url
        assert _http("GET", u + "/state")[1]["server"]["relaunch"] == {"allowed": False, "source": "default"}
        code, doc = _http("PUT", u + "/settings", {"allow_relaunch": True})
        assert code == 403 and "outside the API" in doc["error"], (code, doc)
        assert _http("GET", u + "/state")[1]["server"]["relaunch"]["allowed"] is False
        work = tempfile.mkdtemp(prefix="loadcap-gate-")
        marker = os.path.join(work, "ran")
        sid = _http("POST", u + "/sessions", {"name": "agent", "cwd": work})[1]["session_id"]
        jid = _http("POST", u + "/jobs", {"session_id": sid, "backend": "mac", "label": "x",
                                          "resume_cmd": "touch %s" % marker, "cwd": work})[1]["job_id"]
        _http("POST", u + "/jobs/%s/state" % jid, {"state": "paused", "reason": "user", "exited": True})
        code, ctl = _http("POST", u + "/jobs/%s/resume" % jid)
        assert code == 200 and ctl["state"] == "needs_relaunch" and "LOADCAP_ALLOW_RELAUNCH" in ctl["reason"], ctl
        time.sleep(0.8)         # (it looks at its jobs every 0.1 s here)
        assert not os.path.exists(marker), "a fresh coordinator ran a resume_cmd"
