"""What the tests of `loadcap run` share: real runs with an isolated coordinator. (made_up.py: a Core on a made-up machine.)"""
import json
import os
import sys
import time
import urllib.request

import psutil

from loadcap import run_endings

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RUN = [sys.executable, "-c", "import sys; sys.path.insert(0, %r); from loadcap.cli import main; main()" % ROOT, "run"]


def ask(inst, method, path, body=None):
    """What the coordinator of this Instance answers."""
    r = urllib.request.Request(inst.url + path, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json"},
                               method=method)
    with urllib.request.urlopen(r, timeout=10) as answer:
        return json.loads(answer.read().decode())


def until(f, what="it", seconds=45):
    """-> what f() says, once that is something. what: words, or a function that finds them when it never happens."""
    end = time.time() + seconds
    while time.time() < end:
        got = f()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError("waited %d s for %s" % (seconds, what() if callable(what) else what))


def own_words(err):
    """stderr of a command that fails, for a test that compares all of it: without the line that memory ran out meanwhile. Linux counts
    that for the whole computer, and tests that run beside this one make it happen on purpose (test_max_ram.py)."""
    return "".join(l for l in err.splitlines(True) if not l.startswith(run_endings.PART_BY_SYSTEM.partition("(")[0]))


def cmdline(process):
    """The command line of a psutil.Process. [] for one that can't be read at the moment: it is just starting, or has just ended."""
    try:
        return process.cmdline()
    except psutil.Error:
        return []


def gone(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
