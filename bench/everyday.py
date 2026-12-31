"""What loadcap costs, and what taking turns changes, on a machine where everything would have fit.

    python bench/everyday.py [--rounds 5] [--runs 30] [--idle 60]

1. The time `loadcap run -- true` takes, against `true` alone, when nothing waits.
2. The CPU time and memory of an idle coordinator.
3. One agent starts three builds, and a second later another agent starts a short test. All at once, and through a loadcap that
   lets one job run at a time: oldest first (`loadcap limits --turns off`) and with turns (the default since 0.6.0).

The jobs are workload.py: one core and 0.2 GB each, 10 seconds for a build and 2 for the test. So at most four cores are busy, and the
times say who waits for whom, not how fast a compiler is.
Everything goes to a coordinator of its own (temporary home, port 7881). The result is written to bench/results/everyday-<time>.json.
"""
import argparse
import contextlib
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request

import psutil

from bench import HERE, ROOT, WORKLOAD, machine

RAM_GB, BUILD_S, TEST_S = 0.2, 10, 2
ORDERS = (("at-once", "oldest-first", "turns"), ("oldest-first", "turns", "at-once"), ("turns", "at-once", "oldest-first"))


@contextlib.contextmanager
def coordinator(port):
    """-> (its process, the environment for its clients, a function that asks its API)"""
    def ask(method, path, body):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method=method, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r)

    with socket.socket() as s:          # (a loadcap that is already there would answer, and get this benchmark's settings)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            sys.exit("refusing: something already uses port %d; choose another with --port" % port)
    with tempfile.TemporaryDirectory(prefix="loadcap-bench-") as home:
        env = {k: v for k, v in os.environ.items() if not k.startswith("LOADCAP_")}
        env.update(HOME=home, LOADCAP_HOME=home, LOADCAP_PORT=str(port), LOADCAP_NO_SLEEPWATCH="1", PYTHONPATH=ROOT)
        with open(os.path.join(home, "coordinator.log"), "ab") as log:
            server = subprocess.Popen([sys.executable, "-m", "loadcap.server"], cwd=ROOT, env=env, stdout=log, stderr=log)
        try:
            for _ in range(80):
                if server.poll() is not None:
                    sys.exit("the coordinator ended at once")
                with contextlib.suppress(OSError):
                    urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=1).close()
                    break
                time.sleep(0.25)
            yield server, env, ask
        finally:
            server.terminate()
            server.wait(timeout=10)


def added_time(runs, env):
    """[seconds, seconds of CPU time] for each run of `true`, alone and through loadcap, one after the other in turn."""
    ways = {"alone": ["true"], "loadcap": [sys.executable, "-m", "loadcap", "run", "-q", "--cpu", "1", "--ram", "0.1", "--", "true"]}
    took = {way: [] for way in ways}
    for i in range(runs + 3):
        for way, argv in ways.items():
            cpu, start = os.times(), time.perf_counter()
            subprocess.run(argv, cwd=ROOT, env=env, check=True)
            if i >= 3:              # (the first three warm up the caches)
                wall, now = time.perf_counter() - start, os.times()
                took[way].append([round(wall, 4), round(now[2] + now[3] - cpu[2] - cpu[3], 3) + 0.0])
    return took


def idle(server, seconds):
    """What the coordinator uses while nothing runs or waits."""
    p = psutil.Process(server.pid)

    def used():
        return sum(p.cpu_times()[:4])       # (with the programs it has started)
    time.sleep(10)
    before, start = used(), time.time()
    time.sleep(seconds)
    return {"cpu_ms_per_s": round((used() - before) * 1000 / (time.time() - start), 2),
            "memory_mb": round(p.memory_info().rss / 1024 ** 2, 1), "seconds": seconds}


def batch(mode, env, ask):
    """-> seconds from its own start until each command had ended"""
    if mode != "at-once":
        ask("PUT", "/settings", {"max_mac_jobs": 1, "take_turns": mode == "turns"})
    agent = {who: ask("POST", "/sessions", {"name": who})["session_id"] for who in ("builder", "tester")}

    def start(who, seconds):
        job = [sys.executable, WORKLOAD, "--ram-gb", str(RAM_GB), "--seconds", str(seconds)]
        if mode != "at-once":
            job = [sys.executable, "-m", "loadcap", "run", "-q", "--session", agent[who], "--cpu", "1", "--ram", str(RAM_GB), "--"] + job
        return time.time(), subprocess.Popen(job, cwd=ROOT, env=env)

    first = time.time()
    jobs = [start("builder", BUILD_S) for _ in range(3)]
    time.sleep(1)
    jobs.append(start("tester", TEST_S))
    ended = {}
    while len(ended) < len(jobs):
        for i, (began, p) in enumerate(jobs):
            if i not in ended and p.poll() is not None:
                if p.returncode:
                    sys.exit("a job ended with exit code %d" % p.returncode)
                ended[i] = (time.time() - began, time.time())
        time.sleep(0.02)
    return {"mode": mode, "test_s": round(ended[3][0], 2), "builds_s": sorted(round(ended[i][0], 2) for i in range(3)),
            "all_s": round(max(at for _, at in ended.values()) - first, 2)}


def spread(values, unit="s", digits=1):
    return "%.*f (%.*f-%.*f) %s" % (digits, statistics.median(values), digits, min(values), digits, max(values), unit)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--rounds", type=int, default=5)
    p.add_argument("--runs", type=int, default=30)
    p.add_argument("--idle", type=float, default=60)
    p.add_argument("--port", type=int, default=7881)
    a = p.parse_args()
    if a.port == 7777:
        p.error("7777 is the port of your own loadcap")
    if psutil.virtual_memory().available < 12 * 1024 ** 3:
        sys.exit("refusing: with less than 12 GB available, loadcap could hold jobs back for memory, which is another test")
    out = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "machine": machine(), "params": vars(a), "nice": os.nice(0),
           "commit": subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, stdout=subprocess.PIPE, text=True).stdout.strip(),
           "load_before": os.getloadavg(), "swap_mb_before": round(psutil.swap_memory().used / 1024 ** 2), "batches": []}
    with coordinator(a.port) as (server, env, ask):
        out["added"] = added_time(a.runs, env)
        out["idle"] = idle(server, a.idle)
        for i in range(a.rounds):
            for mode in ORDERS[i % 3]:
                out["batches"].append(dict(batch(mode, env, ask), round=i + 1))
                print(json.dumps(out["batches"][-1]), flush=True)
                time.sleep(2)
    out.update(load_after=os.getloadavg(), swap_mb_after=round(psutil.swap_memory().used / 1024 ** 2))
    for way, took in out["added"].items():
        print("true, %s: %s, CPU time %s" % (way, spread([t * 1000 for t, _ in took], "ms", 0), spread([c * 1000 for _, c in took], "ms", 0)))
    print("idle: %(cpu_ms_per_s)s ms of CPU time per second, %(memory_mb)s MB" % out["idle"])
    for mode in ORDERS[0]:
        got = [b for b in out["batches"] if b["mode"] == mode]
        if got:             # (--rounds 0: only the first two parts)
            print("%s: test %s, everything %s" % (mode, spread([b["test_s"] for b in got]), spread([b["all_s"] for b in got])))
    path = os.path.join(HERE, "results", time.strftime("everyday-%Y%m%d-%H%M%S.json"))
    with open(path, "w") as f:
        json.dump(out, f, indent=1)
    print("wrote", path)


if __name__ == "__main__":
    main()
