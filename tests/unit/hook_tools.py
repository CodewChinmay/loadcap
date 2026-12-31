"""What the tests of the agents' hooks share."""
import hashlib
import json
import os
import shutil
import subprocess
import sys

import pytest

SETTINGS = {"backends": {"mac": True}, "max_cpu_cores": 0, "max_ram_gb": 0, "ram_headroom_gb": 0.1, "finds_sizes": True}
INSTALLED = any(os.path.exists(d + "/loadcap") for d in ("/usr/bin", "/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"))
without_loadcap = pytest.mark.skipif(INSTALLED, reason="loadcap is installed for everybody here")


def program(path, text="#!/bin/sh\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def programs(folder, names):
    """Stand-ins for programs that are only looked for."""
    for n in names.split():
        program(folder / n)
    return str(folder)


def put(path, text):
    """A file, with the folders above it. text: or what is to be in it as JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if isinstance(text, str) else json.dumps(text))
    return path


def agree(project, home, monkeypatch):
    """As `loadcap project trust` does after a yes. home: the folder that LOADCAP_HOME is to name."""
    monkeypatch.setenv("LOADCAP_HOME", str(home))
    put(home / "trusted-projects" / hashlib.sha256((project / ".loadcap.json").read_bytes()).hexdigest(), "")


def node(folder, script):
    """What a script for Node.js prints, as JSON. Its home folder is `folder`."""
    put(folder / "try.mjs", script)
    r = subprocess.run([shutil.which("node"), str(folder / "try.mjs")], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                       env={"HOME": str(folder), "PATH": "%s:/usr/bin:/bin" % (folder / ".local" / "bin")})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# a loadcap whose hook answers with what it was asked, and an older one that doesn't know the word
ECHO = "#!%s\nimport json, sys\nprint(json.dumps({'command': sys.argv[2] + sys.stdin.read()}))\n" % sys.executable
OLD = "#!/bin/sh\necho usage; exit 2\n"
