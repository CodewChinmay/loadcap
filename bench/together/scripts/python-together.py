#!/usr/bin/env python3
"""What happens when a Python tool runs twice at the same time?

    python3.13 python-together.py --list
    python3.13 python-together.py pip-same-venv uv-add-two --rounds 10
    python3.13 python-together.py --all --json results.json

Python 3.11 or newer, macOS or Linux, no other requirements. Everything happens
in one new temporary folder (or the one named with --root, which must be new or
made by this script): caches, projects and environments. Your own caches,
settings and environments are not used. The first run downloads the tools and
about 30 packages from PyPI; after that the packages come from a small index on
127.0.0.1 (--port, 8770), so that a round costs no download.

Each case runs two commands one after the other (the control) and then the same
two commands together, and applies the same checks to both. A problem counts
only for the runs together; if the control shows one, the case itself is wrong.
Every second round starts the second command a little later.
"""

import argparse
import base64
import csv
import hashlib
import http.server
import json
import os
import pathlib
import platform
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

MARK = ".made-by-python-together"
TOOLS = ["pip", "uv", "poetry", "pytest", "pytest-xdist", "pytest-cov", "mypy", "ruff", "tox", "nox"]
WHEELS = ["django==5.2.*", "requests", "rich", "sqlalchemy", "numpy", "pytest", "black",
          "urllib3>=2", "setuptools", "wheel", "hatchling"]
OLD_WHEELS = ["django==5.1.*", "urllib3<2", "tzdata", "colorama", "greenlet"]
PACKAGES = ["django==5.2.*", "requests", "rich", "sqlalchemy", "numpy", "black"]
IMPORTS = "import django, requests, rich.console, sqlalchemy, numpy, black"


class World:
    """The temporary folder and everything the cases need from it."""

    def __init__(self, root, tools, wheels, port):
        self.root = root
        self.tools = tools
        self.wheels = wheels
        self.index = f"http://127.0.0.1:{port}/simple/"
        self.count = 0
        # a short path for TMPDIR: a Unix socket's path may have about 100 characters, and dmypy puts one there
        self.short = pathlib.Path(tempfile.mkdtemp(prefix="pt-", dir="/tmp")).resolve()
        self.home = root / "home"
        self.home.mkdir(exist_ok=True)

    def new(self, name):
        self.count += 1
        path = self.root / "rounds" / f"{self.count:04d}-{name}"
        path.mkdir(parents=True)
        return path

    def remove(self, path):
        """Delete one round's folder; refuse everything that is not below our own root."""
        real, root = pathlib.Path(path).resolve(), self.root.resolve()
        if not (root / MARK).is_file() or (root / "rounds") not in real.parents:
            raise SystemExit(f"refusing to delete {real}")
        for folder, _, _ in os.walk(real):       # virtualenv keeps read-only folders in its cache; links are not followed
            os.chmod(folder, 0o755)
        shutil.rmtree(real, ignore_errors=True)
        self.remove_short()

    def remove_short(self):
        for path in self.short.iterdir():
            if path.name.isdigit() and self.short.name.startswith("pt-"):
                shutil.rmtree(path, ignore_errors=True)

    def bin(self, name):
        return str(self.tools / "bin" / name)

    def env(self, cache, **more):
        """An environment that reaches nothing of the user's; `cache` holds the shared caches."""
        keep = {k: v for k, v in os.environ.items() if k in ("LANG", "LC_ALL", "USER", "LOGNAME")}
        keep.update(
            PATH=f"{self.tools / 'bin'}:/usr/bin:/bin", HOME=str(self.home), TMPDIR=str(self.short / f"{self.count}"),
            XDG_CACHE_HOME=str(cache / "xdg"), XDG_CONFIG_HOME=str(self.home / ".config"),
            XDG_DATA_HOME=str(cache / "data"),
            PIP_CACHE_DIR=str(cache / "pip"), PIP_INDEX_URL=self.index, PIP_DISABLE_PIP_VERSION_CHECK="1",
            PIP_CONFIG_FILE=os.devnull,
            UV_CACHE_DIR=str(cache / "uv"), UV_DEFAULT_INDEX=self.index, UV_NO_CONFIG="1",
            UV_PYTHON=self.bin("python"), UV_PYTHON_DOWNLOADS="never", UV_NO_PROGRESS="1",
            POETRY_CACHE_DIR=str(cache / "poetry"), POETRY_CONFIG_DIR=str(self.home / ".config/pypoetry"),
            POETRY_DATA_DIR=str(cache / "poetry-data"),
            POETRY_VIRTUALENVS_IN_PROJECT="true", POETRY_NO_INTERACTION="1", NO_COLOR="1",
            PYTHONNOUSERSITE="1",
        )
        cache.mkdir(parents=True, exist_ok=True)
        (self.short / f"{self.count}").mkdir(exist_ok=True)
        keep.update({k: str(v) for k, v in more.items()})
        return keep

    def run(self, command, cwd, env, timeout=300):
        done = subprocess.run([str(c) for c in command], cwd=cwd, env=env, text=True, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return done.returncode, done.stdout

    def must(self, command, cwd, env):
        code, out = self.run(command, cwd, env)
        if code:
            raise SystemExit(f"preparing failed: {command}\n{out[-3000:]}")
        return out

    def venv(self, path, env, seed=()):
        self.must([self.bin("uv"), "venv", "-q", path], self.root, env)
        if seed:
            self.must([self.bin("uv"), "pip", "install", "-q", "--python", path / "bin/python", *seed], self.root, env)
        return path / "bin/python"


# ---------------------------------------------------------------- a small package index

def serve(wheels, port):
    names = {}
    for wheel in sorted(wheels.glob("*.whl")):
        names.setdefault(re.sub(r"[-_.]+", "-", wheel.name.split("-")[0]).lower(), []).append(wheel)

    def metadata(wheel):
        with zipfile.ZipFile(wheel) as z:
            return z.read(next(n for n in z.namelist() if n.endswith(".dist-info/METADATA") and n.count("/") == 1))

    pages, files = {}, {}
    for name, found in names.items():
        lines = []
        for wheel in found:
            meta = metadata(wheel)
            files[f"/files/{wheel.name}"] = wheel.read_bytes()
            files[f"/files/{wheel.name}.metadata"] = meta
            digest, mdigest = (hashlib.sha256(b).hexdigest() for b in (wheel.read_bytes(), meta))
            lines.append(f'<a href="/files/{wheel.name}#sha256={digest}" data-core-metadata="sha256={mdigest}">{wheel.name}</a><br>')
        pages[f"/simple/{name}/"] = ("<!DOCTYPE html><html><body>" + "\n".join(lines) + "</body></html>").encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_HEAD(self):
            self.do_GET(body=False)

        def do_GET(self, body=True):
            path = self.path.split("?")[0]
            data = pages.get(path) or files.get(path)
            self.send_response(200 if data else 404)
            data = data or b"no"
            self.send_header("Content-Type", "text/html" if path in pages else "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if body:
                self.wfile.write(data)

        def log_message(self, *a):
            pass

        def handle(self):
            try:
                super().handle()
            except ConnectionError:      # a client that has what it wants hangs up
                pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ---------------------------------------------------------------- checks

def check_env(python, needs=IMPORTS):
    """Is what is installed exactly what the packages' own file lists say?"""
    python = pathlib.Path(python)
    problems = []
    sites = list((python.parent.parent / "lib").glob("python3*/site-packages"))
    if not sites:
        return ["the environment is gone"]
    site = sites[0]
    seen = {}
    for info in site.glob("*.dist-info"):
        name = re.sub(r"[-_.]+", "-", info.name.rsplit("-", 1)[0].split("-")[0]).lower()
        if name == "pip":     # put there by the tool that made the environment, not by the case
            continue
        seen.setdefault(name, []).append(info.name)
        record = info / "RECORD"
        if not record.is_file():
            problems.append(f"{info.name} has no RECORD")
            continue
        missing = changed = 0
        for row in csv.reader(record.read_text().splitlines()):
            target = site / row[0]
            if row[0].endswith(".pyc"):
                continue
            if not target.exists():
                missing += 1
            elif row[1].startswith("sha256="):
                want = row[1][7:]
                have = base64.urlsafe_b64encode(hashlib.sha256(target.read_bytes()).digest()).rstrip(b"=").decode()
                changed += want != have
        if missing or changed:
            problems.append(f"{info.name}: {missing} files missing, {changed} with other contents")
    for name, infos in seen.items():
        if len(infos) > 1:
            problems.append(f"{name} is installed twice: {', '.join(sorted(infos))}")
    left = [p.name for p in site.iterdir() if p.name.startswith("~")]
    if left:
        problems.append(f"leftovers: {', '.join(left[:3])}")
    if needs:
        done = subprocess.run([str(python), "-c", needs], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if done.returncode:
            problems.append("import fails: " + done.stdout.strip().splitlines()[-1][:200])
    return problems


def has(python, *modules):
    out = []
    for module in modules:
        if subprocess.run([str(python), "-c", f"import {module}"], stderr=subprocess.DEVNULL).returncode:
            out.append(f"{module} is missing after success")
    return out


class Step:
    """Two commands to run and what to look at afterwards."""

    def __init__(self, a, b, check=None, delay=0.5):
        self.commands = [a, b]      # each (command, cwd, env)
        self.check = check or (lambda results: [])
        self.delay = delay          # the most by which the second starts later


CASES = {}


def case(text):
    def add(f):
        CASES[f.__name__.replace("_", "-")] = (f, text)
        return f
    return add


# ---------------------------------------------------------------- pip

@case("pip install in two environments, one empty shared cache")
def pip_two_venvs(w, d):
    env = w.env(d / "cache")
    pythons = [w.venv(d / n, env) for n in ("a", "b")]
    cmd = [[w.bin("pip"), "--python", p, "install", *PACKAGES] for p in pythons]

    def check(results):
        bad = [f"{p.parent.parent.name}: {x}" for p in pythons for x in check_env(p)]
        third = w.venv(d / "c", env)
        code, out = w.run([w.bin("pip"), "--python", third, "install", *PACKAGES], d, env)
        return bad + ([f"the next run alone fails: {out[-300:]}"] if code else []) + [f"next: {x}" for x in check_env(third)]
    return Step((cmd[0], d, env), (cmd[1], d, env), check)


@case("the same pip install twice into one environment")
def pip_same_venv(w, d):
    env = w.env(d / "cache")
    p = w.venv(d / "a", env)
    cmd = [w.bin("pip"), "--python", p, "install", *PACKAGES]
    return Step((cmd, d, env), (cmd, d, env), lambda r: check_env(p))


@case("pip install 'urllib3<2' and 'urllib3>=2' (with other packages) into one environment")
def pip_same_venv_conflict(w, d):
    env = w.env(d / "cache")
    p = w.venv(d / "a", env)
    a = [w.bin("pip"), "--python", p, "install", "urllib3<2", "django==5.1.*", "rich"]
    b = [w.bin("pip"), "--python", p, "install", "urllib3>=2", "django==5.2.*", "sqlalchemy"]
    return Step((a, d, env), (b, d, env), lambda r: check_env(p, "import urllib3, django, rich, sqlalchemy"))


TESTS = "import subprocess, sys, pytest\n" + "\n".join(
    f"@pytest.mark.parametrize('i', range(4))\ndef test_{n}(i):\n"
    f"    subprocess.run([sys.executable, '-c', 'import django.db.models, django.forms, django.test'], check=True)\n"
    for n in range(6))


@case("pytest while pip install changes a package's version in the same environment")
def pip_upgrade_beside_pytest(w, d):
    env = w.env(d / "cache")
    p = w.venv(d / "a", env, ["pytest", "django==5.1.*"])
    (d / "test_x.py").write_text(TESTS)
    a = [p, "-m", "pytest", "-q", "test_x.py"]
    b = [w.bin("pip"), "--python", p, "install", "django==5.2.*"]
    return Step((a, d, env), (b, d, env), lambda r: check_env(p, "import django"), delay=1.5)


SETUP = '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n[project]\nname = "demo"\nversion = "1.0"\n[tool.setuptools.packages.find]\nwhere = ["src"]\n'


def source(path, files=400):
    package = path / "src/demo"
    package.mkdir(parents=True)
    (path / "pyproject.toml").write_text(SETUP)
    (package / "__init__.py").write_text("")
    for i in range(files):
        (package / f"m{i}.py").write_text(f"VALUE = {i}\n" * 40)
    return path


def check_demo(pythons, files=400):
    bad = []
    for p in pythons:
        bad += [f"{p.parent.parent.name}: {x}" for x in check_env(p, "")]
        n = len(list((p.parent.parent / "lib").glob("python3*/site-packages/demo/m*.py")))
        if n != files:
            bad.append(f"{p.parent.parent.name}: {n} of {files} modules installed")
    return bad


@case("pip install of one source folder (setuptools) into two environments")
def pip_same_source(w, d):
    env = w.env(d / "cache")
    pythons = [w.venv(d / n, env) for n in ("a", "b")]
    src = source(d / "src")
    cmd = [[w.bin("pip"), "--python", p, "install", src] for p in pythons]
    return Step((cmd[0], d, env), (cmd[1], d, env), lambda r: check_demo(pythons))


@case("the fix: pip install of two copies of the source folder")
def pip_same_source_copies(w, d):
    env = w.env(d / "cache")
    pythons = [w.venv(d / n, env) for n in ("a", "b")]
    cmd = [[w.bin("pip"), "--python", p, "install", source(d / f"src-{p.parent.parent.name}")] for p in pythons]
    return Step((cmd[0], d, env), (cmd[1], d, env), lambda r: check_demo(pythons))


# ---------------------------------------------------------------- uv

def uv_project(path, deps=PACKAGES, dev=("pytest",)):
    path.mkdir()
    (path / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "1.0"\nrequires-python = ">=3.13"\n'
        f"dependencies = {json.dumps(list(deps))}\n[dependency-groups]\ndev = {json.dumps(list(dev))}\n")
    return path


@case("uv sync in two folders, one empty shared cache")
def uv_two_folders(w, d):
    env = w.env(d / "cache")
    ps = [uv_project(d / n) for n in ("a", "b")]
    cmd = [w.bin("uv"), "sync"]
    return Step((cmd, ps[0], env), (cmd, ps[1], env),
                lambda r: [f"{p.name}: {x}" for p in ps for x in check_env(p / ".venv/bin/python")])


@case("uv sync twice in one folder, no .venv yet")
def uv_same_folder(w, d):
    env = w.env(d / "cache")
    p = uv_project(d / "a")
    cmd = [w.bin("uv"), "sync"]
    return Step((cmd, p, env), (cmd, p, env), lambda r: check_env(p / ".venv/bin/python"))


def uv_add_check(w, p, names):
    def check(results):
        text = (p / "pyproject.toml").read_text()
        bad = [f"{n} is not in pyproject.toml although uv add succeeded" for n, r in zip(names, results)
               if r["code"] == 0 and n not in text]
        lock = (p / "uv.lock").read_text() if (p / "uv.lock").exists() else ""
        bad += [f"{n} is not in uv.lock" for n in names if n in text and f'name = "{n}"' not in lock]
        return bad + check_env(p / ".venv/bin/python", "")
    return check


@case("uv add rich beside uv add requests in one project")
def uv_add_two(w, d):
    env = w.env(d / "cache")
    p = uv_project(d / "a", ["django==5.2.*"])
    w.must([w.bin("uv"), "sync"], p, env)
    return Step(([w.bin("uv"), "add", "rich"], p, env), ([w.bin("uv"), "add", "requests"], p, env),
                uv_add_check(w, p, ["rich", "requests"]), delay=0.2)


@case("uv run pytest while uv sync changes a package's version in the same project")
def uv_sync_beside_pytest(w, d):
    env = w.env(d / "cache")
    p = uv_project(d / "a", ["django==5.1.*"])
    w.must([w.bin("uv"), "sync"], p, env)
    (p / "test_x.py").write_text(TESTS)
    b = [w.bin("uv"), "add", "django==5.2.*"]
    return Step(([w.bin("uv"), "run", "pytest", "-q", "test_x.py"], p, env), (b, p, env),
                lambda r: check_env(p / ".venv/bin/python", "import django"), delay=1.0)


@case("uv run pytest beside uv sync --no-dev in the same project")
def uv_sync_nodev_beside_pytest(w, d):
    env = w.env(d / "cache")
    p = uv_project(d / "a", ["django==5.1.*"])
    w.must([w.bin("uv"), "sync"], p, env)
    (p / "test_x.py").write_text(TESTS)
    return Step(([w.bin("uv"), "run", "pytest", "-q", "test_x.py"], p, env), ([w.bin("uv"), "sync", "--no-dev"], p, env),
                delay=1.0)


@case("the fix: the second uv with its own UV_PROJECT_ENVIRONMENT")
def uv_own_environment(w, d):
    env = w.env(d / "cache")
    p = uv_project(d / "a", ["django==5.1.*"])
    w.must([w.bin("uv"), "sync"], p, env)
    (p / "test_x.py").write_text(TESTS)
    other = dict(env, UV_PROJECT_ENVIRONMENT=".venv-two")
    return Step(([w.bin("uv"), "run", "pytest", "-q", "test_x.py"], p, env), ([w.bin("uv"), "sync", "--no-dev"], p, other),
                lambda r: check_env(p / ".venv/bin/python", "import django"), delay=1.0)


@case("uv pip install of two versions of the same packages into one environment")
def uv_pip_same_venv(w, d):
    env = w.env(d / "cache")
    p = w.venv(d / "a", env)
    a = [w.bin("uv"), "pip", "install", "--python", p, "urllib3<2", "django==5.1.*", "rich"]
    b = [w.bin("uv"), "pip", "install", "--python", p, "urllib3>=2", "django==5.2.*", "sqlalchemy"]
    return Step((a, d, env), (b, d, env), lambda r: check_env(p, "import urllib3, django, rich, sqlalchemy"), delay=0.2)


# ---------------------------------------------------------------- Poetry

def poetry_project(w, path, deps):
    path.mkdir()
    (path / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "1.0"\nrequires-python = ">=3.13,<3.14"\n'
        f"dependencies = {json.dumps(list(deps))}\n[tool.poetry]\npackage-mode = false\n"
        f'[[tool.poetry.source]]\nname = "local"\nurl = "{w.index}"\npriority = "primary"\n')
    return path


@case("poetry install in two folders, one empty shared cache")
def poetry_two_folders(w, d):
    env = w.env(d / "cache")
    ps = [poetry_project(w, d / n, ["django (==5.2.20)"] + PACKAGES[1:]) for n in ("a", "b")]
    first = w.env(d / "other")
    for p in ps:
        w.must([w.bin("poetry"), "lock"], p, first)
    cmd = [w.bin("poetry"), "install"]
    return Step((cmd, ps[0], env), (cmd, ps[1], env),
                lambda r: [f"{p.name}: {x}" for p in ps for x in check_env(p / ".venv/bin/python")])


@case("poetry install twice in one folder")
def poetry_same_folder(w, d):
    env = w.env(d / "cache")
    p = poetry_project(w, d / "a", PACKAGES)
    w.must([w.bin("poetry"), "lock"], p, env)
    cmd = [w.bin("poetry"), "install"]
    return Step((cmd, p, env), (cmd, p, env), lambda r: check_env(p / ".venv/bin/python"))


@case("poetry add rich beside poetry add requests in one project")
def poetry_add_two(w, d):
    env = w.env(d / "cache")
    p = poetry_project(w, d / "a", ["sqlparse"])
    w.must([w.bin("poetry"), "install"], p, env)

    def check(results):
        text = (p / "pyproject.toml").read_text()
        lock = (p / "poetry.lock").read_text()
        bad = [f"{n} is not in pyproject.toml although poetry add succeeded" for n, r in zip(("rich", "requests"), results)
               if r["code"] == 0 and n not in text]
        bad += [f"{n} is not in poetry.lock" for n in ("rich", "requests") if n in text and f'name = "{n}"' not in lock]
        code, out = w.run([w.bin("poetry"), "check"], p, env)
        return bad + check_env(p / ".venv/bin/python", "") + ([f"poetry check: {out.strip()[:200]}"] if code else [])
    return Step(([w.bin("poetry"), "add", "rich"], p, env), ([w.bin("poetry"), "add", "requests"], p, env), check)


# ---------------------------------------------------------------- pytest

def test_project(path, files=30, fail=()):
    path.mkdir(exist_ok=True)
    (path / "lib").mkdir()
    (path / "lib/__init__.py").write_text("")
    for i in range(files):
        (path / f"lib/m{i}.py").write_text(f"def f(x):\n    if x > {i}:\n        return x\n    return {i}\n")
        (path / f"test_m{i}.py").write_text(
            f"import os, time\nfrom lib.m{i} import f\n\ndef test_low():\n    time.sleep(0.05)\n    assert f(-1) == {i}\n\n"
            f"def test_high(tmp_path, data):\n    p = tmp_path / 'x'\n    p.write_text(str(os.getpid()))\n    time.sleep(0.05)\n"
            f"    assert p.read_text() == str(os.getpid()) and data.read_text() == str(os.getpid()) and f(99) == {98 if i in fail else 99}\n")
    (path / "conftest.py").write_text(       # one file for the whole run, as many suites have
        "import os, pytest\n\n@pytest.fixture(scope='session')\ndef data(tmp_path_factory):\n"
        "    p = tmp_path_factory.mktemp('data') / 'd'\n    p.write_text(str(os.getpid()))\n    return p\n")
    (path / "pyproject.toml").write_text("[tool.pytest.ini_options]\npythonpath = ['.']\n")
    return path


def passed(results, n):
    return [f"{r['name']}: not {n} passed: {r['out'].strip().splitlines()[-1][:160]}" for r in results
            if r["code"] == 0 and f"{n} passed" not in r["out"]]


@case("pytest in two folders")
def pytest_two_folders(w, d):
    env = w.env(d / "cache")
    ps = [test_project(d / n) for n in ("a", "b")]
    cmd = [w.bin("pytest"), "-q"]
    return Step((cmd, ps[0], env), (cmd, ps[1], env), lambda r: passed(r, 60))


@case("pytest twice in one folder")
def pytest_same_folder(w, d):
    env = w.env(d / "cache")
    p = test_project(d / "a")
    cmd = [w.bin("pytest"), "-q"]
    return Step((cmd, p, env), (cmd, p, env), lambda r: passed(r, 60))


@case("pytest twice in one folder with the same --basetemp")
def pytest_same_basetemp(w, d):
    env = w.env(d / "cache")
    p = test_project(d / "a")
    cmd = [w.bin("pytest"), "-q", f"--basetemp={d / 'base'}"]
    return Step((cmd, p, env), (cmd, p, env), lambda r: passed(r, 60))


@case("the fix: pytest twice with a --basetemp each")
def pytest_own_basetemp(w, d):
    env = w.env(d / "cache")
    p = test_project(d / "a")
    cmd = [[w.bin("pytest"), "-q", f"--basetemp={d / n}"] for n in ("base-a", "base-b")]
    return Step((cmd[0], p, env), (cmd[1], p, env), lambda r: passed(r, 60))


def lastfailed(w, d, own):
    env = w.env(d / "cache")
    p = test_project(d / "a", fail=(2, 20))
    halves = [[f"test_m{i}.py" for i in r] for r in (range(15), range(15, 30))]
    cmd = [[w.bin("pytest"), "-q", *h, *(["-o", f"cache_dir=.cache-{n}"] if own else [])] for n, h in enumerate(halves)]

    def check(results):
        found = set()
        for name in ((".cache-0", ".cache-1") if own else (".pytest_cache",)):
            f = p / name / "v/cache/lastfailed"
            found |= set(json.loads(f.read_text())) if f.exists() else set()
        want = {"test_m2.py::test_high", "test_m20.py::test_high"}
        return [f"--lf forgets {', '.join(sorted(want - found))}"] if want - found else []
    s = Step((cmd[0], p, env), (cmd[1], p, env), check)
    s.expect = 1
    return s


@case("two halves of the tests in one folder, one failure each: does --lf know both?")
def pytest_lastfailed(w, d):
    return lastfailed(w, d, False)


@case("the fix: the same with -o cache_dir=... each")
def pytest_lastfailed_own_cache(w, d):
    return lastfailed(w, d, True)


def coverage(w, d, own, extra=()):
    env = w.env(d / "cache")
    p = test_project(d / "a")
    cmd = [w.bin("pytest"), "-q", "--cov=lib", *extra]
    envs = [dict(env, COVERAGE_FILE=f".coverage.{n}") if own else env for n in "ab"]

    def check(results):
        bad = passed(results, 60)
        for r in results:
            total = re.search(r"^TOTAL.*?(\d+)%", r["out"], re.M)
            if r["code"] == 0 and (not total or total.group(1) != "100"):
                bad.append(f"{r['name']}: coverage {total.group(1) + '%' if total else 'missing'} instead of 100%")
        return bad
    return Step((cmd, p, envs[0]), (cmd, p, envs[1]), check)


@case("pytest --cov twice in one folder")
def pytest_cov_same_folder(w, d):
    return coverage(w, d, False)


@case("pytest --cov -n 2 (xdist) twice in one folder")
def pytest_cov_xdist_same_folder(w, d):
    return coverage(w, d, False, ("-n", "2"))


@case("the fix: pytest --cov -n 2 with a COVERAGE_FILE each")
def pytest_cov_xdist_own_file(w, d):
    return coverage(w, d, True, ("-n", "2"))


@case("the fix: pytest --cov with a COVERAGE_FILE each")
def pytest_cov_own_file(w, d):
    return coverage(w, d, True)


# ---------------------------------------------------------------- mypy

def typed_project(path, files=150, wrong=()):
    path.mkdir()
    (path / "app").mkdir()
    (path / "app/__init__.py").write_text("")
    for i in range(files):
        use = f"from app.m{i - 1} import C{i - 1}, f{i - 1}\n" if i else ""
        body = "\n".join(f"    def g{k}(self, x: int) -> dict[str, list[int]]:\n        return {{str(x): [x + {k}, self.v]}}" for k in range(15))
        back = f"'{i}'" if i in wrong else str(i)
        (path / f"app/m{i}.py").write_text(
            f"import asyncio, json, http.client, email.message, dataclasses\n{use}\nclass C{i}:\n    v: int = {i}\n{body}\n\n"
            f"def f{i}(x: int) -> int:\n    return {back}\n")
    return path


def verdicts(results, errors):
    text = f"Found {errors} error" if errors else "Success: no issues found"
    return [f"{r['name']}: wrong answer: {r['out'].strip()[-200:]}" for r in results if r["code"] in (0, 1) and text not in r["out"]]


def mypy(w, d, folders, wrong=(), flags=((), ()), warm=False):
    env = w.env(d / "cache")
    ps = [typed_project(d / n, wrong=wrong) for n in ("a", "b")[:folders]]
    cmd = [[w.bin("mypy"), "app", *f] for f in flags]
    if warm:
        for p in ps:
            w.must(cmd[0], p, env)
            for i in range(0, 150, 10):      # an edit between the runs, with an error in it
                with open(p / f"app/m{i}.py", "a") as f:
                    f.write("\nz: int = 'x'\n")
    errors = len(wrong) + (15 if warm else 0)

    def check(results):
        bad = verdicts(results, errors)
        for p in ps:
            code, out = w.run(cmd[0], p, env)
            bad += [f"next run alone in {p.name}: {x}" for x in verdicts([dict(name="next", code=code, out=out)], errors)]
            if code not in (0, 1):
                bad.append(f"the next run alone breaks ({code}): {out[-300:]}")
        return bad
    s = Step((cmd[0], ps[0], env), (cmd[1], ps[-1], env), check)
    s.expect = 1 if errors else 0
    return s


@case("mypy in two folders")
def mypy_two_folders(w, d):
    return mypy(w, d, 2, wrong=(3, 70))


@case("mypy twice in one folder, no cache yet")
def mypy_same_folder(w, d):
    return mypy(w, d, 1, wrong=(3, 70))


@case("mypy twice in one folder, old cache and edited files")
def mypy_same_folder_warm(w, d):
    return mypy(w, d, 1, warm=True)


@case("mypy beside mypy --strict in one folder")
def mypy_two_settings(w, d):
    return mypy(w, d, 1, wrong=(3, 70), flags=((), ("--strict",)))


@case("the fix: mypy beside mypy --strict with a --cache-dir each")
def mypy_two_settings_own_cache(w, d):
    return mypy(w, d, 1, wrong=(3, 70), flags=(("--cache-dir=.mypy-a",), ("--strict", "--cache-dir=.mypy-b")))


def daemons(folder):
    """The process numbers of Pythons that work in `folder`. (Only looks: daemons end by themselves after --timeout.)"""
    lsof = shutil.which("lsof", path="/usr/sbin:/usr/bin:/bin")
    if not lsof:
        return set()
    out = subprocess.run([lsof, "-a", "-d", "cwd", "-c", "/ython/", "-Fpn"], capture_output=True, text=True).stdout
    found, pid = set(), None
    for line in out.splitlines():
        if line[0] == "p":
            pid = int(line[1:])
        elif line[0] == "n" and line[1:].startswith(str(folder.resolve())):
            found.add(pid)
    return found


def dmypy(w, d, folders, flags=((), ()), start=False, own=False):
    env = w.env(d / "cache")
    ps = [typed_project(d / n, wrong=(3, 70)) for n in ("a", "b")[:folders]]
    status = [["--status-file", f".dmypy-{n}.json"] if own else [] for n in "ab"]
    cmd = [[w.bin("dmypy"), *s, "run", "--timeout", "45", "--", "app", *f] for s, f in zip(status, flags)]
    if start:
        w.run(cmd[0], ps[0], env)

    def check(results):
        bad = verdicts(results, 2)
        now = daemons(d)
        for p in ps:
            for s in (status if own else [[]]):
                w.run([w.bin("dmypy"), *s, "stop"], p, env)
        time.sleep(0.5)
        left = daemons(d)
        if left:
            bad.append(f"{len(now)} daemons ran, {len(left)} still there after dmypy stop")
        return bad
    s = Step((cmd[0], ps[0], env), (cmd[1], ps[-1], env), check, delay=0.3)
    s.expect = 1
    return s


@case("dmypy run in two folders")
def dmypy_two_folders(w, d):
    return dmypy(w, d, 2)


@case("dmypy run twice in one folder, no daemon yet")
def dmypy_same_folder(w, d):
    return dmypy(w, d, 1)


@case("dmypy run twice in one folder, daemon already there")
def dmypy_same_folder_started(w, d):
    return dmypy(w, d, 1, start=True)


@case("dmypy run beside dmypy run with another option in one folder, daemon already there")
def dmypy_two_settings(w, d):
    return dmypy(w, d, 1, flags=((), ("--strict",)), start=True)


@case("the fix: two settings with a --status-file each")
def dmypy_two_settings_own_status(w, d):
    return dmypy(w, d, 1, flags=((), ("--strict", "--cache-dir=.mypy-b")), own=True)


# ---------------------------------------------------------------- Ruff

def messy_project(path, files=1500):
    path.mkdir()
    body = "".join(f"def f{k}( a,b ):\n    x = {{  'a':a , 'b':b }}\n    return x\n" for k in range(40))
    for i in range(files):
        (path / f"m{i}.py").write_text(f"import os\nimport sys\nimport json\n\n{body}\nprint(json)\n")
    return path


def ruff_counts(w, p, env, results):
    """Every run must report as many errors as one alone without a cache (the number depends on Ruff's default rules)."""
    count = lambda out: re.findall(r"^Found (\d+) errors", out, re.M)
    want = count(w.run([w.bin("ruff"), "check", "--exit-zero", "--no-cache"], p, env)[1])
    return ([] if want else ["no errors found by a run alone"]) + [
        f"{x['name']}: other count" for x in results if count(x["out"]) != want]


@case("ruff check in two folders")
def ruff_two_folders(w, d):
    env = w.env(d / "cache")
    ps = [messy_project(d / n) for n in ("a", "b")]
    cmd = [w.bin("ruff"), "check", "--exit-zero"]
    return Step((cmd, ps[0], env), (cmd, ps[1], env),
                lambda r: ruff_counts(w, ps[0], env, r))


@case("ruff check twice in one folder")
def ruff_same_folder(w, d):
    env = w.env(d / "cache")
    p = messy_project(d / "a")
    cmd = [w.bin("ruff"), "check", "--exit-zero"]

    def check(results):
        code, out = w.run(cmd, p, env)
        results = [*results, dict(name="next run alone", out=out)]
        return ruff_counts(w, p, env, results)
    return Step((cmd, p, env), (cmd, p, env), check)


@case("ruff check --fix beside ruff format in one folder")
def ruff_fix_beside_format(w, d):
    env = w.env(d / "cache")
    p = messy_project(d / "a")

    def check(results):
        bad = []
        code, out = w.run([w.bin("ruff"), "check", "--no-cache"], p, env)
        if code:
            bad.append(f"fixes lost: {out.strip().splitlines()[-2:]}")
        raw = sum("def f0( a,b )" in f.read_text() for f in p.glob("m*.py"))
        if raw:
            bad.append(f"format lost in {raw} files")
        empty = sum(f.stat().st_size == 0 for f in p.glob("m*.py"))
        if empty:
            bad.append(f"{empty} files are empty")
        return bad
    return Step(([w.bin("ruff"), "check", "--fix"], p, env), ([w.bin("ruff"), "format"], p, env), check, delay=0.05)


# ---------------------------------------------------------------- tox and nox

def tox_project(path):
    test_project(path, files=15)
    (path / "tox.ini").write_text(
        "[tox]\nskipsdist = true\nenvlist = py\n[testenv]\npass_env = PIP_*\ndeps =\n    pytest\n    django==5.2.*\ncommands = pytest -q\n")
    (path / "noxfile.py").write_text(
        "import nox\n\n@nox.session\ndef tests(session):\n    session.install('pytest', 'django==5.2.*')\n    session.run('pytest', '-q')\n")
    return path


@case("tox twice in one folder, no environment yet")
def tox_same_folder(w, d):
    env = w.env(d / "cache")
    p = tox_project(d / "a")
    cmd = [w.bin("tox"), "-e", "py"]
    return Step((cmd, p, env), (cmd, p, env), lambda r: passed(r, 30))


@case("the fix: tox with a --workdir each")
def tox_own_workdir(w, d):
    env = w.env(d / "cache")
    p = tox_project(d / "a")
    cmd = [[w.bin("tox"), "--workdir", d / n, "-e", "py"] for n in ("tox-a", "tox-b")]
    return Step((cmd[0], p, env), (cmd[1], p, env), lambda r: passed(r, 30))


@case("nox twice in one folder")
def nox_same_folder(w, d):
    env = w.env(d / "cache")
    p = tox_project(d / "a")
    cmd = [w.bin("nox"), "-s", "tests"]
    return Step((cmd, p, env), (cmd, p, env), lambda r: passed(r, 30))


@case("the fix: nox with an --envdir each")
def nox_own_envdir(w, d):
    env = w.env(d / "cache")
    p = tox_project(d / "a")
    cmd = [[w.bin("nox"), "--envdir", d / n, "-s", "tests"] for n in ("nox-a", "nox-b")]
    return Step((cmd[0], p, env), (cmd[1], p, env), lambda r: passed(r, 30))


# ---------------------------------------------------------------- running a case

def one_round(w, name, together, delay=0.0, keep=False):
    make = CASES[name][0]
    folder = w.new(name)
    step = make(w, folder)
    results, begin = [], time.monotonic()

    def start(i):
        command, cwd, env = step.commands[i]
        log = open(folder / f"out-{i}.txt", "w+")
        t = time.monotonic()
        return subprocess.Popen([str(c) for c in command], cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT), log, t

    def finish(i, started):
        process, log, t = started
        _, status, usage = os.wait4(process.pid, 0)
        process.returncode = os.waitstatus_to_exitcode(status)
        log.seek(0)
        megabytes = usage.ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
        results.append(dict(name="AB"[i], code=process.returncode, out=log.read(), mb=round(megabytes),
                            seconds=round(time.monotonic() - t, 2)))
        log.close()

    if together:
        first = start(0)
        time.sleep(delay * step.delay)
        second = start(1)
        threads = [threading.Thread(target=finish, args=(i, s)) for i, s in enumerate((first, second))]
        [t.start() for t in threads]
        [t.join() for t in threads]
        results.sort(key=lambda r: r["name"])
    else:
        finish(0, start(0))
        finish(1, start(1))
    seconds = round(time.monotonic() - begin, 2)
    expect = getattr(step, "expect", 0)
    problems = [f"{r['name']} ends with {r['code']}" for r in results if r["code"] != expect]
    problems += step.check(results)
    if not keep:
        w.remove(folder)
    return dict(seconds=seconds, delay=round(delay * step.delay, 2), problems=problems,
                wrong=bool(problems) and all(r["code"] == expect for r in results),
                runs=[dict(r, out=r["out"][-2500:] if problems else r["out"][-300:]) for r in results])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="*")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--control", type=int, default=3, help="rounds one after the other")
    parser.add_argument("--root", type=pathlib.Path)
    parser.add_argument("--tools", type=pathlib.Path, help="an environment that already has the tools")
    parser.add_argument("--wheels", type=pathlib.Path, help="a folder that already has the packages")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--json", type=pathlib.Path)
    parser.add_argument("--keep", action="store_true", help="keep the folder of each round")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    if args.list:
        for name, (_, text) in CASES.items():
            print(f"{name:32} {text}")
        return
    names = list(CASES) if args.all else args.cases
    unknown = [n for n in names if n not in CASES]
    if unknown or not names:
        parser.error(f"unknown: {unknown}; see --list" if unknown else "name a case, or --all; see --list")
    random.seed(args.seed)
    if args.root:
        args.root.mkdir(parents=True, exist_ok=True)
        if any(args.root.iterdir()) and not (args.root / MARK).is_file():
            parser.error(f"{args.root} is not empty and was not made by this script")
        root = args.root.resolve()
    else:
        root = pathlib.Path(tempfile.mkdtemp(prefix="python-together-")).resolve()
    (root / MARK).touch()
    tools = args.tools or root / "tools"
    wheels = args.wheels or root / "wheels"
    if not (tools / "bin/uv").exists():
        subprocess.run([sys.executable, "-m", "venv", tools], check=True)
        subprocess.run([tools / "bin/pip", "install", "-q", "-U", *TOOLS], check=True)
    if not wheels.is_dir() or not any(wheels.glob("*.whl")):
        wheels.mkdir(exist_ok=True)
        get = [tools / "bin/pip", "download", "-q", "--only-binary", ":all:", "-d", wheels]
        subprocess.run([*get, *WHEELS], check=True)
        subprocess.run([*get, "--no-deps", *OLD_WHEELS], check=True)
    server = serve(wheels, args.port)
    world = World(root, tools.absolute(), wheels, args.port)
    report = {"system": f"{platform.platform()}, Python {platform.python_version()}", "cases": {}}
    if args.json and args.json.exists():
        report = json.loads(args.json.read_text())
    for name in names:
        try:
            control = [one_round(world, name, False, keep=args.keep) for _ in range(args.control)]
            rounds = [one_round(world, name, True, 0 if i % 2 == 0 else random.random(), args.keep)
                      for i in range(args.rounds)]
        except (SystemExit, subprocess.TimeoutExpired) as problem:
            print(f"{name}: not measured: {problem}", flush=True)
            continue
        middle = lambda rs: sorted(r["seconds"] for r in rs)[len(rs) // 2] if rs else None
        bad = [r for r in rounds if r["problems"]]
        entry = dict(text=CASES[name][1], rounds=len(rounds), bad=len(bad), success_but_wrong=sum(r["wrong"] for r in bad),
                     control_bad=sum(bool(r["problems"]) for r in control), seconds_after_each_other=middle(control),
                     seconds_together=middle(rounds), control=control, together=rounds)
        report["cases"][name] = entry
        print(f"{name}: {len(bad)} of {len(rounds)} bad ({entry['success_but_wrong']} with success), "
              f"control {entry['control_bad']} of {len(control)}; {entry['seconds_after_each_other']} s one after the other, "
              f"{entry['seconds_together']} s together", flush=True)
        kinds = {}
        for r in bad:
            for problem in r["problems"]:
                kinds[problem] = kinds.get(problem, 0) + 1
        for problem, n in sorted(kinds.items(), key=lambda x: -x[1])[:6]:
            print(f"    {n}x {problem}", flush=True)
        if args.json:
            args.json.write_text(json.dumps(report, indent=1))
    server.shutdown()
    world.remove_short()
    world.short.rmdir()
    if not args.root and not args.keep:
        shutil.rmtree(root / "rounds", ignore_errors=True)
        print(f"Everything else is in {root}: delete it when you are done.")


if __name__ == "__main__":
    main()
