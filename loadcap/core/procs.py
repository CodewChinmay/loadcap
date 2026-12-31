"""Processes: identity (pid + start time), process groups, terminals, priority and memory footprint,
the peer throttler, agent child discovery and the external cap file."""
import contextlib
import ctypes
import ctypes.util
import json
import shlex
import shutil
import subprocess
import sys
import threading
import time

import psutil

from .. import job_memory, process_id, system
from ..system import os
from .config import (PEER_PIDS_CMD, PID_START_TOLERANCE_S, PS)


def now():
    return time.time()


# When the machine started, by the clock as it was when this process did (Linux counts a process's start from there)
try:
    _BOOTED = psutil.boot_time()
except Exception:           # (a container that hides /proc/stat)
    _BOOTED = 0.0


def _boot_id():
    """Linux: which start of the machine this is. None elsewhere, or when it can't be told."""
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip() or None
    except OSError:
        return None


def keep_boot(db):
    """As long as the machine runs, every coordinator counts from the same _BOOTED. Setting the clock moves boot_time(), and
    after a restart the jobs on record would otherwise all seem to have ended."""
    global _BOOTED
    boot = _boot_id()
    if boot is None:
        return
    kept = db.kv_get("booted", None)
    if isinstance(kept, dict) and kept.get("id") == boot:
        _BOOTED = kept["at"]
    else:
        db.kv_set("booted", {"id": boot, "at": _BOOTED})


def _created(p):
    """When psutil.Process p was created, as a number that stays the same for as long as it lives. It is what tells
    a job's process from another one with the same pid, and create_time() is no good for that: since psutil 7.1 it
    follows the system clock, so after the clock was set (time sync, waking up) every process seemed to be another."""
    try:
        t = p._proc.create_time(monotonic=True)
    except (AttributeError, TypeError):         # an older psutil: its create_time() stays the same
        return p.create_time()
    return t if sys.platform == "darwin" else t + _BOOTED       # (macOS: the kernel's own record, never changed)


def proc_started(pid):
    """When the process with this pid was created, or None if there is no such process. A number to compare: as a time it is
    wrong once the clock has been set (start_time)."""
    try:
        return _created(psutil.Process(int(pid)))
    except Exception:
        return None


def start_time(started):
    """What proc_started() said, as a time by the clock as it is now, to be shown and compared with other times."""
    if started is None or sys.platform == "darwin" or _boot_id() is None:
        return started
    try:
        return started - _BOOTED + psutil.boot_time()
    except Exception:
        return started


def proc_state(pid, started):
    """Is the process recorded as (pid, creation time) still there? "alive", "dead" (no such pid, a
    zombie, or the pid now belongs to a process created at another time) or "unknown": the process
    could not be inspected (psutil.AccessDenied or any other error), which is NOT "dead". A record
    without a creation time (a row from before the column existed) is judged by the pid alone."""
    try:
        p = psutil.Process(int(pid))
        if p.status() == psutil.STATUS_ZOMBIE:      # exited, not reaped yet
            return "dead"
        if started is None:
            return "alive"
        return "alive" if abs(_created(p) - started) <= PID_START_TOLERANCE_S else "dead"
    except psutil.NoSuchProcess:                    # includes psutil.ZombieProcess
        return "dead"
    except Exception:
        return "unknown"


_libproc = None


def _lib():
    """macOS' library for what psutil doesn't tell of a process."""
    global _libproc
    if _libproc is None:
        _libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
    return _libproc


def _group_pids(pgid):
    """The pids the kernel lists for a process group, or None where it can't be asked (then the whole process table is
    gone through). macOS only: a job is looked at every few seconds, and a Mac has several hundred processes."""
    if sys.platform != "darwin":
        return None
    try:
        room = 256
        while room <= 1 << 20:
            buf = (ctypes.c_int32 * room)()
            ctypes.set_errno(0)
            got = _lib().proc_listpids(2, ctypes.c_uint32(int(pgid)), buf, ctypes.sizeof(buf))       # 2: PROC_PGRP_ONLY
            if got < 0 or (got == 0 and ctypes.get_errno()):
                return None
            if got < ctypes.sizeof(buf):
                return [pid for pid in buf[:got // 4] if pid > 0]
            room *= 4               # full: there may be more
    except Exception:
        pass
    return None


def group_members(pgid):
    """Pids of the processes in process group `pgid` that still run (zombies don't count), or None
    if the process table cannot be read."""
    if system.group_members is not None:
        return system.group_members(pgid)
    pids = _group_pids(pgid)
    if pids is None:
        try:
            pids = psutil.pids()
        except Exception:
            return None
    out = []
    for pid in pids:
        try:
            if os.getpgid(pid) != pgid:
                continue
        except OSError:         # gone meanwhile, a zombie (macOS), or not ours to look at
            continue
        try:
            # Linux answers getpgid for a zombie too: an exited, unreaped leader is not a member that runs
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                continue
        except psutil.Error:
            continue
        out.append(pid)
    return out


TABLE_S = 1.0           # so long one look at all processes is good for, where several jobs are measured one after the other
_look = threading.local()


@contextlib.contextmanager
def one_look():
    """In here group_others goes through the processes of the machine once for all jobs, not once for each: there may be a thousand, and
    that was most of what the coordinator cost with many jobs. For measuring only: whoever sends signals has to look again."""
    if getattr(_look, "on", False):
        yield
        return
    _look.on, _look.table = True, None
    try:
        yield
    finally:
        _look.on, _look.table = False, None


@contextlib.contextmanager
def same_jobs():
    """In here Core.job() reads each job from the database once: an answer about 200 waiting jobs asked 2,000 times for the same few that
    run. For answers only: nothing that changes a job may be called in here."""
    outer = getattr(_look, "jobs", None)
    if outer is None:
        _look.jobs = {}
    try:
        yield
    finally:
        _look.jobs = outer


def jobs_read():
    """{id: row or None} within same_jobs, else None"""
    return getattr(_look, "jobs", None)


def _processes():
    """All processes: {pid: (parent, group, ...)}, {parent: its children}, {group: its members}. The last two without the coordinator
    and its parent: a `loadcap run` in the job may have started it."""
    kept = getattr(_look, "table", None)
    if kept and time.monotonic() - kept[0] < TABLE_S:
        return kept[1]
    at = time.monotonic()
    table = job_memory.Mac() if sys.platform == "darwin" else job_memory.Linux()
    there = {pid: i for pid, i in ((pid, table.info(pid)) for pid in table.pids()) if i}
    kids, groups, not_ours = {}, {}, (os.getpid(), os.getppid())
    for pid, i in there.items():
        if pid not in not_ours:
            groups.setdefault(i[1], []).append(pid)
            if pid > 1:
                kids.setdefault(i[0], []).append(pid)
    if getattr(_look, "on", False):
        _look.table = (at, (there, kids, groups))
    return there, kids, groups


def group_others(pgid):
    """[(pid, start time)]: what the processes of a group have started, and what those have, that is in another group. A parent comes
    before its children. turbo, pnpm 11, `timeout` and others give every command that they start a group of its own. Not what has
    been handed to pid 1 since: a build daemon may work for others too. (Windows: a job's group has all of it.)"""
    if system.group_members is not None:
        return []
    try:
        there, kids, groups = _processes()
    except (OSError, ValueError):
        return []
    todo, out = sorted(groups.get(pgid, ())), []
    seen = set(todo)
    for pid in todo:                        # (it grows)
        new = [k for k in kids.get(pid, ()) if k not in seen]
        seen.update(new)
        todo += new
        out += [(pid, proc_started(pid))] if there[pid][1] != pgid else []
    return [(pid, started) for pid, started in out if started is not None]


def shared_servers(pgid):
    """The .NET compile servers in a group whose starter has ended. The next build of any project uses such a server, and would wait
    for as long as it is frozen with the job that happened to start it."""
    members, out = group_members(pgid) or [], []
    for pid in members if system.group_members is None else ():
        try:
            p = psutil.Process(pid)
            if pid != pgid and p.ppid() not in members and any(os.path.basename(a).startswith("VBCSCompiler") for a in p.cmdline()[:3]):
                out.append(pid)
        except PROC_ERRORS:
            pass
    return out


def has_terminal(pid):
    """The process has a controlling terminal: started by hand in a shell that watches its jobs. Stopping
    it would hand the terminal back to that shell ("suspended"), so such a process is never stopped."""
    try:
        return process_id.terminal(psutil.Process(int(pid))) is not None
    except Exception:
        return False


proc_footprint = system.footprint or job_memory.footprint       # (one definition: --max-ram counts with it too)


def proc_backgrounded(pid):
    """Is the process at background priority already (taskpolicy -b, or put there by whoever else
    manages it)? True / False, or None when that cannot be told. (macOS: the task's base priority,
    4 for a backgrounded task, from proc_pidinfo. getpriority(PRIO_DARWIN_PROCESS) answers for the
    caller, not for the pid.)"""
    try:
        buf = (ctypes.c_int32 * 24)()           # struct proc_taskinfo: 6 x uint64, then 12 x int32; pti_priority is the last
        if _lib().proc_pidinfo(int(pid), 4, ctypes.c_uint64(0), ctypes.byref(buf), ctypes.sizeof(buf)) != ctypes.sizeof(buf):
            return None
        return buf[23] <= 4
    except Exception:
        return None


LINUX = sys.platform.startswith("linux")
# Shell: is $1 still the process that ps_lstart saw? (Linux: in stat, the 20th word after the name is the start time.)
SAME_PROC = 'same() { was=$2; read -r stat 2>/dev/null </proc/$1/stat || return 1; set -- ${stat##*)}; [ "${20}" = "$was" ]; }'
SAME = SAME_PROC if LINUX else 'same() { [ "$(echo $(TZ=UTC LC_ALL=C %s -o lstart= -p "$1" 2>/dev/null))" = "$2" ]; }' % PS


def ps_lstart(pids):
    """{pid: its start time as `ps -o lstart=` prints it (UTC, C locale, single spaces)} for the pids
    that exist. The fan limit's watchdog (a shell) compares this text to tell a process from another
    one that got its pid later. Popen, not subprocess.run: one short call per watchdog.
    Linux: the number in /proc/<pid>/stat. Slim container images have no ps, and Alpine's can't say it."""
    pids = sorted({int(p) for p in pids if int(p) > 1})
    if LINUX:
        births = {p: process_id.birth(p) for p in pids}
        return {p: "%d" % b for p, b in births.items() if b is not None}
    if not pids:
        return {}
    try:
        out = subprocess.Popen([PS, "-o", "pid=,lstart=", "-p", ",".join(str(p) for p in pids)],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                               env={"TZ": "UTC", "LC_ALL": "C", "PATH": "/bin:/usr/bin"}).communicate(timeout=10)[0]
    except Exception:
        return {}
    got = {}
    for line in out.decode("utf-8", "replace").splitlines():
        w = line.split()
        if len(w) >= 2 and w[0].isdigit():
            got[int(w[0])] = " ".join(w[1:])
    return got


def peer_pgids():
    """Process groups a peer throttler already controls (LOADCAP_PEER_PIDS_CMD), or None when it gave no
    answer. Blocking (it starts a program): called off the event loop, and only while the fans are over the
    limit or a CPU cap is active."""
    if not PEER_PIDS_CMD:
        return frozenset()          # no peer throttler configured: nothing is guarded by anyone else
    try:
        r = subprocess.run(shlex.split(PEER_PIDS_CMD), capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return frozenset()          # configured but not installed: nothing is guarded by anyone else
    except Exception:
        return None                 # no answer: the caller keeps the list it has
    if r.returncode != 0:
        return None
    return frozenset(int(x) for x in r.stdout.split() if x.isdigit())      # one process group id per line


AGENT_HARNESS_NAMES = {"claude", "codex", "antigravity", "gemini", "claude-code"}
TIER3_EXCLUDE_BINS = {"git", "sqlite3", "npm", "pnpm", "yarn", "pip", "pip3", "uv", "brew", "ssh", "scp",
                      "zsh", "bash", "sh", "fish", "login", "tmux", "screen", "sudo", "launchctl", "taskpolicy"}
TIER3_SERVER_HINTS = ("mcp", "lsp", "language-server", "typescript-language-server", "pyright", "clangd",
                      "rust-analyzer", "gopls", "solargraph", "eslint_d")
# The desktop apps draw their windows in processes named "Claude Helper (Renderer)", "Claude Helper (GPU)" and so on
APP_HELPERS = tuple(n + " helper" for n in AGENT_HARNESS_NAMES)
INTERACTIVE_SHELLS = {"zsh", "bash", "sh", "fish", "tcsh", "csh", "login"}
# What reading another process can raise. On macOS, psutil's cmdline() (and name(), which uses it for long names)
# now and then raises SystemError for a process that is just ending (giampaolo/psutil#3024).
PROC_ERRORS = (psutil.Error, OSError, SystemError)


def job_descendants(pid):
    """Recursive descendant (pid, started) pairs for a job process, never including pid itself or the coordinator."""
    me, parent = os.getpid(), os.getppid()
    out = []
    try:
        kids = psutil.Process(int(pid)).children(recursive=True)
    except (psutil.Error, OSError, ValueError):
        return out
    for c in kids:
        if c.pid <= 1 or c.pid in (me, parent):
            continue
        st = proc_started(c.pid)
        if st is not None:
            out.append((c.pid, st))
    return out


def _is_interactive_tty_child(p):
    """True when `p` has a controlling terminal whose session leader is an interactive shell."""
    try:
        if process_id.terminal(p) is None:
            return False
        sid = os.getsid(p.pid)
        leader = psutil.Process(sid).name().lstrip("-").lower()
        return leader in INTERACTIVE_SHELLS
    except PROC_ERRORS:
        return True     # when unsure on a TTY process, treat as interactive (never SIGSTOP)


def _is_mcp_or_lsp(p, root_pids):
    """Heuristic for stdio MCP/LSP servers spawned directly by an agent harness."""
    try:
        cmd = " ".join(p.cmdline() or []).lower()
        if any(h in cmd for h in TIER3_SERVER_HINTS):
            return True
        if p.ppid() in root_pids:
            name = (p.name() or "").lower()
            if name in ("node", "python", "python3", "uvx", "npx") and ("server" in cmd or "stdio" in cmd):
                return True
    except PROC_ERRORS:
        return True
    return False


def discover_agent_children(exclude_pids=(), exclude_pgids=()):
    """Discover non-harness child processes spawned by coding agent CLIs (Claude, Codex, Antigravity, Gemini).
    Excludes harness binaries, MCP/LSP servers, lock-sensitive tools, interactive TTY shells, peer-throttled groups,
    and the coordinator itself. Returns {pid: (psutil.Process, started)}."""
    me, parent, my_pg = os.getpid(), os.getppid(), os.getpgrp()
    ex_pids = set(exclude_pids) | {me, parent, 0, 1}
    ex_pgids = set(exclude_pgids) | {my_pg}
    roots = []
    for p in psutil.process_iter():     # without attributes: an error in there would end the whole loop
        try:
            name = (p.name() or "").lower()
        except PROC_ERRORS:
            continue
        try:
            cmd = p.cmdline() or []
        except PROC_ERRORS:
            cmd = []
        base = os.path.basename(cmd[0]).lower() if cmd else ""
        if name in AGENT_HARNESS_NAMES or base in AGENT_HARNESS_NAMES:
            roots.append(p)
    root_pids = {r.pid for r in roots}
    found = {}
    for r in roots:
        try:
            kids = r.children(recursive=True)
        except PROC_ERRORS:
            continue
        for c in kids:
            if c.pid in ex_pids or c.pid in root_pids or c.pid in found:
                continue
            try:
                pg = os.getpgid(c.pid)
                if pg in ex_pgids:
                    continue
                name = (c.name() or "").lstrip("-").lower()
                cmd = c.cmdline() or []
                base = os.path.basename(cmd[0]).lower() if cmd else name
                if name in AGENT_HARNESS_NAMES or base in AGENT_HARNESS_NAMES:
                    continue
                if name in TIER3_EXCLUDE_BINS or base in TIER3_EXCLUDE_BINS or name.startswith(APP_HELPERS) or base.startswith(APP_HELPERS):
                    continue
                if _is_mcp_or_lsp(c, root_pids):
                    continue
                st = proc_started(c.pid)
                if st is not None:
                    found[c.pid] = (c, st)
            except PROC_ERRORS:
                continue
    return found


def write_external_cap(path, duty, bg):
    """Atomically publish loadcap's active CPU cap ({duty, bg, expires}) for cooperating tools to read."""
    if not path:
        return
    try:
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            return
        if not bg and duty >= 1.0:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            return
        tmp = path + ".tmp.%d" % os.getpid()
        payload = {"duty": round(max(0.20, min(1.0, float(duty))), 3), "bg": bool(bg),
                   "expires": time.time() + 15.0, "source": "loadcap"}
        with open(tmp, "w") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except OSError:
        pass


def kaggle_cli():
    """The kaggle CLI next to this Python (a venv / pipx install), else the one on PATH."""
    here = os.path.join(os.path.dirname(sys.executable), "kaggle")
    return here if os.path.exists(here) else (shutil.which("kaggle") or here)
