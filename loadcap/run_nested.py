"""`loadcap run` inside a command that `loadcap run` started. The outer command holds its cores and memory until it ends,
and it waits for the inner one: an inner one that queued would wait for ever. So it runs in the outer one's lease. When it was
left in the background and the outer command ends first, that lease stays until it has ended too (core/nested.py)."""
import os
import urllib.error

from . import process_id, run_endings, run_limits, run_wait, system


def runs(job):
    return job.get("state") != "finished" and not job.get("exited")


def among(lease, chain):
    """Is one of these ancestors a `loadcap run` that works in this lease? (The job itself may be over.)"""
    return any(pid in chain and process_id.birth(pid) == born for pid, born in lease.get("nested") or [])


def inside(job, chain, own_group):
    """Does a process with these ancestors and this process group really descend from the job's?"""
    group = job.get("launch_pgid")
    if (job.get("pid") or -1) in chain or (group and (group in chain or group == own_group)):
        return True
    # the `loadcap run` around it: its command may ask before it has told the coordinator that it started it
    waiter = job.get("waiter_pid")
    if waiter and waiter in chain and process_id.birth(waiter) == job.get("waiter_birth"):
        return True
    # in a container that shares the host's network the coordinator has no pid of the job, only what its processes are in there
    # (often pid 1, which ancestors() leaves out: everything in a container ends with it)
    if any((pid == 1 or pid in chain) and process_id.birth(pid) == born for pid, born in job.get("elsewhere") or []):
        return True
    if not waiter:
        return False
    # ...or that one was killed before it could tell: the command keeps its place, so one inside it that queued would wait for ever
    pid, born = not job.get("pid") and run_endings.running(run_endings.mine(), job["id"]) or (None, None)
    return pid in chain and process_id.birth(pid) == born


def cpu_limit(job):
    """The CPU limit of the job around this command, if it holds for what runs inside too. Not when the job is over, although its
    lease may still be there (core/nested.py): then nobody holds it any more."""
    why = job.get("max_cpu_problem") or ""
    return job.get("max_cpu") if runs(job) and (not why or why.startswith((run_limits.NOT_YET, run_limits.NO_PEER))) else None


def ram_limit(job):
    """The same for its memory limit. Its `loadcap run` started what holds that. A job that the coordinator has started again has none
    around it any more: there this process may be the one that has to hold it."""
    waiter = job.get("waiter_pid")
    there = waiter and process_id.birth(waiter) == job.get("waiter_birth")
    return job.get("max_ram") if there and runs(job) and not job.get("max_ram_problem") else None


def outer_lease(ask):
    """The granted lease of the job this process runs in, or None. ask: run_retry.Patient. LOADCAP_JOB_ID doesn't decide it: what
    a job left behind (a tmux server) keeps the variable, and tools such as tox start their commands without it."""
    try:
        held = [l for l in ask("GET", "/leases", expect=list)
                if l.get("status") == "granted" and l.get("backend") == "mac" and l.get("job_id")]
        if not held:
            return None
        chain, first = process_id.ancestors(), os.environ.get("LOADCAP_JOB_ID")
        for l in sorted(held, key=lambda l: l["job_id"] != first):
            job = ask("GET", "/jobs/%s" % l["job_id"], missing_ok=True)
            if job and job.get("backend") == "mac" and (among(l, chain) or runs(job) and
                                                        inside(job, chain, system.own_group(job.get("launch_pgid")))):
                return dict(l, **{k: v for k, v in (("max_cpu", cpu_limit(job)), ("max_ram", ram_limit(job))) if v})
    except urllib.error.HTTPError:
        pass
    return None


def around_command(own):
    """LOADCAP_RUN for the command: the process of this `loadcap run`, and the session that it has opened itself."""
    return "%d:%s" % (os.getpid(), own or "")


def forget_job():
    """This process is in no running job (outer_lease). What the environment still says about one is from a job that left this
    process behind (a tmux server, a daemon), and its session ends with it: a new job there would be refused or end too. A
    session that somebody chose, before that job or since, is another one than the job's `loadcap run` opened, and stays."""
    left = os.environ.pop("LOADCAP_RUN", "").partition(":")[2]
    os.environ.pop("LOADCAP_JOB_ID", None)
    if left and os.environ.get("LOADCAP_SESSION_ID") == left:
        del os.environ["LOADCAP_SESSION_ID"]


def stay(ask, lease):
    """Ask that the lease stays until this process has ended too. ask: run_retry.Patient. True: it does. False: it has just been
    given back, so this one has to queue. None: the coordinator can't do it (an older one, or it doesn't see this process in the job):
    the place is then lost when the outer command ends first, so nothing that needs a slot may start in it."""
    try:
        return None if ask("POST", "/leases/%s/nested" % lease["id"], {"waiter": process_id.myself()}, missing_ok=True) is None else True
    except urllib.error.HTTPError as e:
        return False if e.code == 409 else None


def left(st):
    """The leases in GET /state whose job is over while a run inside it goes on."""
    active = {j["id"] for j in st.get("jobs") or [] if runs(j)}
    return [l for l in st.get("leases") or [] if l.get("status") == "granted" and l.get("nested") and l.get("job_id") not in active]


def status_lines(st):
    labels = {j["id"]: j.get("label") for j in st.get("jobs") or []}
    return ["Still asked for: %s. '%s' (%s) has ended, but a loadcap run that it left in the background goes on (pid %s)" % (
        run_wait.size(l.get("cpu_cores"), l.get("ram_gb")) or "a place", run_wait.plain(labels.get(l["job_id"]) or "a job", 80), l["job_id"],
        ", ".join(str(pid) for pid, _born in l["nested"])) for l in left(st)]


def line(lease, cpu, ram, gpu):
    """What the user is told. cpu, ram: only what was asked for explicitly."""
    held = lease.get("cpu_cores") or 0, lease.get("ram_gb") or 0
    more = [w for w in (run_wait.size(cpu if (cpu or 0) > held[0] else 0, ram if (ram or 0) > held[1] else 0),
                        "the GPU" if gpu and not lease.get("gpu") else "") if w]
    return "loadcap run: already inside a loadcap job, running in its %s%s" % (
        run_wait.size(*held) or "lease", " (less than the %s asked for)" % " and ".join(more) if more else "")
