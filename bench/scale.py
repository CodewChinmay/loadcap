"""How fast is loadcap with a long history and a long queue? Prints milliseconds per command and per request.

    python bench/scale.py [--jobs 50000] [--days 90] [--waiting 200] [--agents 40] [--port N] [--rounds 7] [--seconds 20] [--json FILE]

It starts a coordinator of its own in a temporary folder (tests/instance.py), runs one real job, and copies that job's rows
until the history has --jobs jobs over --days days. Then two real `loadcap run` hold the machine (`sleep`, nothing heavy),
and one process plays the --waiting other ones: it registers them as `loadcap run` does and asks for GET /leases as often.
"""
import argparse
import hashlib
import http.client
import json
import os
import random
import sqlite3
import statistics
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]
import psutil  # noqa: E402
from instance import Instance  # noqa: E402
from loadcap import process_id  # noqa: E402

NAMES = ("npm run build", "npm test", "cargo test", "pytest -q", "go test ./...", "swift build", "npx tsc --noEmit", "make -j8")


def ask(port, method, path, body=None, timeout=60):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        if r.status >= 400:
            raise RuntimeError("%s %s: %d %s" % (method, path, r.status, raw[:200]))
        return raw
    finally:
        c.close()


def cli(inst, *args, **kw):
    return subprocess.run([sys.executable, "-m", "loadcap"] + list(args), env=inst.env(CLAUDE_CODE_SESSION_ID=kw.get("agent", "a")),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)


def write_history(path, jobs, days):
    """Copies of the rows that one finished `loadcap run` left behind."""
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    job = dict(db.execute("SELECT * FROM jobs WHERE state='finished'").fetchone())
    rows = [("sessions", "id", [dict(db.execute("SELECT * FROM sessions WHERE id=?", (job["session_id"],)).fetchone())]), ("jobs", "id", [job])]
    for table, column in (("leases", "job_id"), ("events", "session_id"), ("outbox", "session_id")):
        value = job["id"] if column == "job_id" else job["session_id"]
        rows.append((table, column, [dict(r) for r in db.execute("SELECT * FROM %s WHERE %s=?" % (table, column), (value,))]))
    now, rnd = time.time(), random.Random(1)
    db.execute("BEGIN")
    for n in range(jobs):
        back = days * 86400.0 * (jobs - n) / jobs + 3600
        shift = now - back - job["created_at"]
        ids = {job["id"]: "j_old%d" % n, job["session_id"]: "s_old%d" % n}
        for table, _column, its in rows:
            if table == "leases" and back > 30 * 86400 or table == "outbox" and back > 14 * 86400:      # (housekeeping deletes them)
                continue
            for r in its:
                new = {k: ids.get(v, v) for k, v in r.items() if not (k == "id" and table in ("events", "outbox"))}
                if table == "leases":
                    new["id"] = "l_old%d" % n
                for k, v in new.items():
                    if v and (k.endswith("_at") or k in ("last_heartbeat", "running_since")) and isinstance(v, float) and v > 1e9:
                        new[k] = v + shift
                if table == "jobs":
                    new.update(label=rnd.choice(NAMES), cwd="/work/project-%d" % (n % 12), waiter_pid=1, pid=None)
                db.execute("INSERT INTO %s (%s) VALUES (%s)" % (table, ",".join(new), ",".join("?" * len(new))), list(new.values()))
    db.execute("COMMIT")
    db.close()


class Waiters(object):
    """Many waiting `loadcap run`, as the coordinator sees them, played by the threads of this process."""

    def __init__(self, port, n, agents):
        self.port, self.over, self.took, self.failed = port, threading.Event(), [], 0
        self.leases, me = [], process_id.myself()
        for i in range(n):
            name = NAMES[i % len(NAMES)]
            s = json.loads(ask(port, "POST", "/sessions", {"name": "project-%d" % (i % 12), "task": name, "priority": 2, "cwd": "/work/project-%d" % (i % 12)}))["session_id"]
            j = json.loads(ask(port, "POST", "/jobs", {"session_id": s, "backend": "mac", "label": name, "named": True, "waiter": me, "claims": True,
                                                         "cwd": "/work/project-%d" % (i % 12)}))["job_id"]
            agent = hashlib.sha256(b"%d" % (i % agents)).hexdigest()[:32]
            ask(port, "POST", "/leases", {"session_id": s, "job_id": j, "backend": "mac", "cpu_cores": 4, "ram_gb": 2, "agent": agent, "guessed": ["cpu_cores", "ram_gb"]})
            self.leases.append(s)
        self.threads = [threading.Thread(target=self.wait, args=(i,), daemon=True) for i in range(n)]
        for t in self.threads:
            t.start()

    def wait(self, i):
        self.over.wait(random.random() * 2)
        beat = time.time() + random.random() * 20
        while not self.over.is_set():
            t = time.perf_counter()
            try:
                ask(self.port, "GET", "/leases", timeout=10)
                if time.time() > beat:
                    beat = time.time() + 20
                    ask(self.port, "POST", "/sessions/%s/heartbeat" % self.leases[i], {"keepalive": True, "holding": "x"}, timeout=5)
            except Exception:
                self.failed += 1
            self.took.append(time.perf_counter() - t)
            self.over.wait(2.0)

    def end(self):
        self.over.set()
        for t in self.threads:
            t.join(15)


def watch(port, over, seen):
    """An open dashboard: it reads everything that comes."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.request("GET", "/stream", headers={"Accept": "text/event-stream"})
    r = c.getresponse()
    while not over.is_set():
        line = r.readline()
        seen["bytes"] += len(line)
        seen["states"] += line.startswith(b"event: state")
    c.close()


def timed(fn, rounds):
    out = []
    for _ in range(rounds):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
    return {"median": round(statistics.median(out)), "worst": round(max(out))}


HOOK = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "a", "cwd": ROOT, "tool_input": {"command": "cargo build"}})


def measure(inst, rounds, queued):
    port, out = inst.port, {}
    for path in ("/health", "/line", "/leases", "/leases/ahead?cpu_cores=4&ram_gb=4&guessed=1", "/state", "/jobs?state=finished&limit=50", "/report?days=7",
                 "/report?days=7&short=1", "/settings", "/disk", "/prometheus"):
        size = len(ask(port, "GET", path))
        out["GET " + path] = dict(timed(lambda: ask(port, "GET", path), rounds), kb=round(size / 1024.0, 1))
    hook = [sys.executable, os.path.join(ROOT, "loadcap", "agents", "hooks", "pre_tool_use.py")]
    for name, args in (("--version", ["--version"]), ("status", ["status"]), ("status --line", ["status", "--line"]), ("status --json", ["status", "--json"]), ("top", ["top", "--once"]),
                       ("limits", ["limits"]), ("report", ["report"])) + (() if queued else (("run -- true", ["run", "--", "true"]),)):
        r = cli(inst, *args)
        if r.returncode:
            print("loadcap %s: exit code %d: %s" % (name, r.returncode, (r.stderr or r.stdout)[-300:]), file=sys.stderr)
        out["loadcap " + name] = timed(lambda: cli(inst, *args), rounds)
    env = inst.env(CLAUDE_CODE_SESSION_ID="a", PATH=stand_ins(inst.home) + os.pathsep + os.environ["PATH"])
    said = subprocess.run(hook, input=HOOK, env=env, capture_output=True, text=True).stdout
    if " run " not in said:
        print("the hook did not queue its command: %r" % said, file=sys.stderr)
    out["the agents' hook"] = timed(lambda: subprocess.run(hook, input=HOOK, env=env, capture_output=True, text=True), rounds)
    if queued:
        out["run, until it says that it waits"] = timed(lambda: until_queued(inst), rounds)
    return out


def stand_ins(home):
    """A folder with the two programs that the hook looks for. -> its path"""
    folder = os.path.join(home, "bin")
    os.makedirs(folder, exist_ok=True)
    for name, line in (("loadcap", 'exec "%s" -m loadcap "$@"' % sys.executable), ("cargo", "exit 0")):
        with open(os.path.join(folder, name), "w") as f:
            f.write("#!/bin/sh\n%s\n" % line)
        os.chmod(f.name, 0o755)
    return folder


def until_queued(inst):
    p = subprocess.Popen([sys.executable, "-m", "loadcap", "run", "--cpu", "2", "--ram", "1", "--", "true"], env=inst.env(CLAUDE_CODE_SESSION_ID="b"), stderr=subprocess.PIPE,
                         stdout=subprocess.DEVNULL, text=True)
    for line in p.stderr:
        if "queued" in line:
            break
    threading.Thread(target=lambda: (p.terminate(), p.stderr.read(), p.wait()), daemon=True).start()


def busy(inst, seconds):
    """The coordinator's own processor time, in percent of one core."""
    p = psutil.Process(inst.proc.pid)
    a, t = p.cpu_times(), time.time()
    time.sleep(seconds)
    b = p.cpu_times()
    return round((b.user + b.system - a.user - a.system) / (time.time() - t) * 100, 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name, default in (("jobs", 50000), ("waiting", 200), ("agents", 40), ("rounds", 7), ("port", 0)):
        ap.add_argument("--" + name, type=int, default=default)
    ap.add_argument("--days", type=float, default=90)
    ap.add_argument("--seconds", type=float, default=20, help="how long the coordinator's processor time is measured")
    ap.add_argument("--json")
    a = ap.parse_args()
    out, inst = {"jobs": a.jobs, "days": a.days, "waiting": a.waiting, "agents": a.agents}, Instance(port=a.port or None)
    held = []
    try:
        inst.start()
        cli(inst, "run", "--", "true")
        inst.stop()
        write_history(os.path.join(inst.home, "test.db"), a.jobs, a.days)
        t = time.time()
        inst.start()
        out["start_ms"] = round((time.time() - t) * 1000)
        out["db_mb"] = round(os.path.getsize(os.path.join(inst.home, "test.db")) / 1048576.0, 1)
        out["history"] = measure(inst, a.rounds, False)
        out["history"]["coordinator, % of a core"] = busy(inst, a.seconds)
        if a.waiting:
            half = (psutil.cpu_count() or 2) / 2.0
            held = [subprocess.Popen([sys.executable, "-m", "loadcap", "run", "--cpu", str(half), "--ram", "1", "--", "sleep", "3000"], env=inst.env(CLAUDE_CODE_SESSION_ID="h%d" % i),
                                     stderr=subprocess.DEVNULL) for i in range(2)]
            while len([l for l in json.loads(ask(inst.port, "GET", "/leases")) if l["status"] == "granted"]) < 2:
                time.sleep(0.5)
            t = time.time()
            waiters = Waiters(inst.port, a.waiting, a.agents)
            out["to_queue_them_s"] = round(time.time() - t, 1)
            time.sleep(5)
            out["queue"] = measure(inst, a.rounds, True)
            del waiters.took[:]
            waiters.failed = 0
            out["queue"]["coordinator, % of a core"] = busy(inst, a.seconds)
            took = sorted(waiters.took)
            out["queue"]["the waiting ones' GET /leases"] = {"median": round(statistics.median(took) * 1000), "worst": round(took[-1] * 1000), "failed": waiters.failed, "n": len(took)}
            over, seen = threading.Event(), {"bytes": 0, "states": 0}
            threading.Thread(target=watch, args=(inst.port, over, seen), daemon=True).start()
            time.sleep(3)
            seen.update(bytes=0, states=0)
            out["queue"]["...with an open dashboard"] = busy(inst, a.seconds)
            out["queue"]["dashboard, KB/s"] = round(seen["bytes"] / 1024.0 / a.seconds, 1)
            over.set()
            waiters.end()
        out["rss_mb"] = round(psutil.Process(inst.proc.pid).memory_info().rss / 1048576.0)
    finally:
        for p in held:
            p.terminate()
        for p in held:
            p.wait(20)
        inst.cleanup()
    print("%d jobs in %g days, %d waiting; database %s MB, start %s ms, memory %s MB" % (a.jobs, a.days, a.waiting, out["db_mb"], out["start_ms"], out["rss_mb"]))
    print("%-62s %8s %8s" % ("milliseconds: median (worst)", "history", "queue"))
    for name in list(out["history"]) + [n for n in out.get("queue", ()) if n not in out["history"]]:
        print("%-62s %13s %13s" % (name, *("" if v is None else "%s (%s)" % (v["median"], v["worst"]) if isinstance(v, dict) else v
                                             for v in (out[x].get(name) if x in out else None for x in ("history", "queue")))))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(out, f, indent=1)


if __name__ == "__main__":
    main()
