"""How a `loadcap run` command ended, when the coordinator could not be told (it is restarting, or away for hours).

`loadcap run` then leaves a small file per job in LOADCAP_HOME/run/endings-<port>/, and the coordinator reads and removes it
when it is back (Core.take_endings). In an agent's sandbox the loadcap home cannot be written to: no file, and the
coordinator says that it does not know how the command ended.

Another file says which process the command is, from its start until the coordinator has heard of it. If `loadcap run` is
killed (kill -9) before that, the coordinator reads there that the command runs, and keeps its place (Core._reap_waiters)."""
import json
import math
import os
import re
import signal
import stat
import time
import urllib.error

from . import process_id, run_guard, service

NAME_RE = re.compile(r"(j_[0-9a-f]{1,32})\.json$")
ENDS = ("done", "failed", "stopped", "cancelled", "refused", "not_started")
ENDED, BEGUN = ".json", ".begun"        # the two files of a job
MAX_BYTES = 4096
# The reason of a running job whose command runs outside the queue (Core.runs_directly): it holds no lease, and nothing
# pauses, stops or slows it. It ends when its `loadcap run` says so, or has gone.
DIRECT_REASON = "runs directly, outside the queue, because loadcap did not answer"
DIRECT_ORPHAN = "runs directly, outside the queue; its loadcap run is gone, so how it ends will not be known"
DIRECT_UNKNOWN = "ran directly, outside the queue; how it ended is not known"
KILLED = "its loadcap run was killed"       # ...and with it the command (run_guard.py)
BY_GUARD = ("loadcap run: the memory guard stopped this command because memory ran short (exit code %d). The command itself "
            "did not fail: run it again when more memory is free, or with fewer workers")
AGAIN = ("loadcap run: loadcap stopped this command (exit code %d) and starts it again by itself when there is room, as Resume was "
         "pressed. Don't start it a second time")
ASK_FIRST = "An agent that didn't do this asks its user before it starts the command again"
BY_USER = ("loadcap run: this command was ended with `loadcap stop`, `loadcap cancel` or in the dashboard (exit code %d). It did not fail by "
           "itself. " + ASK_FIRST)
RAN_OUT = "killed by the system because memory ran out"        # (Linux: for the history)
BY_SYSTEM = ("loadcap run: the system killed this command because memory ran out (exit code %d). Before you run it again, close other "
             "programs or give it fewer workers. With --ram N it waits until N GB are free")
PART_BY_SYSTEM = ("loadcap run: memory ran out while this command ran, and the system killed a program. If that was one of the command's "
                  "own, this is why it failed (exit code %d). Before you run it again, close other programs or give it fewer workers")
STOPPED = 128 + 15              # what `kill` gives: for a command that loadcap ended and that returned 0
TELL_S = 5.0                    # so long the shell waits for its prompt when the coordinator hangs
AT_ONCE = 200                   # files read in one look
KEEP_S = 30 * 86400.0           # a file for a job this database does not know (another LOADCAP_DB) is kept this long


def folder(run_dir, port):
    return os.path.join(run_dir, "endings-%d" % port)


# ------------------------------------------------------------------------------------------------ `loadcap run`
BY_SIGNAL = {"SIGINT": "interrupted (Ctrl-C)", **{n: "ended from outside (%s)" % n for n in ("SIGTERM", "SIGKILL", "SIGHUP")},
             # (SIGPIPE is no crash: `... | head` has read enough)
             **{n: "crashed (%s)" % n for n in ("SIGABRT", "SIGBUS", "SIGFPE", "SIGILL", "SIGSEGV", "SIGSYS", "SIGTRAP")}}


def oom_kills():
    """How many processes Linux has killed since it started because memory ran out. None: another system, or it doesn't say."""
    try:
        with open("/proc/vmstat") as f:
            return next((int(line.split()[1]) for line in f if line.startswith("oom_kill ")), None)
    except (OSError, ValueError, IndexError):
        return None


def ran_out(before):
    """Has the system killed a process for memory since oom_kills() was `before`?"""
    return before is not None and (oom_kills() or 0) > before


def killed(rc):
    """SIGKILL, also when a shell around the command reports it."""
    return rc in (-9, 137)


def by_system(rc, code):
    """What to say of a command that failed while the system killed something for memory, or None: Ctrl-C or `kill` ended it. (It may have
    been a worker, and a test runner only says that it lost one.)"""
    if killed(rc):
        return BY_SYSTEM % code
    return PART_BY_SYSTEM % code if rc > 0 and rc not in (130, 143) else None


def why_failed(rc, short=False):
    """How a command failed, for the history. rc: as subprocess has it (below 0: a signal ended it). short: ran_out()."""
    if short and killed(rc):
        return RAN_OUT
    if rc == 0xC000013A:        # (Windows)
        return "interrupted (Ctrl-C)"
    if rc == 0xC0000142:        # (a DLL could not be initialised)
        return "it or a program of it could not start (0xC0000142): mostly its console window is gone"
    if rc >= 0:
        return "exit code %d" % rc if rc < 2 ** 31 else "crashed (0x%X)" % rc       # (Windows: 0xC0000005 is a wrong memory access)
    try:
        name = signal.Signals(-rc).name
    except ValueError:
        name = "signal %d" % -rc
    return BY_SIGNAL.get(name, "ended by " + name)


def tell(api, jid, body, pid=None, session=None):
    """Report the end of a job; leave it in a file if nobody could be told. pid: the command's process, if it was
    started for this job. session: the session that ends with it. -> the answer, {} without one. None: nobody answers, so there is
    nothing more to ask now. (The coordinator gives the lease back and ends the session when it reads the file, or sees us gone.)"""
    ended = time.time() - body.get("ended_s_ago", 0)        # (before the request: it can take long to fail)
    try:
        return api("POST", "/jobs/%s/state" % jid, body, timeout=TELL_S) or {}
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            leave(jid, body, pid, session, ended)   # (below that it has answered: it does not know the job)
    except Exception:
        leave(jid, body, pid, session, ended)
        return None
    finally:
        if pid:
            remove(mine(), jid, BEGUN)          # (an older coordinator doesn't)
    return {}


def begun(jid, pid):
    """The command of this job has just been started as this process. -> written"""
    who = process_id.myself(pid)
    return bool(who) and _write(jid + BEGUN, who)


def by_loadcap(answer, code):
    """What to say when loadcap has ended the command, or None: the memory guard, or somebody with `loadcap stop`, `cancel`, `top` or the
    dashboard. Else an agent sees only an exit code (143, or one of the command's own: make and ninja catch the signal), takes it for a
    failure and starts again what its user has just stopped. Or it sees 0: turbo and dotnet end so when they are stopped, with nothing built. Then
    `loadcap run` returns STOPPED. answer: what tell got."""
    job = (answer or {}).get("job") or answer or {}           # (the sandbox queue's has the job in it)
    if not code:
        if job.get("reason") == "guard" and job.get("state") == "finished" and job.get("end_reason") != "failed":
            return None         # (it was only asked to end soon, and was done before)
        code = STOPPED
    if job.get("again"):
        return AGAIN % code
    if job.get("reason") == "guard" and job.get("desired") == "paused":
        return BY_GUARD % code
    # (pausing: children of it still end. One that was only paused is finished by now)
    stopped = job.get("reason") == "user" and job.get("state") in ("paused", "pausing")
    return BY_USER % code if stopped or job.get("cancel") else None


def leave(jid, body, pid=None, session=None, ended=None):
    """-> written"""
    note = {k: body[k] for k in ("end_reason", "reason", "run_s", "cpu_s", "memory_limit_gb") if body.get(k) is not None}
    note.update(pid=pid, session=session, ended_at=ended or time.time())
    return _write(jid + ENDED, note)


def mine():
    return folder(os.path.join(service.home(), "run"), service.port())


def ours():
    """Is the coordinator that is asked the one of this loadcap home and port? (LOADCAP_URL can name another.)"""
    return service.own_url()


def place():
    """The folder for these files, or None: another coordinator would never look here."""
    return mine() if ours() and os.path.isdir(service.home()) else None


def _write(name, note):
    """-> written"""
    folder = place()
    return folder is not None and run_guard.put(folder, name, note)


# ------------------------------------------------------------------------------------------------ the coordinator
def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


def _load(path, name):
    """What is in such a file, or None. Never follows a link, never waits for a FIFO."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(os.path.join(path, name), flags)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            note = json.loads(f.read(MAX_BYTES + 1)[:MAX_BYTES].decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
    return note if isinstance(note, dict) else None


def running(path, jid):
    """(pid, birth) of the command of a job, as its `loadcap run` left it, or None. (It may have ended since.)"""
    note = _load(path, jid + BEGUN) or {}
    pid, born = note.get("pid"), note.get("birth")
    return (pid, float(born)) if isinstance(pid, int) and pid > 1 and _number(born) else None


def read(path, jid):
    """The ending left for a job, or None. Believes only what fits."""
    note = _load(path, jid + ENDED)
    if not note or note.get("end_reason") not in ENDS or not _number(note.get("ended_at")):
        return None
    out = {"end_reason": note["end_reason"], "ended_at": float(note["ended_at"])}
    out.update({k: note[k] for k in ("run_s", "cpu_s", "memory_limit_gb") if _number(note.get(k))})
    out.update({k: note[k][:300] for k in ("reason", "session") if isinstance(note.get(k), str) and note[k]})
    out["pid"] = note["pid"] if isinstance(note.get("pid"), int) and note["pid"] > 1 else None
    return out


def waiting(path, after=""):
    """The ids of the jobs an ending was left for, at most AT_ONCE: those behind `after` first, then from the beginning."""
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return []
    ids = [m.group(1) for m in map(NAME_RE.match, names) if m]
    return ([i for i in ids if i > after] + [i for i in ids if i <= after])[:AT_ONCE]


def remove(path, jid, what=ENDED, older_than=0.0):
    path = os.path.join(path, jid + what)
    try:
        if not older_than or time.time() - os.lstat(path).st_mtime > older_than:
            os.unlink(path)
    except OSError:
        pass
