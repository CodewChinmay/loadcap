"""How long a short test waits when it arrives behind three builds and only one command may run at a time.

    python bench/short_test.py [--rounds 5]

Three "builds" of 10 seconds start together, and a second later a "test" of 2 seconds. Four ways: all at once, behind one lock file
(`lockf` on macOS, `flock` on Linux), through loadcap, and through loadcap with `--priority 1` for the test.
The jobs only sleep. So this says who waits for whom, not how fast a build is. Run it on a quiet machine: on an overloaded one
loadcap itself answers late, and its times grow.
loadcap runs as a coordinator of its own (temporary home, port 7882) that lets one job run at a time.
The result is written to bench/results/short-test-<time>.json.
"""
import argparse
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request

from bench import HERE, ROOT, machine

WAYS = ("at-once", "lock-file", "loadcap", "loadcap-priority")
BUILD_S, TEST_S = 10, 2


def batch(way, env, home):
    """-> seconds from its own start until each command had ended"""
    def start(seconds, test=False):
        job = ["sleep", str(seconds)]
        if way == "lock-file":
            lock = ["lockf", "-k"] if shutil.which("lockf") else ["flock"]
            job = lock + [os.path.join(home, "heavy.lock")] + job
        elif way != "at-once":
            first = ["--priority", "1"] if test and way == "loadcap-priority" else []
            job = [sys.executable, "-m", "loadcap", "run", "-q", "--cpu", "1", "--ram", "0.1"] + first + ["--"] + job
        return time.time(), subprocess.Popen(job, cwd=home, env=env)

    first = time.time()
    jobs = [start(BUILD_S) for _ in range(3)]
    time.sleep(1)
    jobs.append(start(TEST_S, test=True))
    ended = {}
    while len(ended) < len(jobs):
        for i, (began, p) in enumerate(jobs):
            if i not in ended and p.poll() is not None:
                if p.returncode:
                    sys.exit("a job ended with exit code %d" % p.returncode)
                ended[i] = (time.time() - began, time.time())
        time.sleep(0.02)
    return {"way": way, "test_s": round(ended[3][0], 2), "builds_s": sorted(round(ended[i][0], 2) for i in range(3)),
            "all_s": round(max(at for _, at in ended.values()) - first, 2)}


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--rounds", type=int, default=5)
    p.add_argument("--port", type=int, default=7882)
    a = p.parse_args()
    with socket.socket() as s:          # (a loadcap that is already there would answer, and get this benchmark's settings)
        if a.port == 7777 or s.connect_ex(("127.0.0.1", a.port)) == 0:
            sys.exit("refusing: port %d is in use or is the port of your own loadcap; choose another with --port" % a.port)
    out = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "machine": machine(), "rounds": a.rounds,
           "commit": subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, stdout=subprocess.PIPE, text=True).stdout.strip(),
           "build_s": BUILD_S, "test_s": TEST_S, "load_before": os.getloadavg(), "batches": []}
    with tempfile.TemporaryDirectory(prefix="loadcap-bench-") as home:
        env = {k: v for k, v in os.environ.items() if not k.startswith("LOADCAP_")}
        env.update(HOME=home, LOADCAP_HOME=home, LOADCAP_PORT=str(a.port), LOADCAP_NO_SLEEPWATCH="1", PYTHONPATH=ROOT)
        with open(os.path.join(home, "coordinator.log"), "ab") as log:
            server = subprocess.Popen([sys.executable, "-m", "loadcap.server"], cwd=home, env=env, stdout=log, stderr=log)
        try:
            for _ in range(80):
                try:
                    urllib.request.urlopen("http://127.0.0.1:%d/health" % a.port, timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.25)
            urllib.request.urlopen(urllib.request.Request(
                "http://127.0.0.1:%d/settings" % a.port, method="PUT", data=b'{"max_mac_jobs": 1}',
                headers={"Content-Type": "application/json"}), timeout=5).close()
            for i in range(a.rounds):
                for way in WAYS[i % 4:] + WAYS[:i % 4]:
                    out["batches"].append(dict(batch(way, env, home), round=i + 1))
                    print(json.dumps(out["batches"][-1]), flush=True)
                    time.sleep(2)
        finally:
            server.terminate()
            server.wait(timeout=10)
    out["load_after"] = os.getloadavg()
    for way in WAYS:
        for what in ("test_s", "all_s"):
            v = [b[what] for b in out["batches"] if b["way"] == way]
            print("%s %s: %.1f (%.1f-%.1f) s" % (way, what, statistics.median(v), min(v), max(v)))
    path = os.path.join(HERE, "results", time.strftime("short-test-%Y%m%d-%H%M%S.json"))
    with open(path, "w") as f:
        json.dump(out, f, indent=1)
    print("wrote", path)


if __name__ == "__main__":
    main()
