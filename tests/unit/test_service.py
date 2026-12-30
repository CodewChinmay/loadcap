import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from loadcap import cli, doctor, service


def test_url_and_port_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("LOADCAP_PORT", "7811")
    monkeypatch.delenv("LOADCAP_URL", raising=False)
    assert service.url() == "http://127.0.0.1:7811"


def test_stop_never_signals_a_process_that_is_not_our_coordinator(tmp_path, monkeypatch):
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path))
    monkeypatch.setenv("LOADCAP_PORT", "7812")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (tmp_path / "run").mkdir()
        (tmp_path / "run" / "coordinator.pid").write_text(str(other.pid))   # a stale pid file naming someone else
        assert service.is_our_coordinator(other.pid) is False
        service.stop(quiet=True)
        time.sleep(0.2)
        assert other.poll() is None, "stop() killed a process that is not a loadcap coordinator"
    finally:
        other.kill()
        other.wait()


def test_healthy_is_false_when_nothing_listens(monkeypatch):
    monkeypatch.setenv("LOADCAP_PORT", "1")
    monkeypatch.delenv("LOADCAP_URL", raising=False)
    assert service.healthy(timeout=0.2) is False


def test_start_and_stop_a_detached_coordinator(tmp_path, monkeypatch, capsys):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path))
    monkeypatch.setenv("LOADCAP_PORT", str(port))
    monkeypatch.setenv("LOADCAP_NO_SLEEPWATCH", "1")
    monkeypatch.delenv("LOADCAP_URL", raising=False)
    try:
        assert service.start(wait=20) is True
        said = capsys.readouterr().out
        assert said.startswith("loadcap coordinator started: http://127.0.0.1:%d\n" % port)
        assert all(w in said for w in ("dashboard", "loadcap doctor", "loadcap shutdown"))
        assert service.healthy()
        pid = int((tmp_path / "run" / "coordinator.pid").read_text())
        assert service.is_our_coordinator(pid)
        assert service.start(quiet=True) is True        # idempotent: already up
    finally:
        service.stop(quiet=True)
    assert not service.healthy()
    assert not os.path.exists(tmp_path / "run" / "coordinator.pid")


# ------------------------------------------------------------------------- a start that cannot work says why, at once
@pytest.fixture
def instance(tmp_path, monkeypatch):
    """A free port and a data folder of its own; LOADCAP_* and sandbox variables of the caller are out of the way."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    for k in ("LOADCAP_URL", "LOADCAP_DB", "LOADCAP_ISOLATED", "CODEX_SANDBOX_NETWORK_DISABLED", "SANDBOX_RUNTIME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LOADCAP_PORT", str(port))
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path / "lc"))
    yield port
    service.stop(quiet=True)


def failed_start(capsys, wait=30, at_most=15):
    t0 = time.time()
    assert service.start(wait=wait) is False
    assert time.time() - t0 < at_most, "it waited although the outcome was known"
    err = capsys.readouterr().err
    assert service.problem in err
    return err


def test_start_shows_the_reason_when_the_coordinator_exits(instance, tmp_path, monkeypatch, capsys):
    (tmp_path / "lc" / "logs").mkdir(parents=True)
    (tmp_path / "lc" / "logs" / "coordinator.log").write_text("an old line\n")
    monkeypatch.setattr(service, "server_argv", lambda: [sys.executable, "-c", "raise SystemExit('refusing: because')"])
    err = failed_start(capsys)
    assert "refusing: because" in err and "coordinator.log" in err and "old line" not in err


def test_shutdown_ends_a_coordinator_that_the_pid_file_does_not_name(instance, monkeypatch, tmp_path):
    """A second one that ended at once can have left its pid there. After an upgrade the old version could then not be stopped,
    although `loadcap doctor` said to."""
    assert service.start(quiet=True, wait=60)
    with open(service.pid_file()) as f:
        pid = int(f.read())
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    with open(service.pid_file(), "w") as f:
        f.write(str(gone.pid))
    with monkeypatch.context() as m:        # (one that works in another data folder is not ours to stop)
        m.setenv("LOADCAP_HOME", str(tmp_path))
        assert service.stop(quiet=True) is False and service.is_our_coordinator(pid)
    assert service.stop(quiet=True) and not service.is_our_coordinator(pid)


def test_a_port_without_its_own_data_folder_says_to_set_both(instance, home, monkeypatch, capsys):
    monkeypatch.delenv("LOADCAP_HOME")
    err = failed_start(capsys, at_most=5)
    if os.name == "nt":
        assert "setx LOADCAP_PORT %d & setx LOADCAP_HOME" % instance in err
    else:
        assert "export LOADCAP_PORT=%d LOADCAP_HOME=~/.loadcap-%d" % (instance, instance) in err
    assert not (home / ".loadcap").exists()


def test_a_taken_port_is_named(instance, capsys):
    with socket.socket() as other:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        other.bind(("127.0.0.1", instance))
        other.listen(16)
        err = failed_start(capsys)
    assert "port %d is in use" % instance in err and ("setx LOADCAP_PORT " if os.name == "nt" else "export LOADCAP_PORT=") in err


@pytest.fixture
def stopped_one(instance, monkeypatch):
    """A real coordinator that has its port and gives no answer. -> its pid"""
    assert service.start(quiet=True, wait=60)
    with open(service.pid_file()) as f:
        pid = int(f.read())
    os.kill(pid, signal.SIGSTOP)
    with monkeypatch.context() as m:
        m.setattr(service, "healthy", lambda *a, **k: False)      # (as it would say after its time is up)
        m.setattr(service, "server_argv", lambda: pytest.fail("a second one was started"))
        yield pid
    os.kill(pid, signal.SIGCONT)


@pytest.mark.skipif(os.name == "nt", reason="stops a process with SIGSTOP")
@pytest.mark.parametrize("named", (False, True))
def test_loadcap_run_waits_for_a_coordinator_that_is_only_slow(stopped_one, instance, monkeypatch, named):
    """It was taken for some other program, and every command ran outside the queue at once. named: inside a command of `loadcap run`,
    which sets LOADCAP_URL."""
    if named:
        monkeypatch.setenv("LOADCAP_URL", "http://127.0.0.1:%d" % instance)
    assert cli.ensure_up() is True        # (from here on run_retry.Patient waits)
    assert service.start(quiet=True, wait=0) is False
    for words in (service.problem, cli.connection_error_text(ConnectionResetError()), doctor.check_coordinator()[2]):
        assert "run" in words and "again" in words and "not a loadcap" not in words and "does not look like" not in words, words
    with open(service.pid_file()) as f:
        assert int(f.read()) == stopped_one
    monkeypatch.setenv("LOADCAP_URL", "http://127.0.0.1:1")
    assert cli.ensure_up() is False       # (another one than ours)


def test_a_start_that_took_too_long_is_still_waited_for(monkeypatch):
    slow = iter((False, True))
    monkeypatch.setattr(service, "healthy", lambda **k: False)
    monkeypatch.setattr(service, "start", lambda **k: False)
    monkeypatch.setattr(service, "only_slow", lambda **k: next(slow))
    assert cli.ensure_up() is True


def test_one_that_is_still_starting_is_waited_for(instance, monkeypatch):
    """No port yet when the time was up: every command ran at once, and the next one started a second coordinator."""
    code = "import time; time.sleep(120)"
    monkeypatch.setattr(service, "server_argv", lambda: [sys.executable, "-c", code, "-m", "loadcap.server"])
    monkeypatch.setattr(service, "healthy", lambda *a, **k: False)
    start = service.start
    monkeypatch.setattr(service, "start", lambda **k: start(quiet=True, wait=0.5))
    try:
        assert cli.ensure_up() is True
        with open(service.pid_file()) as f:
            pid = int(f.read())
        assert cli.ensure_up() is True
        with open(service.pid_file()) as f:
            assert int(f.read()) == pid
    finally:
        service.stop_detached()
    monkeypatch.setattr(service, "server_argv", lambda: [sys.executable, "-c", "raise SystemExit(1)"])
    assert cli.ensure_up() is False       # (this one has ended)


@pytest.mark.skipif(os.name == "nt", reason="Windows gives a timeout")
@pytest.mark.parametrize("error", (ConnectionResetError, socket.timeout))
def test_a_port_where_too_many_wait_is_taken(instance, monkeypatch, error):
    def full(*a, **k):
        raise error()
    monkeypatch.setattr(socket, "create_connection", full)
    assert service.port_busy() is True
    monkeypatch.setenv("LOADCAP_URL", "http://192.0.2.1:7777")
    assert service.port_busy() is False


def test_a_lock_that_names_nobody_yet_is_respected(instance, monkeypatch):
    """Two commands at the same moment each started a coordinator, and the pid file could name the one that ended."""
    os.makedirs(os.path.join(service.home(), "run", "start.lock"))
    monkeypatch.setattr(service, "server_argv", lambda: pytest.fail("a second one was started"))
    assert service.start(quiet=True, wait=0.5) is False


def test_none_is_started_when_another_callers_has_just_come_up(instance, monkeypatch):
    """Its number would have replaced that of the one that runs."""
    with monkeypatch.context() as m:
        busy, answers = iter((False, True)), iter((False, True))
        m.setattr(service, "port_busy", lambda: next(busy))
        m.setattr(service, "healthy", lambda *a, **k: next(answers))
        m.setattr(service, "server_argv", lambda: pytest.fail("a second one was started"))
        assert service.start(quiet=True) is True and not os.path.exists(service.pid_file())


def test_an_unusable_data_folder_is_named(instance, tmp_path, monkeypatch, capsys):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("LOADCAP_HOME", str(tmp_path / "file" / "lc"))
    err = failed_start(capsys, at_most=5)
    assert str(tmp_path / "file" / "lc") in err and "LOADCAP_HOME" in err


def test_a_unit_file_without_a_user_session_does_not_own_the_coordinator(home, monkeypatch):
    """Containers and WSL: systemctl may exist, but `systemctl --user` cannot start anything."""
    monkeypatch.delenv("LOADCAP_HOME")
    monkeypatch.delenv("LOADCAP_PORT")
    monkeypatch.setattr(service, "is_mac", lambda: False)
    monkeypatch.setattr(service.shutil, "which", lambda name: "/bin/" + name)
    os.makedirs(os.path.dirname(service.unit_path()))
    open(service.unit_path(), "w").close()
    monkeypatch.setattr(service, "systemd_available", lambda: False)
    assert service._service_owns_default() is None
    monkeypatch.setattr(service, "systemd_available", lambda: True)
    assert service._service_owns_default() == "systemd"


@pytest.fixture
def systemd(instance, tmp_path, monkeypatch):
    """A unit that has crashed: systemd waits out its RestartSec. -> the systemctl calls made."""
    calls = []

    def run(argv, **_):
        calls.append(argv[2])
        if argv[2] == "restart":        # it starts, fails and waits again
            with open(service.log_path(), "a") as f:
                f.write("ERROR:    Traceback\nsqlite3.OperationalError: disk I/O error\n\n"
                        "ERROR:    Application startup failed. Exiting.\n")
        return subprocess.CompletedProcess(argv, 0, "activating\n", "")
    (tmp_path / "lc" / "logs").mkdir(parents=True)
    monkeypatch.setattr(service, "_service_owns_default", lambda: "systemd")
    monkeypatch.setattr(service.subprocess, "run", run)
    yield calls
    monkeypatch.undo()


def test_a_crashed_unit_is_restarted_and_its_reason_shown_at_once(systemd, capsys):
    err = failed_start(capsys, at_most=5)
    assert "restart" in systemd         # `systemctl start` would do nothing until RestartSec is over
    assert "stopped right after starting: sqlite3.OperationalError: disk I/O error" in err


def test_unloading_waits_until_the_old_coordinator_is_gone(monkeypatch):
    """launchctl bootout returns while it is still shutting down, with the port taken."""
    states = [True, True, False]
    monkeypatch.setattr(service, "_launchctl", lambda *a: None)
    monkeypatch.setattr(service, "launchd_loaded", lambda: states.pop(0))
    monkeypatch.setattr(service.time, "sleep", lambda s: None)
    service.launchd_unload()
    assert states == []


def test_a_coordinator_gets_no_folder_of_the_project_in_its_paths(home, tmp_path, monkeypatch):
    """`loadcap start` in a terminal with the project's .venv: the coordinator goes on for days, for all projects."""
    monkeypatch.setattr(service, "TEMPORARY", (), raising=False)           # (this test is in a temporary folder)
    for k in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(k, str(tmp_path / "t"))
    project, conda = home / "w" / "project", str(home / "miniconda3" / "bin")
    venv = str(project / ".venv" / "bin")
    system = "/usr/bin" if os.name != "nt" else os.path.join(os.environ["SYSTEMROOT"], "System32")
    for d in (venv, conda, project / "web", project / ".git", tmp_path / "t" / "bin"):
        os.makedirs(str(d))
    others = [venv.upper(), venv.replace("\\", "/"), "\\\\?\\" + venv] if os.name == "nt" else [str(project / "link")]
    if os.name != "nt":
        (project / "link").symlink_to(conda)
        (home / "to-project").symlink_to(project)
        others.append(str(home / "to-project" / ".venv" / "bin"))
        if os.path.exists(str(project).upper()):            # (macOS: capitals make no difference)
            others.append(str(project).upper() + "/.venv/bin")
    monkeypatch.setenv("PATH", os.pathsep.join([venv, "node_modules/.bin", "", str(tmp_path / "t" / "bin")] + others + [conda, system]))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(project), conda]))
    for cwd in (project, project / "web"):
        monkeypatch.chdir(cwd)
        env = service.server_env()
        assert env["PATH"].split(os.pathsep) == [conda, system]
        assert env["PYTHONPATH"].split(os.pathsep) == [service.package_parent(), conda]
    if os.name != "nt":                     # (git worktree remove, in another terminal)
        (project / "gone").mkdir()
        monkeypatch.chdir(project / "gone")
        monkeypatch.setenv("PWD", str(project / "gone"))
        (project / "gone").rmdir()
        assert service.server_env()["PATH"].split(os.pathsep) == [conda, system]
    else:
        monkeypatch.chdir(system)
        assert system in service.server_env()["PATH"].split(os.pathsep)
    monkeypatch.setenv("PATH", os.pathsep.join([venv, conda, system]))
    for cwd in (home, os.path.abspath(os.sep)):             # (then pyenv and conda are in "the project")
        monkeypatch.chdir(cwd)
        assert service.server_env()["PATH"].split(os.pathsep) == [conda, system]
    (home / "w" / "other" / "src").mkdir(parents=True)      # (its .venv is still active in another folder, or above this one)
    os.makedirs(str(home / "w" / "other" / "node_modules" / ".bin"))
    monkeypatch.setenv("PATH", os.pathsep.join([venv, str(home / "w" / "other" / "node_modules" / ".bin"), conda, system]))
    monkeypatch.chdir(home / "w" / "other" / "src")
    assert service.server_env()["PATH"].split(os.pathsep) == [conda, system]
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", venv)
    assert service.server_env()["PATH"] == (os.defpath if os.name != "nt" else "")
