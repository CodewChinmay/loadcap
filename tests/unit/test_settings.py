"""The table of settings (core/settings_table.py): what PUT /settings takes, what a wrong stored value does, and the docs."""
import json
import logging
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

import pytest

from instance import Instance
from loadcap import doctor, run_memory, service
from loadcap.core import Core, settings_table, when
from loadcap.core.config import default_ram_headroom_gb
from loadcap.core.settings_table import SETTINGS
from loadcap.core.validate import ApiError
from loadcap.db import DB

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HUGE = 10 ** 400        # (a whole number that is no float)


@pytest.fixture
def core(tmp_path):
    return Core(DB(str(tmp_path / "s.db")))


@pytest.mark.parametrize("key", sorted(SETTINGS))
def test_no_setting_takes_a_wrong_type_or_an_absurd_number(core, key):
    before = dict(core.settings())
    is_text, is_flag = isinstance(SETTINGS[key].default, str), isinstance(SETTINGS[key].default, bool)
    bad = [None, [1], "nonsense", float("nan"), float("inf"), -1, 1e300, HUGE, {"mac": 1}, {"moc": False}]
    bad += [] if is_flag else [True]
    bad += ["false", "true", 0, 1] if is_flag else ["4"]
    bad += [7] if is_text else [""]
    if key in ("ram_headroom_gb", "limit_rules"):
        bad.remove(None)            # (back to the default, see below)
    for v in bad:
        with pytest.raises(ApiError) as e:
            core.update_settings({"pause_cloud_on_sleep": True, key: v} if key != "pause_cloud_on_sleep" else {"stall_steps": 7, key: v})
        assert e.value.status == 400 and e.value.msg.startswith(key) and "\n" not in e.value.msg, v
    assert core.settings() == before and not core.db.q("SELECT * FROM settings")


def test_every_default_is_allowed_and_can_be_sent_back(core):
    core.update_settings(settings_table.defaults())
    assert core.settings() == settings_table.defaults()
    assert core.update_settings({"max_cpu_cores": 4.0})["max_cpu_cores"] == 4       # (JSON knows no whole numbers)
    assert core.update_settings({"backends": {"colab": False}})["backends"] == {"mac": True, "colab": False, "kaggle": True}
    assert settings_table.defaults()["backends"]["colab"] is True                   # (the table itself stays as it is)


def test_a_rule_takes_what_the_setting_of_the_same_name_takes():
    for name, most in when.MOST.items():
        kind = settings_table.SETTINGS[name].kind
        assert "to %d" % most in kind.allowed and kind.clean(most, 0) == most and kind.clean(most + 1, 0) != most + 1


def test_null_brings_back_the_headroom_of_this_machine_and_removes_the_rules(core):
    core.update_settings({"ram_headroom_gb": 3, "limit_rules": {"active": {"max_cpu_cores": 2}}})
    s = core.update_settings({"ram_headroom_gb": None, "limit_rules": None})
    assert s["ram_headroom_gb"] == default_ram_headroom_gb(core.mac["ram_total_gb"]) and s["limit_rules"] == {}


def test_over_http_a_mistake_is_named_and_an_unknown_key_listed():
    def put(text):
        req = urllib.request.Request(inst.url + "/settings", text.encode(), {"Content-Type": "application/json"}, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    with Instance() as inst:
        assert put('{"max_mac_jobs": 3, "learn_sizes": "false"}') == (400, {"error": "learn_sizes must be true or false"})
        for n in ("NaN", "Infinity", "1e999", "-1", str(HUGE)):
            assert put('{"max_mac_jobs": 3, "ram_headroom_gb": %s}' % n) == (
                400, {"error": "ram_headroom_gb must be a number from 0 to 100000"}), n
        status, s = put('{"max_cpu": 4, "stall_steps": 7}')
        assert (status, s["ignored"], s["stall_steps"], s["max_mac_jobs"]) == (200, ["max_cpu"], 7, 0)
        status, again = put(json.dumps(s))              # an answer sent back as it is: "ignored" is no mistake
        assert status == 200 and "ignored" not in again


def _store(db, **rows):
    for k, v in rows.items():
        db.x("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))


def test_a_wrong_stored_value_counts_as_the_default_and_is_said_once(tmp_path, caplog):
    path = str(tmp_path / "s.db")
    _store(DB(path), max_cpu_cores="-3", backends="[1]", cpu_cap_pct='"half"', ram_headroom_gb="NaN", stall_steps="7", old_key="1")
    with caplog.at_level(logging.WARNING, "loadcap"):
        core = Core(DB(path))
        s = dict(core.settings())
        core._settings = None
        assert core.settings() == s
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("settings:")]
    assert sorted(m.split()[3] for m in said) == ["backends", "cpu_cap_pct", "max_cpu_cores", "ram_headroom_gb"], said
    assert (s["max_cpu_cores"], s["cpu_cap_pct"], s["stall_steps"]) == (0, 0, 7) and s["backends"]["mac"] is True
    assert s["ram_headroom_gb"] == default_ram_headroom_gb(core.mac["ram_total_gb"])        # the machine's, not the placeholder
    core.schedule()
    core.update_settings({"max_cpu_cores": 2})
    assert not any("max_cpu_cores" in w for w in settings_table.stored(
        [(r["key"], r["value"]) for r in core.db.q("SELECT key, value FROM settings")])[1])


def test_a_stored_number_above_the_upper_end_means_the_largest():
    """0.5.0 had no upper ends: swap_growth_mb 1000000000 was a way to say never, and must not become 64."""
    for key, was, now in (("swap_growth_mb", 1e9, 100000000), ("keep_warm_minutes", 1000000.0, 525600), ("max_mac_jobs", 100000, 10000)):
        assert settings_table.stored([(key, was)]) == ({key: now}, []), key
    good, wrong = settings_table.stored([("max_mac_jobs", True), ("max_cpu_cores", -1), ("cpu_cap_pct", 5)])
    assert good == {} and len(wrong) == 3


def test_doctor_shows_what_is_not_in_force(tmp_path, monkeypatch):
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path))
    monkeypatch.setattr(service, "healthy", lambda **kw: True)      # (a coordinator would answer with the default)
    assert doctor.check_settings() == []
    db = DB(str(tmp_path / "state.db"))
    _store(db, max_cpu_cores="-3", fan_limit="loud", guard_mode="strict", public_site_url="https://relay.example")
    (tmp_path / "config.json").write_text('{"sandbox_queue": "false"}')
    got = doctor.check_settings()
    assert [(state, name) for state, name, _ in got] == [(doctor.TODO, "settings")] * 2 + [(doctor.TODO, "config.json")]
    text = "\n".join(words for _, _, words in got)
    for part in ("max_cpu_cores is -3", "from 0 to 10000", "fan_limit is 'loud'", '"sandbox_queue" must be true or false'):
        assert part in text, text


@pytest.mark.parametrize("text, words", [
    (None, None), ('{"allow_relaunch": true, "sandbox_queue": false, "job_max_ram_gb": 0.5}', None), ('{"job_max_ram_gb": false}', None),
    (b'{"sandbox_queue": false,}', "not valid JSON"), ('{"job_max_ram_gb": 8}'.encode("utf-16"), None),
    ('{"job_max_ram_gb": 8}'.encode("utf-8-sig"), None), ('{"a": "é"}'.encode("latin-1"), "not valid JSON"), ("[1]", "one JSON object"),
    ('{"allow_relaunch": "yes"}', '"allow_relaunch" must be true or false'), ('{"job_max_ram_gb": "8GB"}', "must be a number of GB"),
    ('{"job_max_ram": 8}', 'unknown setting "job_max_ram"')])
def test_what_is_wrong_in_config_json(tmp_path, monkeypatch, text, words):
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path))
    if text is not None:
        (tmp_path / "config.json").write_bytes(text if isinstance(text, bytes) else text.encode())
    got = run_memory.config_problems()
    assert (len(got) == 1 and words in got[0]) if words else got == [], got


@pytest.mark.parametrize("text", ['{"limits_locked": tru', '[{"limits_locked": true}]', "{}, {"])
def test_a_broken_config_json_with_the_lock_in_it_locks_the_limits_and_doctor_says_so(tmp_path, monkeypatch, text):
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path))
    (tmp_path / "config.json").write_text(text)
    problem, = run_memory.config_problems()
    assert ("but your limits are locked" in problem) == ("limits_locked" in text), problem


def test_the_coordinator_starts_with_a_broken_config_json_and_logs_it(tmp_path):
    (tmp_path / "config.json").write_text('{"sandbox_queue": false,}')
    with Instance(home=str(tmp_path)):
        assert "config.json: is not valid JSON" in (tmp_path / "coordinator.log").read_text()


def test_an_empty_port_in_the_environment_is_none():
    """(as service.port() takes it: `loadcap run` would look for a coordinator that can't start)"""
    r = subprocess.run([sys.executable, "-c", "from loadcap.core import config; print(config.PORT)"], cwd=ROOT,
                       env=dict(os.environ, LOADCAP_PORT=""), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert r.stdout.split() == [b"7777"], r.stderr


def test_the_docs_say_the_same_as_the_table():
    with open(os.path.join(ROOT, "docs", "configuration.md"), encoding="utf-8") as f:
        section = f.read().split("| Setting | Default | Type and range | Meaning |\n")[1].split("\n\n")[0]
    rows = [line.strip("|").split(" | ") for line in section.splitlines()[1:]]
    assert [r[0].strip(" `") for r in rows] == list(SETTINGS)
    for name, default, allowed, meaning in rows:
        key = name.strip(" `")
        assert re.sub(r"\[(.+?)\]\(.+?\)", r"\1", allowed).replace("`", "") == SETTINGS[key].kind.allowed, key
        assert meaning.strip() and SETTINGS[key].meaning
        if key == "ram_headroom_gb":                # (scales with the machine)
            sizes = re.findall(r"(\d+) GB(?: machine| and up)?: ([\d.]+)", default)
            assert len(sizes) == 4 and all(default_ram_headroom_gb(int(gb)) == float(keep) for gb, keep in sizes), default
        else:
            assert json.loads(default.strip("`")) == SETTINGS[key].default, key
