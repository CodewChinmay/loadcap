"""The order of the queue (loadcap/core/order.py), by age alone against agents that take turns, on many made-up mixes of jobs.

    python tests/order_sim.py [--mixes 60]

The coordinator is the real one (Core, its scheduler and its database); the clock, the machine and the jobs are not:
nothing is started, and a run gives the same numbers every time. Not part of the package. tests/unit/test_order.py runs
a few mixes and checks the rules that are checked here."""
import argparse
import os
import random
import statistics
import sys
import tempfile

# Also when another program imports this: made-up jobs leave logs, and those must not land in the user's own ~/.loadcap
if __name__ == "__main__" or not os.environ.get("LOADCAP_HOME"):
    _TMP = tempfile.TemporaryDirectory(prefix="loadcap-order-")
    os.environ.update(LOADCAP_HOME=_TMP.name, LOADCAP_PORT="7843")
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadcap import core as core_pkg  # noqa: E402
from loadcap.core import Core  # noqa: E402
from loadcap.db import DB  # noqa: E402

if os.path.realpath(core_pkg.config.DATA) == os.path.realpath(core_pkg.config.DEFAULT_DATA):
    raise SystemExit("order_sim: set LOADCAP_HOME to a temporary folder; made-up jobs don't belong in ~/.loadcap")

CORES, RAM = 16, 64.0
MODES = ("age", "turns")


class Job(object):
    def __init__(self, n, at, agent, cpu, ram, secs):
        self.n, self.at, self.agent, self.cpu, self.ram, self.secs = n, at, agent, cpu, ram, secs


def mix(seed, agents=None):
    """Agents (two to five, or so many) that each send bursts of jobs."""
    r, jobs = random.Random(seed), []
    for agent in range(agents or r.randint(2, 5)):
        at = r.uniform(0, 600)
        for _ in range(r.randint(1, 3)):
            for _ in range(r.choice((1, 1, 2, 3, 8))):
                kind = r.random()
                cpu, ram, secs = ((r.randint(1, 3), r.randint(1, 4), r.uniform(10, 120)) if kind < 0.5 else
                                  (r.randint(4, 8), r.randint(4, 16), r.uniform(60, 900)) if kind < 0.8 else
                                  (r.randint(10, 16), r.randint(8, 40), r.uniform(180, 1500)))
                jobs.append(Job(len(jobs), at, "%032x" % agent, cpu, ram, secs))
                at += r.uniform(0.1, 5)
            at += r.uniform(60, 1500)
    return sorted(jobs, key=lambda j: j.at)


def play(jobs, mode):
    """-> {job number: when it started}"""
    clock, saved, folder = [0.0], core_pkg.now, tempfile.TemporaryDirectory(prefix="loadcap-order-")
    core_pkg.now = lambda: 1.9e9 + clock[0]
    c = None
    try:
        c = Core(DB(os.path.join(folder.name, "s.db")))
        c.db.conn.execute("PRAGMA synchronous=OFF")
        c.mac = dict(c.mac, cores=CORES, ram_total_gb=RAM, ram_available_gb=RAM - 4)
        c.update_settings({"take_turns": mode == "turns"})
        sid = c.register_session({"name": "sim"})["session_id"]
        todo, running, started, ids = list(jobs), {}, {}, {}
        while todo or running or len(started) < len(jobs):
            nxt = min([j.at for j in todo[:1]] + list(running.values()))
            clock[0] = nxt
            for lid in [k for k, end in running.items() if end <= nxt]:
                del running[lid]
                c.release_lease(lid)
            while todo and todo[0].at <= nxt:
                j = todo.pop(0)
                r = c.request_lease({"session_id": sid, "agent": j.agent, "cpu_cores": j.cpu, "ram_gb": j.ram})
                assert r["status"] != "refused", r
                ids[r["lease_id"]] = j
            for l in c.db.q("SELECT id FROM leases WHERE status='granted'"):
                j = ids[l["id"]]
                if j.n not in started:
                    started[j.n], running[l["id"]] = nxt, nxt + j.secs
        return started
    finally:
        core_pkg.now = saved
        if c is not None:
            c.db.conn.close()
            c.rdb.conn.close()
        folder.cleanup()


def compare(seeds, agents=None):
    """-> {mode: {what: [seconds, ...]}}. wait: every job's. few: those of the agent with the fewest jobs in its mix. worst: the
    longest wait of each mix. end: when all of it was done."""
    out = {m: {"wait": [], "few": [], "worst": [], "end": []} for m in MODES}
    for seed in seeds:
        jobs = mix(seed, agents)
        count = {a: sum(j.agent == a for j in jobs) for a in {j.agent for j in jobs}}
        few = min(sorted(count), key=lambda a: count[a])
        for m in MODES:
            started, o = play(jobs, m), out[m]
            waits = {j.n: started[j.n] - j.at for j in jobs}
            o["wait"] += waits.values()
            o["few"] += [waits[j.n] for j in jobs if j.agent == few]
            o["worst"].append(max(waits.values()))
            o["end"].append(max(started[j.n] + j.secs for j in jobs))
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mixes", type=int, default=60)
    n = p.parse_args().mixes
    for agents in (None, 1):
        out = compare(range(n), agents)
        print("\n%d mixes, %d jobs, %s (seconds)" % (n, len(out["age"]["wait"]), "one agent" if agents else "two to five agents"))
        print("%-36s %8s %8s" % (("",) + MODES))
        for key, what, f in (("wait", "mean wait", statistics.mean), ("wait", "median wait", statistics.median),
                             ("few", "agent with fewest jobs, mean wait", statistics.mean), ("worst", "longest wait of all", max),
                             ("worst", "longest wait, mean of the mixes", statistics.mean), ("end", "all done after, mean", statistics.mean)):
            print("%-36s %8.0f %8.0f" % ((what,) + tuple(f(out[m][key]) for m in MODES)))
        d = [new - old for new, old in zip(out["turns"]["wait"], out["age"]["wait"])]
        print("with turns %d jobs start later, the worst by %.0f s; %d earlier" % (sum(x > 1e-3 for x in d), max(d), sum(x < -1e-3 for x in d)))


if __name__ == "__main__":
    main()
