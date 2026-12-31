"""A job that is paused while it waits in the queue: it is not started before Resume, and holds nobody up.

Its lease is held back (order.py) and stays queued with its old age, so it holds no cores, memory or slot, and Resume finds it at its old place."""
from .. import run_endings
from .config import ENDINGS_DIR
from .procs import now

HELD = "paused; "


def words(jid=None, reason="user"):
    """Why it waits, and how it goes on. jid None: for a reader who may not know the id."""
    if reason == "sleep":
        return HELD + "it goes on when the machine is awake"
    return HELD + "`loadcap resume%s` lets it go on" % (" " + jid if jid else "")


def is_held(j):
    return j is not None and j["desired"] == "paused" and j["state"] in ("paused", "pausing")


def _held_job(core, l):
    """Read just the pause fields: the queue can check every waiting job more than once in a round."""
    if l.get("job_id"):
        j = core.db.one("SELECT desired, state, reason FROM jobs WHERE id=?", (l["job_id"],))
        if is_held(j):
            return j
    return None


def why_not(core, l, _granted):
    """Why the queued lease l is held back (order.py), or None."""
    j = _held_job(core, l)
    return words(l["job_id"], j["reason"]) if j else None


class HeldMixin(object):
    def lease_held(self, l):
        return _held_job(self, l) is not None

    # Between the grant and the start of the command. Its `loadcap run` hears of the grant up to 2 s later, starts the command
    # in a process of its own and then says which one it is. Nobody can see from here how far it is, so it asks right before the
    # start (claim). Until then a grant can be taken back. From then on it stays (may_start) until the command is known, or
    # its `loadcap run` says that nothing was started, or is gone: only so nobody else gets a slot that is in use.
    def claim(self, jid):
        """POST /jobs/{id}/claim: `loadcap run` is about to start the command. -> the job, with claimed: it may (then with what
        its lease holds now, and cut: learned.cut_words); over: it never may any more. Neither: it waits (paused, or its lease is
        queued again)."""
        j = self.job(jid)
        l = self.db.one("SELECT id, slots, alone, ram_gb, guessed FROM leases WHERE job_id=? AND status='granted'", (jid,))
        over = j["state"] == "finished" or bool(j["pid"] or j["relaunch_wait"] or (j["exited"] and not j["presumed_gone"]))
        ok = l is not None and not over and j["desired"] == "running"
        if ok:
            self.db.update("jobs", "id", jid, {"claimed": 1})
            self._waits.pop(l["id"], None)      # this grant can no longer be put back
        return dict({k: j[k] for k in ("state", "desired", "reason", "exited")}, claimed=ok, over=over,
                    **({"slots": l["slots"], "alone": l["alone"], "cut": self.cut_words(j, l)} if ok else {}))

    def may_start(self, j):
        """Has the `loadcap run` of this job a lease, and may it be starting the command at this moment?"""
        return j["waiter_pid"] is not None and not j["pid"] and j["claimed"] is not False and not self.runs_directly(j) and \
            self.db.one("SELECT 1 AS x FROM leases WHERE job_id=? AND status='granted'", (j["id"],)) is not None

    def wont_start(self, j):
        """Its `loadcap run` says that it starts nothing (any more), or is gone. What a job that was cancelled or stopped had
        kept until now is free."""
        if j["waiter_pid"] is not None and not j["pid"] and j["claimed"] is not False:
            self.db.update("jobs", "id", j["id"], {"claimed": 0})
            if (j["state"] == "finished" or j["exited"]) and not j["relaunch_wait"]:
                self.release_job_leases(j["id"], "its command was not started")

    def put_back(self, j):
        """A `loadcap run` job was paused after its lease was granted: if its command can't have been started, the lease goes
        back into the queue, with the size that was asked for: one that loadcap chose was cut to what was free then."""
        if j["waiter_pid"] is not None and not j["pid"] and not self.may_start(j):
            asked = {k: v for k, v in (j["resources"] or {}).items() if k in ("cpu_cores", "ram_gb") and v is not None}
            for l in self.db.q("SELECT id FROM leases WHERE job_id=? AND status='granted'", (j["id"],)):
                self.db.update("leases", "id", l["id"], dict(asked, status="queued", granted_at=None, grant_priority=None, alone=None))

    def started_after_all(self, j):
        """The command of a job that was cancelled or stopped had been started. -> (the job, open again; what was asked for)"""
        if j["state"] != "finished" and (not j["exited"] or j["presumed_gone"]):      # (_heard sees to the second kind)
            return j, None
        how, f = "stop", {"exited": 0}
        if j["state"] == "finished":
            how = "stop" if j["end_reason"] == "stopped" else "cancel"
            f.update(state="running", desired="running", end_reason=None, cancel_requested=int(how == "cancel"))
        return self._job_update(j, f, "'%s' had been started when it was %s: it is ended now" % (
            j["label"], "cancelled" if how == "cancel" else "stopped")), how

    def command_started(self, jid, asked=None):
        """The command runs, and its process is known. What was asked for in the meantime is done now: the job is frozen if it is
        paused, or ended (asked: started_after_all)."""
        j = self.job(jid)
        if j["waiter_pid"] is not None:
            run_endings.remove(ENDINGS_DIR, jid, run_endings.BEGUN)
        if j["waiter_pid"] is None or j["exited"]:
            return
        # (by a client that waited for neither its lease nor an answer: what runs counts)
        queued = self.db.q("SELECT l.*, COALESCE(s.priority, 2) AS priority FROM leases l LEFT JOIN sessions s ON s.id = l.session_id "
                           "WHERE l.job_id=? AND l.status='queued'", (jid,))
        for l in map(self._cut, queued):
            self.db.update("leases", "id", l["id"], {"status": "granted", "granted_at": now(), "grant_priority": l["priority"],
                                                     "reason": "its command had been started", "cpu_cores": l["cpu_cores"], "ram_gb": l["ram_gb"]})
        {"cancel": self.cancel, "stop": self.request_stop}.get(asked, lambda _: self._refreeze(j))(jid)
