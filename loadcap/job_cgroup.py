"""Linux: the cgroup in which `loadcap run` has put a command (run_memory.Scope), and the limits the kernel holds there.

`loadcap run` sets them before the command starts. The coordinator changes them while it runs: it is the same user, and
finds the cgroup through /proc of the job's process, so nobody has to tell it a path."""
import os
import re

ROOT = "/sys/fs/cgroup"
PREFIX = "loadcap-run-"
PERIOD_US = 100000              # of cpu.max (the kernel's own default)
OURS = re.compile(r".*/%s(\d+)-\d+\.scope/job(?=/|$)" % PREFIX)


def cgroup_of(pid):
    """The process's cgroup (v2), or ""."""
    try:
        with open("/proc/%d/cgroup" % pid) as f:
            return next((line[3:].rstrip("\n") for line in f if line.startswith("0::")), "")
    except OSError:
        return ""


def write(folder, name, text):
    with open(os.path.join(folder, name), "w") as f:
        f.write(text)


def read(folder, name):
    with open(os.path.join(folder, name)) as f:
        return f.read()


def of(pid):
    """The folder with the limits of the command that `loadcap run` started as this process, or None. Not for a process inside
    such a command: a job of its own in there (an agent's, from its sandbox) has no say in the limits of the one around it."""
    m = OURS.match(cgroup_of(pid))
    folder = ROOT + m.group(0) if m and int(m.group(1)) == pid else None        # (the scope is named after it: run_memory.Scope)
    return folder if folder and os.path.isdir(folder) else None


def limited(path):
    """Is there a CPU or memory limit on this cgroup or its parents that a process would leave by going into a scope of the user's systemd?
    (`systemd-run --scope -p MemoryMax=8G`, a slice, the service of a CI runner. Not one on all of the user: that holds there too.)"""
    there = "/user.slice/user-%d.slice/user@%d.service/app.slice/" % (os.getuid(), os.getuid())
    while path.strip("/") and not there.startswith(path + "/"):
        for name in ("memory.max", "memory.high", "memory.swap.max", "cpu.max", "cpuset.cpus"):
            try:
                if read(ROOT + path, name).split()[:1] not in ([], ["max"]):
                    return True
            except OSError:         # (no such controller here)
                pass
        path = os.path.dirname(path)
    return False


def _controller(folder, name):
    """Have this controller for the folder. OSError where systemd has not given it to the user."""
    top = os.path.dirname(folder)
    if name not in read(top, "cgroup.controllers").split():
        raise OSError("no %s controller here" % name)
    if name not in read(top, "cgroup.subtree_control").split():
        write(top, "cgroup.subtree_control", "+" + name)


def can_ram(folder):
    """Have the memory of the folder counted, before the command starts: what it used earlier would never count. -> is it?"""
    try:
        _controller(folder, "memory")
        return True
    except OSError:
        return False


def cpu_max(folder):
    """The cores that the kernel holds the command to, or None."""
    try:
        quota, period = read(folder, "cpu.max").split()
        return None if quota == "max" else float(quota) / float(period)
    except (OSError, ValueError):
        return None


def set_cpu(folder, cores):
    """At most this many cores on average (None: no limit). -> does the kernel hold it? If not, cpu_max says what it holds."""
    try:
        if cores is None and not os.path.exists(os.path.join(folder, "cpu.max")):
            return True
        _controller(folder, "cpu")
        quota = "max" if cores is None else str(max(1000, int(cores * PERIOD_US)))
        write(folder, "cpu.max", "%s %d" % (quota, PERIOD_US))
        return read(folder, "cpu.max").split() == [quota, str(PERIOD_US)]
    except (OSError, ValueError):
        return False


def cpu_throttled(folder):
    """Has the kernel held the command back so far?"""
    try:
        return int(dict(line.split() for line in read(folder, "cpu.stat").splitlines()).get("nr_throttled", 0)) > 0
    except (OSError, ValueError):
        return False


def set_ram(folder, limit):
    """At most this many bytes, without swap (None: no limit). OSError when the kernel does not take it: then the files are as before."""
    if limit is None and not os.path.exists(os.path.join(folder, "memory.max")):
        return
    _controller(folder, "memory")
    before = []
    try:
        for name, text in (("memory.swap.max", "max" if limit is None else "0"), ("memory.oom.group", "1"),     # (all of it or nothing)
                           ("memory.max", "max" if limit is None else str(limit))):
            try:
                before.append((name, read(folder, name).strip()))
            except OSError:
                pass
            write(folder, name, text)
        got = read(folder, "memory.max").strip()    # (the kernel rounds down to whole pages)
        if (got != "max") if limit is None else not (got.isdigit() and 0 < int(got) <= limit):
            raise OSError("the limit was not taken")
    except OSError:
        for name, text in reversed(before):
            try:
                write(folder, name, text)
            except OSError:
                pass
        raise


def ram_used(folder):
    """Bytes that a limit would have to leave room for: without the file cache, which the kernel gives back by itself. None: not known."""
    try:
        stat = dict(line.split() for line in read(folder, "memory.stat").splitlines())
        try:
            swap = int(read(folder, "memory.swap.current"))
        except (OSError, ValueError):
            swap = 0
        return max(0, int(read(folder, "memory.current")) - int(stat["active_file"]) - int(stat["inactive_file"])) + swap
    except (OSError, ValueError, KeyError):
        return None
