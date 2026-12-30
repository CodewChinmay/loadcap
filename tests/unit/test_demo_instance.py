"""Check that scripts/demo_instance.py cleans up on SIGTERM and SIGHUP."""
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(ROOT, "scripts", "demo_instance.py")

SIGNALS = [signal.SIGTERM]
if hasattr(signal, "SIGHUP"):
    SIGNALS.append(signal.SIGHUP)


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_open(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=1):
            return True
    except Exception:
        return False


def _stop_pid_from_home(home):
    if not home or not os.path.isdir(home):
        return
    for name in ("coordinator.pid", "server.pid"):
        pid_file = os.path.join(home, name)
        if os.path.exists(pid_file):
            try:
                os.kill(int(open(pid_file).read().strip()), signal.SIGKILL)
            except Exception:
                pass
    shutil.rmtree(home, ignore_errors=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal test")
@pytest.mark.parametrize("sig", SIGNALS, ids=lambda s: s.name)
def test_demo_instance_cleans_up_on_signal(tmp_path, sig):
    port = _free_port()
    env = dict(os.environ, TMPDIR=str(tmp_path))
    proc = subprocess.Popen(
        [sys.executable, SCRIPT, "--port", str(port), "--hold", "60"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    home = None
    try:
        line = proc.stdout.readline()
        assert line.startswith("demo instance:"), "unexpected output: %r (stderr: %s)" % (line, proc.stderr.read())
        match = re.search(r"\(home ([^;]+);", line)
        assert match, line
        home = match.group(1)

        proc.send_signal(sig)
        proc.wait(timeout=20)

        deadline = time.time() + 5
        while time.time() < deadline and _port_open(port):
            time.sleep(0.1)
        assert not _port_open(port), "coordinator still listening on port %d" % port
        leftovers = [n for n in os.listdir(tmp_path) if n.startswith("loadcap-demo-")]
        assert leftovers == [], "demo folders left behind: %r" % leftovers
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        _stop_pid_from_home(home)
