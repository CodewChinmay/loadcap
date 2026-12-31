#!/usr/bin/env python3
"""What happens to the tokens of a shared jobserver when one of the builds that use it is stopped?

    python lost_tokens.py FOLDER [ANOTHER_MAKE]     # for each of make, cargo and ninja that is on the PATH; writes FOLDER/lost_tokens.json

One jobserver with 7 tokens (so 8 jobs), one build with 20 jobs that only sleep. When all 8 run, the whole process group of the build gets
SIGINT, SIGTERM or SIGKILL. When it has ended, the tokens that are back in the jobserver are counted. macOS and Linux.
"""
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time

TOKENS, JOBS = 7, 20


def files(top):
    os.makedirs(top, exist_ok=True)
    mark = 'touch "$$MARKS/%s"; exec sleep 30'
    with open(os.path.join(top, "Makefile"), "w") as f:
        names = " ".join("j%d" % i for i in range(JOBS))
        f.write("all: %s\n.PHONY: all %s\n%s: ; @%s\n" % (names, names, names, mark % "$@"))
    with open(os.path.join(top, "build.ninja"), "w") as f:
        f.write("rule wait\n  command = touch \"$$MARKS/$out\"; exec sleep 30\n")
        f.write("".join("build j%d: wait\n" % i for i in range(JOBS)))
    os.makedirs(os.path.join(top, "src"), exist_ok=True)
    with open(os.path.join(top, "Cargo.toml"), "w") as f:
        f.write('[package]\nname = "many"\nversion = "0.1.0"\nedition = "2021"\n[workspace]\nmembers = ["c*"]\n')
    open(os.path.join(top, "src", "lib.rs"), "w").close()
    for i in range(JOBS):
        d = os.path.join(top, "c%d" % i)
        os.makedirs(os.path.join(d, "src"), exist_ok=True)
        open(os.path.join(d, "src", "lib.rs"), "w").close()
        with open(os.path.join(d, "Cargo.toml"), "w") as f:
            f.write('[package]\nname = "c%d"\nversion = "0.1.0"\nedition = "2021"\n' % i)
        with open(os.path.join(d, "build.rs"), "w") as f:
            f.write('fn main() { std::fs::write(format!("{}/c%d", std::env::var("MARKS").unwrap()), "").unwrap(); '
                    'std::thread::sleep(std::time::Duration::from_secs(30)); }\n' % i)


def one(top, cmd, sig, fifo):
    marks = os.path.join(top, "marks-%d" % time.time_ns())
    os.makedirs(marks)
    if fifo:
        path = os.path.join(marks, "pool")
        os.mkfifo(path)
        r = w = os.open(path, os.O_RDWR)
        auth = "--jobserver-auth=fifo:" + path
    else:
        r, w = os.pipe()
        auth = "--jobserver-fds=%d,%d" % (r, w)
    os.write(w, b"+" * TOKENS)
    env = dict(os.environ, MARKS=marks, MAKEFLAGS=" -j %s" % auth, CARGO_TARGET_DIR=os.path.join(top, "target"), CARGO_NET_OFFLINE="true")
    p = subprocess.Popen(cmd, cwd=top, env=env, pass_fds=() if fifo else (r, w), start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    seen, end = 0, time.time() + 60
    while time.time() < end and p.poll() is None and seen <= TOKENS:
        seen = len([n for n in os.listdir(marks) if n != "pool"])
        time.sleep(0.05)
    time.sleep(0.5)
    seen = len([n for n in os.listdir(marks) if n != "pool"])
    os.killpg(p.pid, sig)
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        pass
    for _ in range(100):                       # what the signal missed, and what ignores it
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            break
        time.sleep(0.01)
    p.wait()
    time.sleep(0.2)
    os.set_blocking(r, False)
    try:
        back = len(os.read(r, 100))
    except BlockingIOError:
        back = 0
    for fd in {r, w}:
        os.close(fd)
    return {"jobs at once": seen, "tokens back": back, "exit": p.returncode}


def main():
    top = os.path.realpath(sys.argv[1])
    files(top)
    result = {"system": platform.platform(), "date": time.strftime("%Y-%m-%d", time.gmtime()), "tokens": TOKENS, "tools": {}}
    tools = [("make", ["make"], False), ("cargo", ["cargo", "build", "--workspace"], False), ("ninja", ["ninja"], True)]
    tools += [("another make", [os.path.realpath(make)], False) for make in sys.argv[2:3]]
    for name, cmd, fifo in tools:
        if not shutil.which(cmd[0]):
            continue
        version = subprocess.run([cmd[0], "--version"], stdout=subprocess.PIPE).stdout.decode().splitlines()[0]
        row = result["tools"][name] = {"version": version}
        for sig in ("SIGINT", "SIGTERM", "SIGKILL"):
            row[sig] = [one(top, cmd, getattr(signal, sig), fifo) for _ in range(3)]
            print("%-12s %-8s tokens back: %s of %d (jobs at once: %s; exit %s)" % (
                name, sig, "/".join(str(x["tokens back"]) for x in row[sig]), TOKENS, "/".join(str(x["jobs at once"]) for x in row[sig]),
                "/".join(str(x["exit"]) for x in row[sig])), flush=True)
    with open(os.path.join(top, "lost_tokens.json"), "w") as f:
        json.dump(result, f, indent=1)


if __name__ == "__main__":
    main()
