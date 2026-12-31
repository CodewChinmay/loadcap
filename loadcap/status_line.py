"""`loadcap status --line`: one short line for a status bar or a shell prompt (docs/look.md).

A prompt runs this all the time, so __main__.py comes here without loading the rest of the CLI, which takes several times as
long as Python itself. For that reason nothing of loadcap is imported here, and of the standard library only what is small: no
urllib, no argparse. It asks GET /line and nothing else, starts nothing, and whatever goes wrong is a word in the line: exit code 0.
"""
import json
import os
import socket
import sys
import time

WAIT_S = 0.5                # a prompt doesn't wait longer for an answer
MAX_BYTES = 256 * 1024
WINDOWS = os.name == "nt"
OFF, SILENT, OLD = "loadcap off", "loadcap doesn't answer", "loadcap needs a restart"


def _address():
    """-> (host, port), or ValueError"""
    given = os.environ.get("LOADCAP_URL", "").rstrip("/")       # (service.url(), without its imports)
    if not given:
        return "127.0.0.1", int(os.environ.get("LOADCAP_PORT") or 7777)
    scheme, _, rest = given.partition("://")
    host, _, port = rest.partition(":")
    if scheme != "http" or "/" in rest:
        raise ValueError(given)
    return host, int(port or 80)


def _ask():
    """-> (HTTP status, body) of GET /line. The whole answer has WAIT_S."""
    host, port = _address()
    until = time.monotonic() + WAIT_S
    try:
        s = socket.create_connection((host, port), timeout=WAIT_S)
    except socket.timeout:
        # Windows asks a port where nobody listens again and again, for 2 s, before it says so. Where a program does listen on
        # this machine, Windows itself takes the connection at once, however busy the program is.
        if WINDOWS and (host == "localhost" or host.startswith("127.")):
            raise ConnectionRefusedError()
        raise
    with s:
        s.sendall(("GET /line HTTP/1.0\r\nHost: %s:%d\r\n\r\n" % (host, port)).encode("ascii"))
        raw = b""
        while len(raw) <= MAX_BYTES:
            s.settimeout(max(0.001, until - time.monotonic()))
            more = s.recv(65536)
            if not more:
                break
            raw += more
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(None, 2)[1]), body


def _project(path):
    """The repository that a folder is in (all its worktrees are one), or the folder itself."""
    path = top = os.path.realpath(path)
    while not os.path.exists(os.path.join(top, ".git")):
        if os.path.dirname(top) == top:
            return path
        top = os.path.dirname(top)
    dot = os.path.join(top, ".git")
    if os.path.isfile(dot):         # a worktree or a submodule: "gitdir: <folder>"
        with open(dot, encoding="utf-8", errors="replace") as f:
            main, worktree, _ = os.path.join(top, f.read(4096).partition("gitdir:")[2].strip()).partition("/.git/worktrees/")
        return os.path.realpath(main) if worktree else top
    return top


def _here(waiting, cwd):
    """The first place in the queue of a job from the project of that folder, or None."""
    try:
        here = _project(cwd or os.getcwd()) if waiting else None
        return min([w["position"] for w in waiting if w["cwd"] and w["position"] and _project(w["cwd"]) == here], default=None)
    except OSError:         # (the folder is gone)
        return None


def _nth(n):
    return "%d%s" % (n, "th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


def words(d, cwd=None):
    """The line, from the answer to GET /line. cwd: whose project it is about, without one the folder we are in."""
    waiting = len(d["waiting"])
    parts = ["%d %s" % (n, what) for n, what in ((d["running"], "running"), (waiting, "waiting"), (d["paused"], "paused")) if n]
    if not parts:
        return "loadcap idle"
    place = _here(d["waiting"], cwd)
    asked, cap = d["ram_gb"]
    # At 128 GB a 1 MB change can disappear at six significant digits.
    ram = "%g/%g" % (asked, cap)
    if asked != cap and "%g" % asked == "%g" % cap:
        ram = "%.9g/%.9g" % (asked, cap)
    return "loadcap %s%s \u00b7 %g/%g cores \u00b7 %s GB" % (
        ", ".join(parts), " (this project: %s)" % _nth(place) if place else "", d["cores"][0], d["cores"][1], ram)


def line(cwd=None):
    try:
        status, body = _ask()
        if status == 404 and b'"detail"' not in body:       # (another program has the port)
            return OFF
        return OLD if status in (404, 500) else words(json.loads(body.decode("utf-8")), cwd)
    except ConnectionRefusedError:
        return OFF
    except Exception:
        return SILENT


def main():
    """-> exit code"""
    try:
        if not sys.stdout.isatty():         # (what reads it expects UTF-8, whatever the locale or Windows says)
            sys.stdout.reconfigure(encoding="utf-8")
        print(line(), flush=True)
    except (OSError, ValueError, AttributeError):       # nobody reads it any more: nor what Python would still write at its end
        sys.stdout = None
    return 0
