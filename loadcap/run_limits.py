"""`loadcap run --max-cpu N`, and limits that are changed while a command runs: the part of `loadcap run`.

The CPU limit is held by the kernel (Linux with a systemd user session that has the cpu controller) or by the coordinator
(core/job_limits.py). A memory limit that somebody changes for a running job (PUT /jobs/<id>/limits) comes through a small
file per job, which the coordinator writes and `loadcap run` looks at once a second. A file and not a request: that also
works from an agent's sandbox, and costs next to nothing.
"""
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error

from . import run_max_wait, run_memory, run_wait, service, system

KEY = run_memory.CPU_KEY        # in config.json: the limit of every run that does not say --max-cpu
LEAST = 0.5                     # cores; with less, a program that uses the whole machine would mostly stand still
LOOK_S = 1.0
AGAIN_S = 30.0                  # a memory watcher that doesn't start or is killed again and again is tried again this often
TELL_S = 10.0                   # ...and the coordinator, when it couldn't be told about it
JOB = re.compile(r"j_[0-9a-f]{1,32}\Z")

NOW_TIMES = 1.5                 # the memory limit to type for a job that uses too much: so many times what it uses now

# why the coordinator doesn't hold a limit (the others: core/job_limits.py), when that is over in a moment
NOT_YET = "loadcap sets it in a few seconds"
NO_PEER = "loadcap waits for the answer of the other program that slows jobs down here (LOADCAP_PEER_PIDS_CMD)"

NO_UNDO = "No undo from here: your limits are locked in config.json, so they can only be made stricter."
NONE = "no limits of its own"
NESTED = "inside another loadcap job: only a whole job can be held to a limit"


class Cpu(object):
    """What one run does about --max-cpu. flag, cpu: --max-cpu and --cpu, None when not given. project: max_cpu from the
    project's .loadcap.json."""

    def __init__(self, flag, cpu, project=None):
        self.asked, self.size, self.project = flag is not None, max(LEAST, cpu or 0), project
        self.cores, self.source = (flag or None, "--max-cpu") if self.asked else \
            run_memory.unasked(KEY, run_memory.default(KEY, "cores"), project, self.size)
        self.why_not = run_max_wait.GONE            # where nobody holds it, as in run_max_wait.unconfirmed; None: somebody does

    def nested(self, outer=None):
        """outer: the limit of the job around this command. One that is no higher holds this command too."""
        if not self.asked:
            # (the run around it has the user's default already)
            self.cores, self.source = run_memory.unasked(KEY, None, self.project, self.size)
        self.why_not = None if self.cores and outer and outer <= self.cores else NESTED

    def registered(self, answer):
        """The coordinator's answer to POST /jobs: one that knows the limit repeats it."""
        self.why_not = None if answer.get("max_cpu") else run_max_wait.OLD

    def by_kernel(self):
        """May the kernel hold it? That is known only when the command is there, right before it starts."""
        return bool(self.cores) and sys.platform.startswith("linux")

    def check(self, held=False):
        """Before the command starts. Nobody holds the limit: with --max-cpu the command must not start, with only a
        default (config.json, .loadcap.json) it runs, and that is said once."""
        if not self.cores or not self.why_not or held:
            return
        if self.asked:
            raise run_max_wait.NotConfirmed(["--max-cpu"], self.why_not)
        print("loadcap run: no CPU limit for this run: %s can't be held %s" % (self.source, self.why_not), file=sys.stderr, flush=True)
        self.cores = None

    def only_there(self):
        """Can only a coordinator hold what was asked for? Then that is checked at once, and not after the wait in the queue."""
        return bool(self.asked and self.cores) and not self.by_kernel()


# ------------------------------------------------------------------------------------------- the file of a job
def folder(run_dir, port):
    return os.path.join(run_dir, "limits-%d" % port)


def my_folder():
    return folder(os.path.join(service.home(), "run"), service.port())


def _path(where, jid):
    if not JOB.match(jid or ""):
        raise ValueError("not a job id")
    return os.path.join(where, jid + ".json")


def leave(where, jid, gb):
    """The coordinator: the memory limit of this job is now gb (None: none)."""
    system.private_folder(where)
    path = _path(where, jid)
    with open(path + ".tmp", "w") as f:
        json.dump({"max_ram": gb}, f)
    os.replace(path + ".tmp", path)


def remove(where, jid):
    try:
        os.remove(_path(where, jid))
    except (OSError, ValueError):
        pass


def look(where, jid):
    """-> (gb or None,), or None: nothing was changed, or the file makes no sense."""
    try:
        with open(_path(where, jid)) as f:
            gb = json.loads(f.read(200))["max_ram"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if gb is None:
        return (None,)
    return (float(gb),) if isinstance(gb, (int, float)) and not isinstance(gb, bool) and 0 < gb < math.inf else None


class Follow(object):
    """While the command runs: a new memory limit is handed to `memory` (run_memory.Limit), and tell(word) says when nobody holds
    the limit (a key of run_memory.TROUBLE), and when somebody does again (run_memory.OK)."""

    def __init__(self, memory, jid, tell):
        self.memory, self.jid, self.where, self.tell = memory, jid, my_folder(), tell
        self.known = self.told = self.again = None      # the trouble as last seen and as told, and when a new watcher is due
        self.tell_at = 0.0
        self.last, self.stop, self.lock = None, threading.Event(), threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self.stop.wait(LOOK_S):
            self.once()
            self.watcher(time.monotonic())

    def watcher(self, t):
        """Only what a whole look later is still so is told: a new watcher may be killed at once, like the ones before it."""
        trouble = self.memory.trouble
        if trouble != self.known:
            self.known = trouble
            if not trouble and self.memory.gb:
                print("loadcap run: the memory limit is held again", file=sys.stderr, flush=True)
                self.memory.how.quiet = False
        if trouble != self.told and t >= self.tell_at:
            try:
                self.tell(trouble or run_memory.OK)
                self.told = trouble
            except Exception as e:
                if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                    self.told = trouble         # (an older coordinator, or it doesn't know the job: asking again changes nothing)
                else:
                    self.tell_at = t + TELL_S
        if not trouble:
            self.again = None
        elif self.again is None:
            self.again = t + AGAIN_S
        elif t >= self.again:
            self.again = t + AGAIN_S
            new = self.memory.another()         # (can take a while, so without the lock: the end of the command waits for that)
            with self.lock:
                if new and (self.stop.is_set() or not self.memory.trouble):
                    new.over(None)
                elif new:
                    self.memory.take(new)

    def once(self):
        with self.lock:
            new = look(self.where, self.jid)
            if new is not None and new != self.last:
                self.last = new
                self.memory.change(new[0])

    def end(self):
        """The command has ended: a limit that was set in its last second still explains why."""
        self.stop.set()
        self.once()


# ----------------------------------------------------------------------------------------------- `loadcap limits`
def words(max_cpu, max_ram):
    """"at most 4 cores and 8 GB", or ""."""
    size = run_wait.size(max_cpu, max_ram)
    return "at most " + size if size else ""


def not_held(job):
    """The limits of a job, or in the answer to who sets them, that nobody holds now: a sentence for each."""
    return [run_memory.not_held(what, job[key]) for what, key in (("CPU", "max_cpu_problem"), ("memory", "max_ram_problem")) if job.get(key)]


def words_of(job):
    """The limits of a job from GET /state or GET /jobs/<id>, or "". One that isn't held is never named without saying so."""
    out = words(job.get("max_cpu"), job.get("max_ram"))
    return "; ".join([out] + not_held(job)) if out else out


def over_now(j, gb=None, cores=None, total=None):
    """What can be done at once about a running job that uses far more than it asked for. j: as in GET /state or its row. gb: the memory it
    uses; cores: what it asked for. None: that isn't too much. total: the GB of the machine (it never gets to a limit above that).
    -> [command and what it does, ...]"""
    follows = j.get("waiter_pid") is not None       # (nobody could hold the limit of another client's job)
    out = ["`loadcap stop %s` ends it" % j["id"]] if gb else []
    if gb and follows and not j.get("max_ram") and not system.WINDOWS:     # (there it can't be changed any more: _ram_check in job_limits.py)
        most = math.ceil(gb * NOW_TIMES)
        out += [] if total and most >= total else ["`loadcap limits --job %s --max-ram %d` ends it if it goes over %d GB" % (j["id"], most, most)]
    if cores and follows and not j.get("max_cpu"):
        out.append("`loadcap limits --job %s --max-cpu %g` holds it to %s" % (j["id"], max(cores, LEAST), run_wait.cores(max(cores, LEAST))))
    return out


class OlderCoordinator(Exception):
    """From before 0.6.0: it knows no limits of single jobs, not even that a job has one."""


def change(api, jid, **limits):
    """For `loadcap limits --job <id>`: change(api, jid, max_cpu=4, max_ram=None). A number, or None for no limit; what is
    not named stays. -> what to print: the limits now in force, and the command that undoes the change (nothing named: only
    the limits). A refusal is the HTTPError of api()."""
    before = api("GET", "/jobs/%s" % jid)
    if "max_ram" not in before:
        raise OlderCoordinator()
    was = words(before.get("max_cpu"), before.get("max_ram")) or NONE
    name = "'%s'" % run_wait.plain(before.get("label") or "a job", 100)
    if not limits:
        return "%s: %s" % (name, words_of(before) or NONE)
    r = api("PUT", "/jobs/%s/limits" % jid, limits)
    new = words(r["max_cpu"], r["max_ram"]) or NONE
    back = " ".join("--%s %s" % (k.replace("_", "-"), "%g" % before[k] if before.get(k) else "off") for k in sorted(limits))
    if not_held(r):
        said = "set for this job, but %s. loadcap keeps trying" % "; ".join(not_held(r))
    else:
        said = "now in force (set for this job)" if new != NONE else "any more" if was != NONE else "(as before)"
        said += "" if new == was else ", had none before" if was == NONE else ", was " + was
    return "%s: %s %s\n%s" % (
        name, new, said,
        NO_UNDO if r.get("locked") else "Undo: loadcap limits --job %s %s" % (r["job_id"], back))
