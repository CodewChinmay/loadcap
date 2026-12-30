"""What `loadcap run` prints while its lease is queued: one line at once, one about every 30 seconds, and one when
the reason changes, so that neither a person nor an agent takes the wait for a hang."""
import re
import sys
import time

EVERY_S = 30.0
CHANGE_S = 5.0          # a changed reason is shown at most this often


def ago(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d min" % (s // 60)
    if s < 86400:
        return "%d h %d min" % (s // 3600, s % 3600 // 60)
    return "%d d %d h" % (s // 86400, s % 86400 // 3600)


def plain(text, limit=40):
    """A job's label as part of one line: no control characters (another program chose it), and short."""
    s = " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())
    return s if len(s) <= limit else s[:limit - 3].rstrip() + "..."


def cores(n):
    return "%g core%s" % (n, "" if n == 1 else "s")


def short_of(reason):
    """What else has to become free, in GB, when only other programs are in the way (core/alone.py), or None. The wait has no
    end that anybody knows, so the line says what ends it."""
    m = re.match(r"needs ([\d.]+) GB, and other programs leave ([\d.]+) GB for a job", reason or "")
    return max(0.1, float(m.group(1)) - float(m.group(2))) if m else None


def ends(reason):
    """What ends a wait for memory whose end nobody knows, or None: "waiting is unlikely to help" and "guard is active" alone
    sound as if somebody had to start the job again."""
    more_gb = short_of(reason)
    if more_gb is not None:
        return "it starts by itself once about %.1f GB more is free" % more_gb
    # (in strict mode, swap that is in use counts too: more free memory doesn't end that)
    return "it starts by itself once enough memory is free" if "guard is active" in (reason or "") and "swap in use" not in reason else None


def describe(lease, now):
    """One line about a queued lease as GET /leases shows it. An older coordinator sends fewer fields: they are left out."""
    reason = lease.get("reason") or "machine busy"
    if reason == "waiting":
        reason = "waiting for the jobs ahead of it"
    head = "queued"
    if lease.get("waiting_since"):
        waited = now - lease["waiting_since"]
        head += " for %s" % ago(waited) if waited >= 1 else ""
    if lease.get("position"):
        head += ", number %d in the queue" % lease["position"]
    parts = ["%s (%s)" % (head, plain(reason, 200))]
    if short_of(reason) is not None:        # (the reason names the sizes)
        parts.append(ends(reason) + ". Ctrl-C ends the wait")
        return "loadcap run: %s" % "; ".join(parts)
    if lease.get("cpu_cores") is not None and lease.get("ram_gb") is not None:
        need = "needs %s and %g GB" % (cores(lease["cpu_cores"]), round(lease["ram_gb"], 1))
        free = lease.get("free")
        if free:
            need += ", free for jobs: %s and %g GB" % (cores(free["cpu_cores"]), free["ram_gb"])
        parts.append(need)
    held = lease.get("held_by")
    if held:
        first = held[0]
        more = " and %d more" % (len(held) - 1) if len(held) > 1 else ""
        parts.append("held by '%s' (running %s)%s" % (plain(first.get("label")) or "a job", ago(now - (first.get("since") or now)), more))
    elif held is not None:
        parts.append("no loadcap job is running")
    parts += filter(None, [ends(reason)])
    return "loadcap run: %s" % "; ".join(parts)


def first_waits(lease, leases):
    """What the first in the queue waits for, for the line of a job behind it while no loadcap job runs, or "". leases: GET /leases. (Such a
    job "waits for the jobs ahead of it", and none of them runs: that alone looks like a queue that is stuck.)"""
    first = next((l for l in leases if l.get("status") == "queued" and l.get("position") == 1 and l.get("backend") == lease.get("backend")), None)
    if lease.get("held_by") != [] or not first or lease.get("position") in (None, 1) or first.get("reason") in (None, "", "waiting"):
        return ""
    return "; the first in the queue waits too (%s); this one starts by itself when it is its turn" % plain(first["reason"], 200)


def alone(lease):
    """The line for a job that starts below the RAM headroom (lease: with "alone", the GB expected to stay free), or None."""
    if (lease or {}).get("alone") is None:
        return None
    return "loadcap run: runs below the RAM headroom, as no other loadcap job is running: as little as %.1f GB may stay free, and " \
           "nothing else is started next to it until there is more" % lease["alone"]


class Waiting(object):
    """Decides when the next line is due."""

    def __init__(self, quiet=False, out=None, clock=time.monotonic):
        self.quiet, self.out, self.clock = quiet, out, clock
        self.first = self.at = self.last = None

    def update(self, lease, leases=()):
        """leases: all of GET /leases"""
        if self.quiet:
            return
        # (the numbers in a reason move all the time: a change is another kind of reason, another place in the queue or
        # another job that holds the machine)
        held = lease.get("held_by") or [{}]
        key = (re.sub(r"[\d.]+", "#", lease.get("reason") or ""), lease.get("position"), held[0].get("job_id"))
        t = self.clock()
        if self.at is not None and t - self.at < (EVERY_S if key == self.last else CHANGE_S):
            return
        if self.first is None:
            self.first = t
        self.at, self.last = t, key
        print(describe(lease, time.time()) + first_waits(lease, leases), file=self.out or sys.stderr, flush=True)

    def over(self):
        if self.first is not None:
            elapsed = ago(self.clock() - self.first)
            print("loadcap run: starting now, after %s in the queue" % elapsed, file=self.out or sys.stderr, flush=True)
