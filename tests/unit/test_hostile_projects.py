"""Somebody else's repository can't keep `loadcap run` or the agents' hook busy for ever, or let them fill the memory. Each try is a process
of its own, which is ended when it takes too long."""
import json
import os
import subprocess
import sys

import pytest
from instance import ROOT

from loadcap import run_guard

pytestmark = pytest.mark.skipif(os.name == "nt", reason="links and named pipes")

LOOK = """
import sys
from loadcap import project_file, run_sizes, run_workers, system
system.typed_in, project_file.MARKERS = lambda: True, ()
cmd = sys.argv[1:]
hit = project_file.heavy(cmd, ".")
project_file.watches(cmd, ".")
project_file.candidates(".")
run_workers.sizing_program(run_sizes.program(cmd[0]), ".")
print(hit and hit[0], run_workers.Workers(1, cmd, ".").size_word())
"""


def look(project, *cmd):
    """What `loadcap run` finds out about a command before it starts it."""
    env = dict(os.environ, PYTHONPATH=ROOT, PYTHONSAFEPATH="1")
    for k in list(env):
        if k.startswith(("LOADCAP_", "CARGO_", "GRADLE_", "RUSTC_", "CMAKE_", "MAKEFLAGS", "CLAUDE", "CODEX")):
            del env[k]
    r = subprocess.run([sys.executable, "-c", LOOK] + list(cmd), cwd=str(project), env=env, stdout=subprocess.PIPE, text=True, timeout=30)
    assert r.returncode == 0
    return r.stdout.strip()


def package(folder, **what):
    folder.mkdir(exist_ok=True)
    (folder / "package.json").write_text(json.dumps(what))


@pytest.mark.parametrize("name, cmd, found", [
    ("pnpm-workspace.yaml", "pnpm --filter web build", "None None"), ("composer.json", "composer test", "None None"),
    ("deno.json", "deno task build", "None None"), ("package.json", "npm run build", "None None"),
    ("CMakeCache.txt", "cmake --build .", "cmake --build None"), ("vitest.config.ts", "vitest", "vitest None"),
    ("Makefile", "make test", "None None"), ("node_modules/vitest/package.json", "vitest", "vitest None"), ("justfile", "just test", "None None"),
    (".cargo/config.toml", "cargo build", "cargo build CARGO_BUILD_JOBS=1"),
    ("gradle.properties", "gradle build", "gradle build GRADLE_OPTS=-Dorg.gradle.workers.max=1")])
def test_only_files_are_read(tmp_path, name, cmd, found):
    """(A named pipe stands for a link to /dev/zero, which would fill the memory of the machine if this test failed.)"""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(str(path))
    assert look(tmp_path, *cmd.split()) == found


@pytest.mark.parametrize("pattern, links, found", [("*/../" * 12 + "*", 0, "npm run build None"), ("*/" * 14 + "*", 9, "None None")])
def test_the_search_for_packages_ends(tmp_path, pattern, links, found):
    package(tmp_path, workspaces=[pattern])
    for i in range(10):
        package(tmp_path / ("p%d" % i), name="p%d" % i, scripts={"build": "vite build"})
    for i in range(links):
        (tmp_path / ("link%d" % i)).symlink_to(".")
    assert look(tmp_path, *"npm run build -w p1".split()) == found


def test_scripts_that_call_each_other_thousands_of_times(tmp_path):
    package(tmp_path, scripts={a: ";".join(["npm run " + b] * 3000) for a, b in ("ab", "bc", "cd")})
    assert look(tmp_path, "npm", "run", "a") == "None None"


@pytest.mark.parametrize("name, text, cmd, found", [
    (".cargo/config.toml", '[env]\nX = "' + "rustc-wrapper=" * 70000 + '"\n', "cargo build", "cargo build CARGO_BUILD_JOBS=1"),
    ("gradle.properties", "\n" * 1000000, "gradle build", "gradle build GRADLE_OPTS=-Dorg.gradle.workers.max=1"),
    ("deno.json", "/* " * 330000, "deno task build", "None None"), ("deno.json", '"' + '\\"' * 500000, "deno task build", "None None")],
                         ids=["cargo", "gradle", "comments", "quotes"])
def test_a_text_is_searched_once(tmp_path, name, text, cmd, found):
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    assert look(tmp_path, *cmd.split()) == found


def test_a_large_workspace_is_still_looked_at(tmp_path):
    package(tmp_path, workspaces=["apps/*", "packages/*"], scripts={"build": "npm run build --workspaces"})
    for d in ("apps", "packages"):
        (tmp_path / d).mkdir()
        for i in range(140):
            package(tmp_path / d / str(i), name="%s-%d" % (d, i), dependencies={"x%d" % n: "1" for n in range(100)}, scripts={
                "build": "npm run clean && npm run types && npm run bundle", "clean": "rimraf dist", "types": "tsc", "bundle": "vite build"})
    assert look(tmp_path, "npm", "run", "build") == "npm run build None"


def test_the_id_of_a_job_is_no_path(tmp_path):
    """While the coordinator is off, a program of another user can answer on its port."""
    (tmp_path / "home").mkdir()
    settings = tmp_path / "settings.json"
    settings.write_text("mine")
    for name in ("/" + "../" * 40 + str(settings)[1:], "../settings.json"):       # (the first is the same file from any folder)
        assert not run_guard.put(str(tmp_path / "home"), name, {"end_reason": "done"})
    assert settings.read_text() == "mine"
    assert run_guard.put(str(tmp_path / "home"), "j_1.json", {}) and (tmp_path / "home" / "j_1.json").read_text() == "{}"
