"""A `loadcap run` inside a job works in that job's lease (run_nested.py). One that was left in the background
(`nohup loadcap run ... &`) can outlive the job: the lease then stays until it has ended too."""
from .. import process_id, run_nested
from ..system import os
from .validate import ApiError


def alive(lease):
    """Those of the lease's nested runs, as [pid, birth], that have not verifiably ended."""
    return [n for n in lease.get("nested") or [] if not process_id.is_gone(*n)]


def join(core, lid, b):
    """POST /leases/{id}/nested. Only for a process that really runs inside: the kernel says what it descends from."""
    lease = core.db.one("SELECT * FROM leases WHERE id=? AND status='granted' AND backend='mac'", (lid,))
    job = lease and core.job(lease["job_id"], must=False)
    pid, born = process_id.known(b.get("waiter"))
    if pid is None:
        raise ApiError(400, "waiter must be a process here that runs: {pid, birth}")
    chain = process_id.ancestors(pid)
    deeper = job and run_nested.among(lease, [pid] + chain)       # (itself: it asks again, as the first answer got lost)
    if not job or not (deeper or run_nested.runs(job)):
        raise ApiError(409, "that lease has been given back")
    try:
        group = os.getpgid(pid)
    except OSError:
        group = None
    if not deeper and not run_nested.inside(job, chain, group):
        raise ApiError(400, "that process does not run inside the job of this lease")
    core.db.update("leases", "id", lid, {"nested": [n for n in alive(lease) if n[0] != pid] + [[pid, born]]})
    core.changed()
    return {"ok": True}


def tick(core):
    """The lease of a job that is over goes when the last run inside it has ended."""
    for l in core.db.q("SELECT * FROM leases WHERE status='granted' AND nested IS NOT NULL"):
        j = core.job(l["job_id"], must=False)
        if (j is None or not run_nested.runs(j)) and not core._lease_job_alive(l):
            core.release_lease(l["id"], why="its job and the runs inside it have ended")
