"""Named slots (`loadcap run --slot simulator`): at most so many leases hold a name at once.

A slot is part of a lease (leases.slots: {name: the value it got, or None}): granted with its cores and memory, all or nothing, and
gone with it. So nobody holds one slot while waiting for another.

A lease that lacks a slot does not hold up the queue (order.HOLDS). Those behind it can take everything but its slots: a place it waits
for counts as taken for them, or two busy slots would never be free for it at the same moment. The same is true of one that waits for
cores or memory. One that is held back for another reason, such as a rule by situation, keeps nothing from anybody (core._aside).

The local GPU goes the same way (GPU, with the setting mac_gpu_slots): while a training has it, the next one holds up no build."""
from ..run_wait import plain
from ..slots_cmd import MOST, WAITS, is_name, places
from .config import LOCAL
from .validate import ApiError, _Local

GPU = "GPU"             # (no name of a slot: those have small letters)
MOST_NAMES, MOST_PLACES, MOST_VALUES, MAX_VALUE = 50, 1000, 100, 200


class Lacks(_Local):
    """An admission reason: a slot or the GPU is missing. (Its name and the holder's label stay on this machine.)"""


def asked(v, backend="mac"):
    """leases.slots from the list in a lease request: {name: None}, or None."""
    if v is None or v == []:
        return None
    if not isinstance(v, list) or not all(is_name(n) for n in v) or len(set(v)) > MOST:
        raise ApiError(400, "slots must be a list of at most %d names of up to 32 small letters, digits and -" % MOST)
    if backend != "mac":
        raise ApiError(400, "slots are for local jobs only")
    return {n: None for n in v}


def merged(cur, patch):
    """The setting `slots` after PUT /settings {"slots": {name: {"places": 2} or {"values": [...]} or null (remove)}}. The other
    names stay as they are."""
    if not isinstance(patch, dict) or not all(is_name(n) for n in patch):
        raise ApiError(400, "slots must be an object; a name has up to 32 small letters, digits and -")
    out = dict(cur)
    for n, c in patch.items():
        if c is None:
            out.pop(n, None)
            continue
        if not isinstance(c, dict) or len(c) != 1 or not set(c) <= {"places", "values"}:
            raise ApiError(400, "slots: %s must have either places or values" % n)
        if "places" in c:
            p = c["places"]
            if not isinstance(p, int) or isinstance(p, bool) or not 1 <= p <= MOST_PLACES:
                raise ApiError(400, "slots: %s: places must be a whole number from 1 to %d" % (n, MOST_PLACES))
        else:
            v = c["values"]
            if not isinstance(v, list) or not 1 <= len(v) <= MOST_VALUES or not all(
                    isinstance(x, str) and 0 < len(x) <= MAX_VALUE and x.isprintable() and "," not in x and x == x.strip() for x in v) \
                    or len(set(v)) != len(v):
                raise ApiError(400, "slots: %s: values must be 1 to %d different texts of up to %d characters, without commas"
                               % (n, MOST_VALUES, MAX_VALUE))
        out[n] = c
    if len(out) > MOST_NAMES:
        raise ApiError(400, "slots: at most %d can be set up" % MOST_NAMES)
    return out


def needs(l):
    """The names of the slots that lease l asks for, with GPU for the local one."""
    return list(l.get("slots") or {}) + ([GPU] if l["gpu"] and l["backend"] == "mac" else [])


def _places(core, n):
    st = core.settings()
    return int(st["mac_gpu_slots"]) if n == GPU else places(st["slots"].get(n) or {})


def wait_in(line, l):
    """Lease l waits: it counts in each of its slots for those behind it. line: {name: (how many wait for it, the first of them)}."""
    for n in needs(l):
        line[n] = (line[n][0] + 1, line[n][1]) if n in line else (1, l)


def line_before(core, l):
    """Who stands before lease l in its slots, as in wait_in. The scheduler notes it for each lease on its way through the queue."""
    if l.get("id"):
        return core._before.get(l["id"]) or {}
    line = {}                           # (check_lease asks for one that would come now)
    for q in core.queue():
        if q["priority"] <= 2 and q["id"] not in core._aside:
            wait_in(line, q)
    return line


def lacking(core, l, granted):
    """The first slot that lease l cannot have now: (name, the leases that hold it, the first of those ahead of l that wait for it or
    None), or None."""
    names = needs(l)
    if not names:
        return None
    line = line_before(core, l)
    for n in names:
        held, (waiting, first) = [x for x in granted if n in needs(x)], line.get(n, (0, None))
        if len(held) + waiting >= _places(core, n):
            return n, held, first
    return None


def _job(core, l):
    """The job of lease l and what to call it."""
    j = (core.db.one("SELECT label, state FROM jobs WHERE id=?", (l["job_id"],)) if l["job_id"] else None) or {}
    return j, plain(j.get("label")) or "a job"


def why_not(core, l, granted):
    """What lease l waits for if a slot is missing, or None."""
    miss = lacking(core, l, granted)
    if miss is None:
        return None
    n, held, ahead = miss
    if n == GPU:
        return Lacks("%sGPU is %s" % (LOCAL or "the ", "in use by another session" if len(held) >= _places(core, n) else
                                      "kept for a job ahead of it in the queue"))
    if held:
        j, label = _job(core, held[0])
        paused = " (paused)" if j.get("state") == "paused" else ""      # (it keeps the slot: Resume or Stop moves things on)
        more = " and %d more" % (len(held) - 1) if len(held) > 1 else ""
        free = _places(core, n) - len(held)
        if free > 0:                    # (those ahead of it also wait for something else)
            a = _job(core, ahead)[1]
            more += ", with '%s' ahead of it for the free place" % a if free == 1 else \
                ", with '%s' and others ahead of it for the %d free places" % (a, free)
        return Lacks("%s%s, held by '%s'%s%s" % (WAITS, n, label, paused, more))
    return Lacks("%s%s, with '%s' ahead of it in the queue" % (WAITS, n, _job(core, ahead)[1]))


def given(core, l, granted):
    """leases.slots for a lease that is being granted: each name with the first value nobody holds."""
    out = {}
    for n in l.get("slots") or {}:
        used = {(g["slots"] or {}).get(n) for g in granted}
        out[n] = next((v for v in (core.settings()["slots"].get(n) or {}).get("values") or () if v not in used), None)
    return out or None


class SlotsMixin(object):
    """GET /slots, for `loadcap slots`."""

    def slots_view(self):
        conf, rows = self.settings()["slots"], {}

        def row(n):
            c = conf.get(n) or {}
            return rows.setdefault(n, {"name": n, "places": places(c), "values": c.get("values") or [], "set_up": n in conf,
                                       "held_by": [], "waiting": []})
        for n in conf:
            row(n)
        for key, leases in (("held_by", self.db.q("SELECT * FROM leases WHERE status='granted' ORDER BY granted_at")),
                            ("waiting", self.queue())):
            for l in leases:
                for n, v in (l["slots"] or {}).items():
                    j = self.job(l["job_id"], must=False) if l["job_id"] else None
                    more = {"value": v, "since": l["granted_at"]} if key == "held_by" else {"position": l["position"]}
                    row(n)[key].append(dict(more, job_id=l["job_id"], label=j["label"] if j else None,
                                            state=j["state"] if j else None))
        return {"slots": [rows[n] for n in sorted(rows)]}
