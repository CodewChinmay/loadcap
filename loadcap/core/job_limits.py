"""Limits of one job: `loadcap run --max-cpu`, and PUT /jobs/<id>/limits for a job that runs.

Memory is held by `loadcap run` or the kernel (run_memory.py); here a new limit is only checked and passed on. The CPU limit
is held by the kernel when `loadcap run` has put the command into a cgroup (job_cgroup.py), on Windows by its Job Object
(fans._cap_by_rate), and everywhere else here: after every short stretch the CPU time the job used is read, and it is stopped until
that is no more than its limit on average. A job below its limit is never stopped. The machine-wide slowing (fan limit, `loadcap cap`)
of such a job is done in the same stops, so that two never stop and continue the same process: the stricter one wins.
"""
import math
import sys
import threading
import time

from .. import job_cgroup, job_memory, run_limits, run_memory, run_wait, system
from ..process_id import is_gone as waiter_gone
from ..run_limits import NO_PEER, NOT_YET
from ..system import os
from . import limits_lock, real_use
from .config import COOP_ONLY, GB, HEAT_SLICE_S, LOG, PORT, RUN_DIR
from .procs import has_terminal, now, proc_started
from .validate import ApiError

LIMITS_DIR = run_limits.folder(RUN_DIR, PORT)
STOP_S = 0.15                   # a stop is about this long...
MOST_STOP_S = 0.5               # ...and never longer: a program with a timeout of seconds does not notice
RUN_S = (0.01, 0.1)             # between two stops
CALM_S = 0.25                   # how often a job that is well below its limit is looked at
NEAR = 0.7                      # above this share of its limit a job is not calm
ARMED_S = 10.0                  # ...and for this long after: only then a watchdog is kept for it, and it may be stopped
OWED_S = 1.0                    # a burst is made up for later, up to this many seconds' worth of the limit
SAVED_S = 0.1                   # ...and so much of what it did not use counts for it
ENDED_S = 2.0                   # how long the CPU time of an ended process waits for its parent to report it
FULL_S = 10.0                   # a job that owes all it can owe for this long is not held to its limit, whatever we do

# why a limit is not held, for people (job_limits_view)
NO_WATCHDOG = "the process that would let the job run on after a crash of loadcap does not start, so loadcap doesn't pause it"
GUARDED = "another program slows this job down (LOADCAP_PEER_PIDS_CMD), so loadcap leaves it alone"
TERMINAL = "it was started in a terminal, and pausing it for moments would hand the terminal back to the shell"
OVER = "the job uses more than that all the same: some of its processes can't be paused, or it starts new ones too fast"
WINDOWS = "Windows has not taken the limit"


# ------------------------------------------------------------------------------------------ what a job has used
def _mac_cpu(pid):
    try:
        return real_use.cpu_times(pid)
    except OSError:
        return None


def _linux_cpu(pid):
    """(Not real_use.cpu_times: psutil reads several files for it, and this is asked up to 100 times a second.)"""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            w = f.read().rsplit(b")", 1)[1].split()
    except (OSError, IndexError):
        return None
    tick = float(os.sysconf("SC_CLK_TCK"))
    return (int(w[11]) + int(w[12])) / tick, (int(w[13]) + int(w[14])) / tick


cpu_times = _mac_cpu if sys.platform == "darwin" else _linux_cpu     # pid -> (its own, that of ended children) in s, or None


class Meter(object):
    """CPU seconds that a changing set of processes has used since the last look. Short processes count too: when one ends,
    its parent gets its time (as time of ended children). What was already counted for it is taken off again."""

    def __init__(self, read=None):
        self.read, self.seen, self.ended = read or cpu_times, None, []

    def used(self, pids, t):
        there = {p: self.read(p) for p in pids}
        there = {p: c for p, c in there.items() if c is not None}
        before, self.seen = self.seen, there
        if before is None:
            return 0.0
        own = from_children = 0.0
        for p, c in there.items():
            old = before.get(p, (0.0, 0.0))
            if c[0] < old[0]:
                old = (0.0, 0.0)                # (another process has this pid now)
            own += c[0] - old[0]
            from_children += max(0.0, c[1] - old[1])
        self.ended = [e for e in self.ended if t - e[0] < ENDED_S] + [[t, sum(c)] for p, c in before.items() if p not in there]
        for e in self.ended:
            known = min(e[1], from_children)
            e[1] -= known
            from_children -= known
        return own + from_children


class Budget(object):
    """How long to stop a job, so that it uses no more than `limit` cores on average."""

    def __init__(self):
        self.owed = 0.0                         # CPU seconds over the limit, below 0: under it

    def spend(self, limit, used, seconds):
        """The job has used this many CPU seconds in that time, stops included. -> how long it has to stop now"""
        self.owed = min(limit * OWED_S, max(-limit * SAVED_S, self.owed + used - limit * seconds))
        return min(MOST_STOP_S, max(0.0, self.owed / limit))

    @staticmethod
    def run_s(limit, cores):
        """How long to let it run until the next look, when it used so many cores while it ran: so that a stop takes STOP_S."""
        if cores <= limit:
            return RUN_S[1] if cores > NEAR * limit else CALM_S
        return min(RUN_S[1], max(RUN_S[0], STOP_S * limit / (cores - limit)))


def others(who, members, known=()):
    """{pid: (start time, has a terminal)} of those members of a job that a signal to who (_authority) does not reach."""
    (kind, pid, _started), out = who, {}
    for p in members:
        try:
            if p <= 1 or p == pid or p in (os.getpid(), os.getppid()) or (kind == "group" and os.getpgid(p) == pid):
                continue
        except OSError:
            continue
        s = proc_started(p)
        if s is not None:
            out[p] = known[p] if p in known and known[p][0] == s else (s, has_terminal(p))
    return out


def oldest_first(found):
    """[(pid, start time)] without those that have a terminal."""
    return [(p, s) for p, (s, tty) in sorted(found.items(), key=lambda o: o[1][0]) if not tty]


def the_job(pid):
    kind = job_memory.Mac if sys.platform == "darwin" else job_memory.Linux
    return job_memory.Job(kind(), pid, os.getpid)


class Limited(object):
    """A job that is held to its CPU limit."""

    def __init__(self, jid, who, limit):
        self.jid, self.who, self.limit = jid, who, limit        # who: what may be signalled (_authority)
        self.folder = job_cgroup.of(who[1])
        self.set_at = None              # the limit the kernel was told
        self.job = self.meter = None
        self.budget, self.lock = Budget(), threading.Lock()
        self.at = self.stopped_s = 0.0
        self.run = RUN_S[0]
        self.near_at = now()
        self.targets = self.plan = ()   # what is to be stopped in slices; the same once a watchdog knows it
        self.others = {}
        self.bites = False              # it was held back
        self.peer_after = None
        self.thread = None
        self.why, self.said = NOT_YET, False    # why it is not held, None: it is; and whether the user was told
        self.full_at = None             # since when the job has owed all that it can owe

    def by_kernel(self):
        """The kernel holds it: tell it, if that is not done yet."""
        if self.folder and self.set_at != self.limit:
            if job_cgroup.set_cpu(self.folder, self.limit):
                self.set_at = self.limit
            else:
                self.folder = None
        return self.folder is not None

    def watch(self):
        self.job, self.meter = the_job(self.who[1]), Meter()
        self.measure(time.monotonic())

    def measure(self, t):
        """-> (CPU seconds used since the last time, seconds since then)"""
        with self.lock:
            self.job.look()
            used, seconds = self.meter.used(self.job.members, t), t - self.at
        self.at = t
        return used, seconds

    def processes(self):
        """[(kind, pid, start time)]: the job's own group or process, then what has left that, the oldest first. Not what has
        a terminal: it would be handed back to the shell there."""
        with self.lock:
            members = list(self.job.members)
        self.others = others(self.who, members, self.others)
        return (self.who,) + tuple(("pid", p, s) for p, s in oldest_first(self.others))


def clean(name, v):
    """A limit from a request: a number, or None for no limit."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < 1e6:      # (false for NaN too)
        raise ApiError(400, "%s must be a number above 0, or null for no limit" % name)
    if name == "max_cpu" and v < run_limits.LEAST:
        raise ApiError(400, "max_cpu must be at least %g cores, or null for no limit" % run_limits.LEAST)
    return float(v)


class JobLimitsMixin(object):
    """Limits of one job: holding the CPU limit, and changing both while the job runs."""

    # ------------------------------------------------------------------ setting them
    def limits_declared(self, jid, b):
        """What `loadcap run` says with its new job. -> for the answer: it looks whether the limit is repeated there."""
        f = {k: clean(k, b.get(k)) for k in ("max_cpu", "max_ram")}
        f["follows"] = b.get("limits_dir") == LIMITS_DIR        # it looks for changes where we leave them (run_limits.Follow)
        self.db.update("jobs", "id", jid, f)
        self.changed()
        return {k: f[k] for k in ("max_cpu", "max_ram") if f[k]}

    def limits_check(self, jid, b):
        """PUT /jobs/<id>/limits, first half: may it be done? In a worker thread, since counting shared memory can take a
        while. -> the new limits"""
        if not isinstance(b, dict) or not b or set(b) - {"max_cpu", "max_ram"}:
            raise ApiError(400, "expected max_cpu, max_ram or both: each a number, or null for no limit")
        new, j = {k: clean(k, v) for k, v in b.items()}, self.job(jid)
        self._refuse_over(j)
        limits_lock.check_job(j, new)
        if j["backend"] != "mac":
            raise ApiError(409, "'%s' does not run on this machine" % j["label"])
        kind, pid, started = self._authority(j)
        if kind is None or started is None:
            raise ApiError(409, "'%s' has not started yet, or was not started through loadcap: its limits can't be changed" % j["label"])
        if new.get("max_cpu") and kind == "pid" and has_terminal(pid):
            raise ApiError(409, "'%s' was started in a terminal: stopping it for moments would hand the terminal back to the shell"
                           % j["label"])
        if "max_ram" in new and self._ram_changes(j, new["max_ram"]):
            self._ram_check(j, pid, new["max_ram"])
        return new

    @staticmethod
    def _ram_changes(j, gb):
        """Also "no limit" for the `loadcap run` of an older version, which doesn't say that it holds its command to one."""
        return gb != j["max_ram"] or gb is None and j["waiter_pid"] and not j["follows"]

    def _ram_check(self, j, pid, gb):
        if system.WINDOWS:          # (its Job Object belongs to `loadcap run`, which can't change it yet)
            raise ApiError(409, "the memory limit of a running job can't be changed on Windows")
        folder = job_cgroup.of(pid)
        there = j["waiter_pid"] and not waiter_gone(j["waiter_pid"], j["waiter_birth"])
        if folder is None and not (there and j["follows"]):
            raise ApiError(409, "the memory limit of '%s' can't be changed: %s" % (
                j["label"], "its `loadcap run` is from an older version, which can't do that while the command runs" if there else
                "no `loadcap run` that would hold it is there"))
        if gb is None:
            return
        used = job_cgroup.ram_used(folder) if folder else self._ram_used(j["id"], pid, int(gb * GB))
        if used is None:
            raise ApiError(409, "the memory that '%s' uses can't be measured, so its limit stays" % j["label"])
        if used > gb * GB:
            raise ApiError(409, "'%s' uses %.3g GB now, so a limit of %s would end it at once: nothing was changed"
                           % (j["label"], math.ceil(used * 100.0 / GB) / 100.0, run_wait.memory(gb)))

    def _ram_used(self, jid, pid, limit):
        """Bytes, counted as the watcher of `loadcap run` counts them."""
        job = the_job(pid)
        rec = self._limited.get(jid)
        if rec is not None and rec.job is not None:
            with rec.lock:                      # (this one also knows processes whose parent has ended)
                job.members, job.ids = dict(rec.job.members), set(rec.job.ids)
        job.look()
        return job.used(limit)[0]

    def limits_set(self, jid, new):
        """...second half, on the event loop. -> the limits that are in force now"""
        j = self.job(jid)
        self._refuse_over(j)
        limits_lock.check_job(j, new)           # (once more: it may have been changed meanwhile)
        folder = job_cgroup.of(j["pid"]) if j["pid"] else None
        done = {}                               # what is in force: this is stored, also when the rest is refused
        try:
            if "max_cpu" in new:
                if folder and not job_cgroup.set_cpu(folder, new["max_cpu"]) and job_cgroup.cpu_max(folder):
                    raise ApiError(409, "the kernel did not take the new CPU limit, so '%s' is still held to %s: nothing was changed" % (
                        j["label"], run_wait.cores(job_cgroup.cpu_max(folder))))
                done["max_cpu"] = new["max_cpu"]
            if "max_ram" in new and self._ram_changes(j, new["max_ram"]):
                try:
                    self._ram_set(j, folder, new["max_ram"])
                except OSError as e:
                    raise ApiError(409, "the memory limit could not be changed: %s%s" % (
                        e.strerror or e, " (the CPU limit was)" if done else ""))
                done["max_ram"] = new["max_ram"]
        finally:
            if done:
                self.db.update("jobs", "id", jid, dict(done, updated_at=now()))
        j = self.job(jid)
        self.job_event(j, "Limits of '%s' changed: %s" % (j["label"], run_limits.words(j["max_cpu"], j["max_ram"]) or "none"), private=True)
        self.changed()
        return {"job_id": jid, "max_cpu": j["max_cpu"], "max_ram": j["max_ram"], "locked": limits_lock.locked()}

    @staticmethod
    def _ram_set(j, folder, gb):
        """OSError: everything is as it was. `loadcap run` is told first (with a cgroup too: for the message at the end), since that
        can be taken back; what the kernel has taken could already have ended the job."""
        run_limits.leave(LIMITS_DIR, j["id"], gb)
        try:
            if folder:
                job_cgroup.set_ram(folder, int(gb * GB) if gb else None)
        except OSError:
            run_limits.leave(LIMITS_DIR, j["id"], j["max_ram"])
            raise

    def job_limits_view(self, j):
        """For job_view: who holds the CPU limit at this moment, or why nobody does."""
        rec = self._limited.get(j["id"])
        held = rec or system.limit_cpu and self._rates.get(j["launch_pgid"])
        j["max_cpu_problem"] = self.limit_problem(j)
        j["max_ram_problem"] = self.ram_problem(j)
        j["max_cpu_by"] = None if not j.get("max_cpu") or j["max_cpu_problem"] or not held else "pauses" if rec and not rec.folder else "kernel"
        j.pop("follows", None)
        j["resume_cmd"] = self.relaunch_cmd(j)[0] or j["resume_cmd"]        # (the whole line that Resume would run, with its limits)
        j.pop("resume_run", None)
        j.pop("ram_watch", None)

    def ram_watch(self, jid, b):
        """`loadcap run` says whether somebody holds the memory limit of its job. A word from a fixed list, never a text."""
        states = (run_memory.OK,) + tuple(run_memory.TROUBLE)
        if not isinstance(b, dict) or set(b) != {"state"} or b["state"] not in states:
            raise ApiError(400, "expected state: %s" % ", ".join(states))
        j, why = self.job(jid), None if b["state"] == run_memory.OK else b["state"]
        if why != j["ram_watch"] and j["state"] != "finished":
            self.db.update("jobs", "id", jid, {"ram_watch": why})
            if why and jid not in self._ram_said:           # (once per job)
                self._ram_said.add(jid)
                self.job_event(j, "The memory limit of '%s' is not held: %s" % (j["label"], run_memory.TROUBLE[why]), "warn", private=True)
            self.changed()
        return {"job_id": jid}

    @staticmethod
    def ram_problem(j):
        """Why the memory limit of a job that is there is not held, in words for the user, or None. (A paused one keeps its memory.)"""
        there = j.get("max_ram") and j["pid"] and j["state"] != "finished" and not j["exited"]
        return run_memory.TROUBLE.get(j["ram_watch"]) if there else None

    def limit_problem(self, j):
        """Why the CPU limit of a job that runs is not held at this moment, in words for the user, or None. (Not started yet, paused or
        being stopped: there is nothing to hold.)"""
        if not j.get("max_cpu") or not j["pid"] or not self._throttle_ok(j) or not self.mac_awake:
            return None
        if system.limit_cpu:
            rate = self._rates.get(j["launch_pgid"])
            most = 100.0 * j["max_cpu"] / max(1, self.mac.get("cores") or 1)
            return NOT_YET if rate is None else WINDOWS if rate["pct"] is None or rate["pct"] > most + 0.01 else None
        rec = self._limited.get(j["id"])
        why = rec.why if rec else self._limits_left.get(j["id"]) or NOT_YET
        return why if why and self._alive(j) is not False else None         # (it may have ended a moment ago)

    def limit_there(self, pgid, cores):
        """Windows: `loadcap run` has started this group with a CPU limit. From now on _cap_by_rate changes or lifts it (also when
        somebody takes the job's limit away before the next round), and the watchdog knows it."""
        self._rates.setdefault(pgid, {"pct": min(100.0, 100.0 * cores / max(1, int(self.mac.get("cores") or os.cpu_count() or 1))), "cpu_s": None})

    def limit_answer(self, jid):
        """For the answer to who has just set the limit: what they have to know. (Not what is over in a moment. On Windows the limit
        is set with the next tick.)"""
        j = self.job(jid)
        why, ram = None if system.limit_cpu else self.limit_problem(j), self.ram_problem(j)
        return dict({"max_cpu_problem": why} if why not in (None, NOT_YET, NO_PEER) else {},
                    **({"max_ram_problem": ram} if ram else {}))

    def _limit_say(self, rec, why):
        """The limit is held (None), or why not."""
        if why != rec.why:
            rec.why = why
            self.changed()
        if why and why != NO_PEER and not rec.said:     # (that one is over in a moment. The others: once per job)
            rec.said = True
            j = self.job(rec.jid)
            self.job_event(j, "The CPU limit of '%s' is not held: %s" % (j["label"], why), "warn", private=True)

    @staticmethod
    def relaunch_cmd(j):
        """What starts the command again, with the memory limit that the job has now (its CPU limit is held here).
        -> (command, None) or (None, why not)"""
        if not j["max_ram"]:
            return j["resume_cmd"], None
        if not j["resume_run"]:
            return None, "its memory limit of %s can't be held then: start the command again yourself, with --max-ram %g" % (
                run_wait.memory(j["max_ram"]), j["max_ram"])
        # (--ram reserves nothing inside its own job; it says that the user allowed this much, for run_memory.past_lock)
        return "%s --ram %r --max-ram %r -- %s" % (j["resume_run"], j["max_ram"], j["max_ram"], j["resume_cmd"]), None

    def limits_forget(self, jid):
        """The job has finished."""
        run_limits.remove(LIMITS_DIR, jid)
        self._ram_said.discard(jid)

    def limit_bites(self, jid):
        """Was the job held back by its CPU limit? Then what it used says little about what it needs (learned.py)."""
        if system.limit_cpu is not None:
            g = self.groups.get(jid)            # (_cap_by_rate)
            return bool(g and self._rates.get(g["pgid"], {}).get("bites"))
        rec = self._limited.get(jid)
        if rec is not None and rec.folder and not rec.bites:
            rec.bites = job_cgroup.cpu_throttled(rec.folder)
        return rec is not None and rec.bites

    # ------------------------------------------------------------------ holding the CPU limit
    def _limits_wanted(self):
        """-> ({job id: (who may be signalled, limit)}, {job id: why its limit can't be held})"""
        want, left = {}, {}
        for j in self.active_jobs(cloud=False) if self.mac_awake else ():
            if not j.get("max_cpu") or not self._throttle_ok(j):
                continue
            who = self._authority(j)
            if who[0] is None or who[2] is None:
                if j["pid"]:            # (not while it waits: it would still be said, and believed, right after its start)
                    left[j["id"]] = COOP_ONLY
            elif who[0] == "pid" and has_terminal(who[1]):
                left[j["id"]] = TERMINAL
            elif self._guarded(who[0], who[1]):
                left[j["id"]] = GUARDED
            else:
                want[j["id"]] = (who, j["max_cpu"])
        return want, left

    def limits_tick(self):
        """With every round of the fast loop, and at once when a limit is new or was changed."""
        if system.limit_cpu is not None:
            return                              # (_cap_by_rate)
        want, self._limits_left = self._limits_wanted()
        for jid, rec in list(self._limited.items()):
            if jid not in want or want[jid][0] != rec.who:
                self._limit_release(jid)
        plans, covered = {}, True
        for jid, (who, limit) in want.items():
            rec = self._limited.get(jid)
            if rec is None:
                rec = self._limited[jid] = Limited(jid, who, limit)
                rec.peer_after = self.peer_seq if self.peer_on else None
                self.changed()
            rec.limit = limit
            if rec.by_kernel():
                self._limit_say(rec, None)
                continue
            if rec.job is None:
                rec.watch()
            fresh = rec.peer_after is None or self.peer_seq > rec.peer_after
            if not fresh or not self._peer_fresh():
                self.peer_wanted = True         # (as in _throttle_sync: app.py asks the peer throttler)
            slow = self._throttled.get(jid)
            near = now() - rec.near_at < ARMED_S or bool(slow and slow["duty"] and rec.plan) or rec.why     # (what failed is tried again)
            rec.targets = plans[jid] = rec.processes() if near and fresh else ()
        if any(plans.values()) or any(r.plan for r in self._limited.values()):
            covered = self._watchdog_sync()     # first who continues them if this process goes
            for jid, plan in plans.items():
                rec = self._limited[jid]
                rec.targets = rec.plan = plan if covered else ()
        for jid, plan in plans.items():
            rec = self._limited[jid]
            full = rec.full_at is not None and rec.at - rec.full_at >= FULL_S
            self._limit_say(rec, NO_WATCHDOG if plan and not covered else
                            NO_PEER if rec.peer_after is not None and self.peer_seq <= rec.peer_after or not self._peer_fresh() else
                            OVER if full else None)
            if self.heat_live and (rec.thread is None or not rec.thread.is_alive()):
                rec.thread = threading.Thread(target=self._limit_run, args=(rec,), name="loadcap-limit", daemon=True)
                rec.thread.start()

    def limit_plan(self, jid):
        """Is this job stopped in slices of its own now? Then the machine-wide ones leave it out (_throttle_plan)."""
        rec = self._limited.get(jid)
        return bool(rec and rec.plan)

    def _limit_targets(self):
        return [x for rec in list(self._limited.values()) for x in rec.targets]

    def _limit_release(self, jid):
        """No longer held to its limit here: out of the plan first, then continued."""
        with self._throttle_lock:
            rec = self._limited.pop(jid, None)
            if rec is not None:
                plan, rec.plan, rec.targets = rec.plan, (), ()
                self._continue([(kind, pid) for kind, pid, _s in reversed(plan)], slice_end=True)
                self.changed()

    def _limits_release(self):
        for jid in list(self._limited):
            self._limit_release(jid)

    def _limit_run(self, rec):
        """A thread per job, so that a busy event loop never leaves one stopped, and jobs don't wait for each other."""
        try:
            while self.limit_cycle(rec):
                pass
        except Exception:
            LOG.exception("CPU limit of job %s", rec.jid)

    def limit_cycle(self, rec, sleep=time.sleep, clock=time.monotonic):
        """One stretch: see what the job has used, stop it for as long as that asks for, let it run. -> go on?"""
        if self._limited.get(rec.jid) is not rec or rec.folder:
            return False
        used, seconds = rec.measure(clock())
        cores = used / max(1e-3, seconds - rec.stopped_s)       # while it ran
        if cores >= NEAR * rec.limit:
            rec.near_at = now()
        stop, plan, rec.stopped_s = rec.budget.spend(rec.limit, used, seconds), rec.plan, 0.0
        # (an ordinary burst is paid back from the first stop on, so only what the stops don't reach stays at the most)
        rec.full_at = (rec.full_at or rec.at) if rec.budget.owed >= rec.limit * OWED_S else None
        slow, duty = self._throttled.get(rec.jid), self._effective_throttle()[1]
        slow = slow and slow["duty"] and duty < 0.99
        if slow:                                # the fan limit or the live target asks for more
            stop = max(stop, min(MOST_STOP_S, rec.run * (1.0 - duty) / duty))
        if plan and stop >= 0.002:
            t = clock()
            try:
                for target in plan:             # (a parent before its children, and continued after them: a shell that
                    with self._throttle_lock:   # watches its jobs is not to see one stop)
                        if self._limited.get(rec.jid) is rec and target in rec.plan and rec.jid not in self._frozen:
                            self._slice_stop(*target)
                sleep(stop)
            finally:
                self._continue([(kind, pid) for kind, pid, _s in reversed(plan)], slice_end=True)
            rec.stopped_s, rec.bites = clock() - t, True
        rec.run = rec.budget.run_s(rec.limit, cores)
        if slow:                                # (a calm job runs for longer at a time: the stop that this asks for would be over a second)
            rec.run = min(rec.run, HEAT_SLICE_S * duty)
        sleep(rec.run)
        return True
