"""A coordinator in the test's own process, on a machine with made-up numbers, and what a `loadcap run` asks of it."""
from loadcap.core import Core
from loadcap.db import DB


def coordinator(path, cores=8, free=40.0, **mac):
    """On a machine of 64 GB, of which `free` GB are available."""
    c = Core(DB(str(path)))
    c.mac = dict(c.mac, cores=cores, ram_total_gb=64.0, ram_available_gb=free, **mac)
    return c


def ask(c, label="job", cpu=1, ram=1, job=(), **lease):
    """A session, its job (job: more of its fields) and the request for its lease. -> (job id, the answer to that request)"""
    sid = c.register_session({"name": label})["session_id"]
    jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": label}, **dict(job)))["job_id"]
    return jid, c.request_lease(dict({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": cpu, "ram_gb": ram}, **lease))


def lease(c, lid):
    return c.db.one("SELECT * FROM leases WHERE id=?", (lid,))
