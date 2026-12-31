"""The coordinator's log keeps about 10 MB, whoever opened it, and an error that keeps coming is written once."""
import os
import subprocess
import sys

import pytest

from loadcap import service

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
START = "import logging, os, sys\nfrom loadcap import coordinator_log as c\nLOG = logging.getLogger('loadcap')\n"
FAIL = "def fail(what):\n    try:\n        raise ValueError(what)\n    except ValueError:\n        LOG.exception('fast loop')\n"


@pytest.fixture
def run(tmp_path, monkeypatch):
    """run(code, old, append, name) -> (coordinator.log, coordinator.log.1 or None) after a process whose stdout and stderr are
    the log, opened by us as launchd, systemd and `loadcap start` do. append=False: as Windows hands it over."""
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir()

    def go(code, old=b"", append=True, name="coordinator.log"):
        log = tmp_path / "logs" / name
        log.write_bytes(old)
        with open(str(log), "ab" if append else "r+b") as f:
            f.seek(0, os.SEEK_END)
            p = subprocess.run([sys.executable, "-c", START + code], stdout=f, stderr=f, timeout=60,
                               env=dict(os.environ, PYTHONPATH=ROOT))
        older = tmp_path / "logs" / (name + ".1")
        assert p.returncode == 0, log.read_bytes()[-2000:]
        text = lambda p: p.read_bytes().decode().replace(os.linesep, "\n")  # noqa: E731
        return text(log), text(older) if older.exists() else None
    return go


@pytest.mark.parametrize("append", [True, False])
def test_the_log_and_the_older_one_stay_small(run, append):
    new, older = run("c.MAX_BYTES = 20000\nc.setup()\nfor i in range(3000):\n    LOG.warning('line %d', i)\n", append=append)
    assert len(new) <= 20000 and len(older) < 21000
    assert "\0" not in new + older, "it went on at the old place"
    lines = [int(ln.split()[-1]) for ln in (older + new).split("\n") if ln]
    assert lines == list(range(lines[0], 3000)), "the newest lines, none lost between the files"


def test_a_log_from_before_the_limit_keeps_its_newest_part(run):
    old = b"".join(b"old %07d\n" % i for i in range(700000))
    new, older = run("c.setup()\nLOG.warning('hello')\n", old=old)
    assert new.endswith("hello\n") and new.count("\n") == 1
    assert len(older) <= 5000000 and older.startswith("old ") and older.endswith("old 0699999\n")


def test_a_file_of_the_users_own_is_left_alone(run):
    new, older = run("c.MAX_BYTES = 100\nc.setup()\nfor i in range(50):\n    LOG.warning('line %d', i)\n", name="mine.log")
    assert new.count("\n") == 50 and older is None


def test_the_same_error_is_written_once_and_counted(run):
    new, _ = run(FAIL + "import time\nt = [0.0]\ntime.monotonic = lambda: t[0]\nc.setup()\n"
                 "for i in range(76):\n    t[0] = i * 2.0\n    fail('100% wrong')\nfail('another')\n")
    assert new.count("Traceback") == 2 and new.count("ValueError: another") == 1
    counts = [ln.split("fast loop: ")[1] for ln in new.split("\n") if "same error" in ln]
    assert counts == ["same error %d more times (ValueError: 100%% wrong)" % n for n in (30, 30, 15)]     # the last: at the end


def test_a_new_file_gets_the_whole_error_again(run):
    new, older = run(FAIL + "c.MAX_BYTES = 3000\nc.setup()\nfail('x')\nfail('x')\nLOG.warning('y' * 3000)\nfail('x')\n")
    assert older.count("Traceback") == 1 and new.count("Traceback") == 1 and "same error 1 more time (ValueError: x)" in new


def test_uvicorn_writes_through_the_same_handler(run):
    new, _ = run("import logging.config\nc.setup()\nlogging.config.dictConfig(c.for_uvicorn())\n"
                 "for i in range(3):\n    try:\n        1 / 0\n    except ZeroDivisionError:\n"
                 "        logging.getLogger('uvicorn.error').exception('in a request')\n")
    assert new.startswith("ERROR:    in a request\n") and new.count("Traceback") == 1 and "same error 2 more times" in new


def test_the_reason_of_a_failed_start_is_found_after_the_log_began_anew(run):
    run("sys.stderr.write('ERROR:    no space left\\n')\n")
    assert service._last_words(9000000) == "no space left"


def test_the_coordinator_uses_it_from_its_first_moment(run):
    new, older = run("import logging.config, uvicorn, loadcap.app, loadcap.core\nfrom loadcap import server\n"
                     "loadcap.core.check_instance = loadcap.app.init = lambda: None\n"
                     "def config(app, **kw):\n    logging.config.dictConfig(kw.get('log_config') or uvicorn.config.LOGGING_CONFIG)\n"
                     "    for name in ('loadcap', 'uvicorn.error') * 2:\n        try:\n            1 / 0\n        except ZeroDivisionError:\n"
                     "            logging.getLogger(name).exception('oh')\n    sys.exit(0)\n"
                     "uvicorn.Config = config\nserver.main()\n", old=b"old\n" * 1500000)
    assert older is not None and new.count("Traceback") == 2 and new.count("same error 1 more time") == 2


@pytest.mark.skipif(os.name == "nt", reason="links need more rights there")
def test_the_older_log_is_not_written_through_a_link(run, tmp_path):
    (tmp_path / "mine").write_text("keep")
    (tmp_path / "logs" / "coordinator.log.1").symlink_to(tmp_path / "mine")
    new, older = run("c.MAX_BYTES = 1000\nc.setup()\n", old=b"x" * 999 + b"\nlast\n")
    assert (tmp_path / "mine").read_text() == "keep" and older.endswith("last\n") and new == ""
