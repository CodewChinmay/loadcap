"""What a job is doing, in the words that every command uses: running, waiting, paused or stopped.

A job that waits is never called running, and one whose command never started is never called exited."""
import http.client

from . import run_sizes, run_wait

TEST_LABELS = ("test job 1", "test job 2")      # of `loadcap doctor` (check.py)
KINDS = ("running", "waiting", "paused", "stopped")
# (a paused process keeps its memory, and its place next to the others)
KEPT = "A paused job that had started keeps the cores and memory it asked for."


def count(n, word):
    """`1 job`, `2 jobs`"""
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def kind(j, queued):
    """One of KINDS for a job that is not over. queued: its lease waits in the queue."""
    if j["state"] == "needs_relaunch" or (j["state"] == "paused" and (j.get("exited") or j.get("released"))):
        return "stopped"            # (only its entry is left, until somebody starts it again or cancels it)
    if j["state"] == "paused":
        return "paused"
    waits = queued and not j.get("pid") or j["state"] == "queued" or (j["state"] == "resuming" and j.get("relaunch_wait"))
    return "waiting" if waits else "running"


def counts(jobs, leases):
    """{kind: how many}, for every view that counts. A lease that somebody holds or waits for without a job is one too, and so is
    one whose job is over while a `loadcap run` that it left in the background works in it (run_nested.left)."""
    queued = {l.get("job_id") for l in leases if l.get("status") == "queued"}
    kinds = [kind(j, j["id"] in queued) for j in jobs if j["state"] != "finished"]
    kinds += [{"granted": "running", "queued": "waiting"}.get(l.get("status")) for l in leases if not l.get("job_id")]
    there = {j["id"] for j in jobs if j["state"] != "finished"}
    kinds += ["running" for l in leases if l.get("status") == "granted" and l.get("nested") and l.get("job_id") not in there]
    return {k: kinds.count(k) for k in KINDS}


def count_line(n):
    """`1 running, 2 waiting, 1 paused`"""
    return ", ".join("%d %s" % (n[k], k) for k in KINDS if n[k] or k in ("running", "waiting"))


def never_started(j):
    """Did the command of this `loadcap run` never start? (Not known for the jobs of other clients: False.)"""
    return j.get("waiter_pid") is not None and not j.get("pid") and j.get("run_s") is None and not j.get("runs_directly") and \
        not j.get("relaunches")


def shown(j, state):
    """The state for people. (`--json` keeps the coordinator's own.)"""
    if state == "paused" and kind(j, False) == "stopped":
        return "stopped"
    if state == "pausing" and j.get("exit_after_save"):         # (the coordinator has one state for both)
        return "stopping"
    return "starting" if state == "running" and never_started(j) else state


def after_stop(j):
    """What is left of a stopped job, and what to type; None for any other."""
    if kind(j, False) != "stopped" or j["state"] == "needs_relaunch":
        return None
    return "%s; `loadcap cancel %s` removes this entry" % (
        "never started: run the command again" if never_started(j) else "its process has ended", j["id"])


def slowed(j, st):
    """Why a job runs slower than it could: the stricter of the fan limit and the live CPU target (_effective_throttle in core/fans.py)."""
    if int((st.get("heat") or {}).get("level") or 0) >= j["throttle"]:
        return "slowed for the fan limit, level %d of 5" % j["throttle"]
    return "slowed for the live CPU target"


# ------------------------------------------------------------------------------------- pause, resume, stop, cancel
DONE = {"pause": "pause requested", "resume": "resume requested", "stop": "stop requested",
        "cancel": "cancelled", "stop-after-save": "will stop after its next save"}


def full_job_id(api, jid):
    """Expand a CLI prefix against unfinished jobs. Leave unknown ids to the coordinator."""
    if len(jid) >= 14:
        return jid
    matches = [j["id"] for j in api("GET", "/state")["jobs"]
               if j["state"] != "finished" and j["id"].startswith(jid)]
    if len(matches) > 1:
        raise ValueError("%s matches several jobs: %s" % (jid, ", ".join(matches)))
    return matches[0] if matches else jid


def look(api, jid):
    """-> (the job, its lease in the queue or None), or (None, None) when that can't be known now. It only words the answer."""
    try:
        job = api("GET", "/jobs/%s" % jid, timeout=5)
        lease = next((l for l in api("GET", "/leases", timeout=5) if l.get("job_id") == jid and l.get("status") == "queued"), None)
        return (job, lease) if isinstance(job, dict) and "state" in job else (None, None)
    except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError):
        return None, None


def _before_start(action, jid, job, lease):
    """The answer about a command that has not started, or None: it has, or that is not known."""
    if not job or not never_started(job):
        return None
    if action == "cancel" and job["state"] == "finished":
        return "cancelled before its command started"
    if action == "stop" and job["state"] == "finished":
        return "stopped before its command started"
    if action == "stop" and kind(job, False) == "stopped":
        return "stopped before its command started\n  to run it, start the command again; `loadcap cancel %s` removes this entry" % jid
    if not lease:
        return "resumed: it starts now" if action == "resume" and job["state"] == "running" else None
    place = "number %s in the queue" % lease["position"] if lease.get("position") else "in the queue"
    if action == "pause":
        return "paused while it waits, %s\n  `loadcap resume %s` lets it go on" % (place, jid)
    if action == "resume":
        return "resumed: %s (%s)" % (place, run_wait.why(lease))
    return None


def answer(action, jid, res, job=None, lease=None):
    """What `loadcap pause` and the others print: what was asked, and the state the job is in now. The first line says it all."""
    jid = res.get("job_id") or jid
    state, desired = res.get("state"), res.get("desired")
    if action == "cancel" and state == "finished" and job and (job.get("end_reason") == "stopped" or not job.get("cancel_requested")):
        return "%s: had ended already, so there was nothing to cancel" % jid
    early = _before_start(action, jid, job, lease)
    if early:
        return "%s: %s" % (jid, early)
    words = "cancel requested" if action == "cancel" and state != "finished" else \
        "stopped" if action == "stop" and state == "finished" else DONE.get(action, action)
    ends = action in ("stop", "cancel") and state == "pausing" and desired == "paused"
    now_ = "stopping" if ends else shown(job, state) if job and job["state"] == state else state or "?"
    line = "%s: %s (now %s%s)" % (jid, words, now_,
                                  ", " + run_wait.held_by(res["reason"]) if res.get("reason") and res["reason"] != "user" and state != "finished" else "")
    tips = []
    if action == "stop" and state != "finished" and not res.get("final"):       # (an older coordinator doesn't say, and keeps each)
        tips.append("it stays in the list: `loadcap cancel %s` removes it there" % jid)
    program = run_sizes.by_daemon((job or {}).get("label") or "", run_sizes.AWAY) if action == "pause" and state == "paused" else ""
    if program:
        tips.append("%s works in a daemon: one that ran before this job goes on. `loadcap cancel %s` ends the job instead" % (program, jid))
    if action == "resume" and desired == "paused" and res.get("exit_after_save"):
        tips.append("memory is short, and the memory guard has asked this job to stop: it goes on if memory is free soon. A plain "
                    "command that is ended before that is over, unless allow_relaunch is on: run it again")
    if state == "needs_relaunch":
        tips.append("nothing restarts it by itself: start the command again yourself, or let its agent do it")
    return line + "".join("\n  " + t for t in tips)


ORDER = {1: "1 (first)", 2: "2 (normal)", 3: "3 (background)"}


def set_priority(api, session, new, name, jobs=1):
    """It belongs to the session: name is that of the job, or of a session with more of them. -> what to print"""
    api("POST", "/sessions/%s/priority" % session, {"priority": new}, timeout=5)
    return "priority %s for %s'%s'" % (ORDER[new], "all %d jobs of session " % jobs if jobs > 1 else "", run_wait.plain(name, 60))


def priority(api, jid, new):
    """`loadcap priority <job_id> 1|2|3`. -> (what to print, exit code)"""
    job, st = api("GET", "/jobs/%s" % jid), api("GET", "/state")
    if job["state"] == "finished":
        return "%s is over: its priority changes nothing" % jid, 1
    session = next((s for s in st["sessions"] if s["id"] == job.get("session_id")), None)
    if session is None:
        return "%s has no session, so it has no priority" % jid, 1
    jobs = sum(1 for j in st["jobs"] if j.get("session_id") == session["id"] and j["state"] != "finished")
    return set_priority(api, session["id"], new, job["label"] if jobs == 1 else session.get("name") or "?", jobs), 0


def act(api, action, jid):
    """Asks for it. -> what to print"""
    res = api("POST", "/jobs/%s/%s" % (jid, action), {}, timeout=10)
    return answer(action, jid, res, *look(api, res.get("job_id") or jid))
