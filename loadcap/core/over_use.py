"""Jobs that use far more memory than they asked for: they are the first the guard asks to stop, and whoever started one
is told while there is still room.

The rule for the guard (guard_choice), when memory is short:
1. Jobs that use far more than they asked for: half as much again (what `loadcap status` marks), and at least a sixteenth of
   the machine's memory more (4 GB of 64). The biggest excess first, whatever the priority.
2. Then the lowest priority, newest first. A job that holds next to nothing (under 1 GB of 64) is passed over while one that
   holds much more (4 GB of 64) is there. When only such small ones may be asked: the first of them once they hold much
   together, or once memory goes on shrinking.
A job whose memory can't be measured is never in 1 and never passed over in 2. Nor is a small client of a daemon (`docker
build`), whose memory isn't seen. When something goes wrong here, priority and age decide.
"""
import math
import sys
import time

from .. import job_memory, run_limits, run_sizes
from .config import GB, LOG
from .procs import now, one_look

WARN_TIMES, WARN_GB = 2, 4      # the starter of a job is told when it uses more than so many times, and so much more
COUNT_GB, REST = 0.1, 50        # for the queue, shared memory is counted when it may be so much, for at most 1/50 of the time
COUNT_S = 120                   # so long a count is good for: a worker that writes to its copy has it for itself, and the sum stays the same


def much_gb(total):
    """Memory that matters on a machine with `total` GB."""
    return max(1.0, (total or 0) / 16.0)


def use_words(asked, used):
    """"asked for 4 GB, uses 65 GB", as in `loadcap status`."""
    return "asked for %s, uses %g GB" % ("%g GB" % round(asked, 1) if asked else "nothing", round(used, 1))


class OverUseMixin(object):
    def _asked_gb(self, j):
        """What was asked for on behalf of a job: its leases, or those of its session that name no job, or what it said at its
        start. A size that loadcap guessed or learned counts like one that somebody gave: it is what the queue kept free."""
        granted = "SELECT SUM(ram_gb) AS gb FROM leases WHERE backend='mac' AND status='granted' AND "
        gb = self.db.one(granted + "job_id=?", (j["id"],))["gb"]
        if gb is None:
            gb = self.db.one(granted + "job_id IS NULL AND session_id=?", (j["session_id"],))["gb"]
        if gb is None and isinstance(j.get("resources"), dict):
            gb = j["resources"].get("ram_gb")
        return gb or 0

    def _over_asked(self, j, times=1.0, least=0.0):
        """-> (GB asked for, GB used) when the job uses far more than it asked for, else None. times, least: only when it is more
        than so many times as much, and at least so many GB more. The reading is at most 5 s old (_job_rss_gb)."""
        used, asked = self._job_rss_gb(j), self._asked_gb(j)
        least = max(least, much_gb(self.mac.get("ram_total_gb")))

        def far(gb):
            return self._over_gb({"ram_gb": asked}, gb) is not None and gb > asked * times and gb >= asked + least
        if used is None or not far(used):
            return None
        held = self._held_range(j)              # (None: it has ended meanwhile)
        if held and not far(held[0]) and far(held[1]):      # (counting takes a while: only when it decides)
            if times > 1 and not self._may_count(j):        # (the word to the starter can wait, the guard can't)
                return None
            self._count_once(j)
            held = self._held_range(j)
        return (asked, held[1]) if held and far(held[1]) else None

    def _parts(self, j):
        """The last reading of _job_rss_gb by process: {pid: bytes}."""
        return self._rss[j["id"]][2] if j["id"] in self._rss else {}

    def _held_range(self, j):
        """What the job holds, in GB, as (surely, at most), or None when it can't be measured. On macOS the sum of the footprints
        counts memory that several processes share once in each of them. So: surely what the biggest process holds, and at
        most the sum. After _count_once both start from what that found, less what each process gave back since, or plus what
        each took. (Elsewhere the USS is measured, which leaves shared memory out.)"""
        used = self._job_rss_gb(j)
        if used is None:
            return None
        own = self._parts(j)
        if sys.platform != "darwin" or len(own) < 2:
            return used, used
        biggest = max(own.values()) / GB
        was, least, most, _rest, _in_advance, at = self._once.get(j["id"]) or (None,) * 6
        if was is None or not 0 <= now() - at < COUNT_S and self._may_count(j):
            return biggest, used
        less = sum(max(0, b - own.get(pid, 0)) for pid, b in was.items()) / GB
        more = sum(max(0, b - was.get(pid, 0)) for pid, b in own.items()) / GB
        return max(biggest, least - less), min(used, most + more)

    def _held_once(self, j, starts=False):
        """_held_range for the queue: counted (again) when the two are apart, if that may be done now (_may_count)."""
        held = self._held_range(j)
        if held and held[1] - held[0] > COUNT_GB and self._may_count(j, starts):
            self._count_once(j)
            held = self._held_range(j)
        return held

    def _used_gb(self, j):
        """What `loadcap status`, `report` and the learned sizes say a job uses, in GB, or None: what its processes share counts once."""
        held = self._held_once(j)
        return held[1] if held else None

    def _may_count(self, j, starts=False):
        """Counting stops everything else, so it gets 1/50 of the time. starts: a job is about to start if this says so. For that
        one count may be made in advance: compilers come and go, and what the last count found is soon true of few of them."""
        rest_until, in_advance = self._once[j["id"]][3:5] if j["id"] in self._once else (0, False)
        return time.perf_counter() >= rest_until or (starts and not in_advance)

    def _count_once(self, j):
        """Count what the processes of the job share once. Takes 10 to 25 ms per GB."""
        if now() - self._rss[j["id"]][0] > 1:
            self._rss.pop(j["id"])      # (many of those that were there may be gone, and others have come)
        self._job_rss_gb(j)
        own, t = self._parts(j), time.perf_counter()
        if len(own) < 2:
            return
        least, most = max(own.values()), sum(own.values())
        try:
            mac = job_memory.Mac()
            parts = {pid: mac.parts(pid) for pid in own}
            seen = {pid: b for pid, b in own.items() if any(parts[pid])}    # (nothing at all: it has just ended, or can't be read)
            once = mac.join(seen, parts)
            least, most = max(least, once), max(least, once + most - sum(seen.values()))
        except (OSError, AttributeError):
            pass                        # (it stays between the biggest and the sum)
        until, end = self._once[j["id"]][3] if j["id"] in self._once else 0, time.perf_counter()
        self._once[j["id"]] = (own, least / GB, most / GB, max(until, end) + REST * (end - t), until > t, now())

    # ------------------------------------------------------------------ the guard
    @one_look()
    def guard_choice(self, cands, there):
        """The next job to ask. cands: jobs that may be asked; there: all with a live process, also those asked before.
        -> (job, why it and not the newest, in words or ""), or (None, "") while there is only a stop that would free nothing."""
        cands = self.least_important(cands)
        try:
            for j in cands + there:
                self._rss.pop(j["id"], None)        # measured now, once: a peak that is over is no reason to stop a job
            return self._far_over(cands) or self._worth_it(cands, there)
        except Exception:
            LOG.exception("guard: measuring the jobs failed, so priority and age decide")
            return cands[0], ""

    def least_important(self, jobs):
        """These jobs by priority, the lowest first, and among equals the newest first."""
        pri = {s["id"]: s["priority"] for s in self.db.q("SELECT id, priority FROM sessions")}
        return sorted(jobs, key=lambda j: (-(pri.get(j["session_id"]) or 2), -(j["created_at"] or 0)))

    def _far_over(self, cands):
        """Rule 1. On macOS the excess is what the biggest process alone uses too much: that is surely the job's own, while
        the footprint of many can be the same memory many times (_count_once can't always tell)."""
        over = []
        for j in cands:
            use = self._over_asked(j)
            if use:
                sure = max(self._parts(j).values()) / GB if sys.platform == "darwin" else use[1]
                over.append((sure - use[0], j["created_at"] or 0, j["id"], j, use))
        if not over:
            return None
        _excess, _at, _id, j, use = max(over)
        return j, "it " + use_words(*use)

    def _worth_it(self, cands, there):
        """Rule 2. cands: in the order of priority and age."""
        much, use = much_gb(self.mac.get("ram_total_gb")), {j["id"]: self._job_rss_gb(j) for j in there}
        if not any((gb or 0) >= much for gb in use.values()):
            return cands[0], ""
        for j in cands:
            if (use.get(j["id"]) or 0) < much / 4 and self._by_daemon(j):
                use[j["id"]] = None
        worth = [j for j in cands if use.get(j["id"]) is None or use[j["id"]] >= much / 4]
        if worth:
            gb = use.get(worth[0]["id"])
            return worth[0], "it uses %g GB, and those before it next to nothing" % round(gb, 1) if gb and worth[0] is not cands[0] else ""
        # The big one was asked already, or is frozen for good, and is still there. (Less swap: when memory is short, that is
        # where it goes, and the free RAM can stay as it is.)
        left = self.mac["ram_available_gb"] - (self.mac.get("swap_used_mb") or 0) / 1024.0
        most = left if self._left_most is None else max(left, self._left_most)
        if sum(use[j["id"]] for j in cands) >= much or left <= most - much / 4:
            self._left_most = left
            return cands[0], ""
        self._left_most = most
        return None, ""

    def _by_daemon(self, j):
        """Does the job hand its work to a daemon, as far as one can tell? What `loadcap run` said it runs is gone after a restart
        of the coordinator; then its command and its label say it."""
        if j["id"] in self._learning:
            return self._learning[j["id"]]["name"] in run_sizes.DAEMONS
        return any(run_sizes.by_daemon(j.get(k) or "") for k in ("resume_cmd", "label"))

    # ------------------------------------------------------------------ before memory is short
    @one_look()
    def over_tick(self):
        """Every five to ten seconds: tell whoever started a job that it uses far more than it asked for. Once per job; nothing
        is stopped for it (--max-ram does that)."""
        jobs = {j["id"]: j for j in self.active_jobs(cloud=False)}
        for known in (self._over_said, self._once):
            for jid in [i for i in known if i not in jobs]:
                known.pop(jid)
        for jid, j in jobs.items():
            if jid in self._over_said or jid in self._stops or j["exited"] or not self.db.one(
                    "SELECT 1 AS x FROM leases WHERE job_id=? AND backend='mac' AND status='granted'", (jid,)):
                continue
            use = self._over_asked(j, WARN_TIMES, WARN_GB)
            if use:
                n, total = math.ceil(use[1]), self.mac.get("ram_total_gb")
                ask = self._ram_to_ask(*use)
                advice = ["run it with --ram %g" % ask] if ask else []
                if not j["max_ram"] and not (total and n >= total):
                    advice.append("end it at a limit with --max-ram %d" % n)
                words = "%s: %s. When memory runs short, the guard stops such jobs first. Now: %s" % (
                    use_words(*use), "next time " + ", or ".join(advice) if advice else "no job can ask for more here",
                    ", ".join(run_limits.over_now(j, use[1], total=total)))
                self._over_said[jid] = (j["session_id"], words)
                # (private: like the asked and used of `loadcap status`, this stays on the machine)
                self.job_flag(j, "over_ram", "'%s' %s" % (j["label"], words), private=True)

    def over_said(self, sid):
        """For the heartbeat of a session: {job id: what was said about it}. `loadcap run` prints it."""
        return {jid: words for jid, (of, words) in self._over_said.items() if of == sid}
