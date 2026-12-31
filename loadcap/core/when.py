"""Rules by situation: other caps while somebody is at the computer, on battery, or at certain hours.

The setting limit_rules is {situation: {cap: value}}, with the caps of CAPS. Of all rules in force and the permanent caps
the strictest counts, so a rule can only lower a limit. The caps on cores, memory and jobs decide about new jobs alone: a
running one is never stopped for them. The live CPU target (LIVE) slows the running ones too, see fans.py. A job that is too
big for a rule waits until the rule is out of force (the permanent caps refuse such a job). It holds up nobody behind it. Any
other job that would start now if there were no rule (only_a_rule) may be passed for RULE_PATIENCE_S. After that it holds up
those behind it, as a job does that waits for room: small ones that keep coming would otherwise fill what the rule allows for
as long as it is in force.

A situation that cannot be known here is never in force, and `loadcap limits` says so.
"""
import os
import platform
import re
import subprocess
import time

import psutil

from .. import system
from ..job_words import count
from .config import LIMITS_LOCK_PROBLEM, LIMITS_LOCKED, LOG, default_ram_headroom_gb
from .procs import now
from .validate import ApiError, _Local

LIVE = ("cpu_cap_pct", "jobs_cap_pct")          # live CPU targets: of the whole machine, or of loadcap's jobs alone
CAPS = ("max_cpu_cores", "max_ram_gb", "max_mac_jobs") + LIVE
MOST = {"max_cpu_cores": 10000, "max_ram_gb": 100000, "max_mac_jobs": 10000, "cpu_cap_pct": 95, "jobs_cap_pct": 95}         # (as in settings_table.py)
IDLE_S = 300            # no key and no mouse for this long: nobody is there (logind uses 5 minutes for terminals too)
LOOK_EVERY_S = 10
HOLD_S = 20             # a change counts once it has lasted this long: a loose plug doesn't move the caps
MOST_RULES = 12
RULE_PATIENCE_S = 600   # since the first one went ahead of a job that only a rule keeps waiting: then its room is kept
HOURS = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)-([01]?\d|2[0-3]):([0-5]\d)$")
WORDS = {"active": "while you are at the computer", "battery": "on battery"}
NOT_TOLD = {"active": "whether somebody uses the keyboard or mouse", "battery": "whether it runs on battery"}


# ------------------------------------------------------------------------------------------------- the setting
def situation(name):
    """active, battery or HH:MM-HH:MM in its one spelling; None for anything else."""
    if name in WORDS:
        return name
    if isinstance(name, str) and name.endswith("-24:00"):
        name = name[:-5] + "00:00"
    m = HOURS.match(name) if isinstance(name, str) else None
    if not m or (int(m.group(1)), m.group(2)) == (int(m.group(3)), m.group(4)):
        return None
    return "%02d:%s-%02d:%s" % (int(m.group(1)), m.group(2), int(m.group(3)), m.group(4))


def one_target(patch, old):
    """There is one live CPU target at a time (in a rule too): whoever sets one, or switches it off, takes the other away."""
    given = [k for k in LIVE if k in patch]
    if len(given) == 2 and all(patch[k] for k in given):
        raise ApiError(400, "%s: one of the two, not both" % " and ".join(LIVE))
    other = [k for k in LIVE if k not in patch and old.get(k)]
    return dict(patch, **{other[0]: 0}) if given and other else patch


def clean(patch, old):
    """limit_rules after a PUT. Merged with what is there; null or 0 takes a cap away, null a whole rule or all of them."""
    if patch is None:
        return {}
    if not isinstance(patch, dict):
        raise ApiError(400, "limit_rules must be an object, for example {\"active\": {\"max_cpu_cores\": 6}}")
    out = {k: dict(v) for k, v in old.items()}
    for given, caps in patch.items():
        name = situation(given)
        if name is None:
            raise ApiError(400, "limit_rules: %.40r is not a situation: use active, battery or hours such as 22:00-07:00" % given)
        if caps is not None and not isinstance(caps, dict):
            raise ApiError(400, "limit_rules: %s must be an object of caps, or null" % name)
        rule = {} if caps is None else dict(out.get(name) or {})
        for k, v in one_target(caps or {}, rule).items():
            if k not in CAPS:
                raise ApiError(400, "limit_rules: %.40r is not a cap for a rule (they are %s)" % (k, ", ".join(CAPS)))
            whole = k != "max_ram_gb"
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= MOST[k] or (whole and v != int(v))):
                raise ApiError(400, "limit_rules: %s must be a %snumber from 0 to %d" % (k, "whole " if whole else "", MOST[k]))
            if k in LIVE and v and v < 10:
                raise ApiError(400, "limit_rules: %s must be 0 (off) or a whole number from 10 to 95" % k)
            rule[k] = int(v) if v and whole else v
        out[name] = {k: v for k, v in rule.items() if v}
    out = {k: v for k, v in out.items() if v}
    if len(out) > MOST_RULES:
        raise ApiError(400, "limit_rules: at most %d rules" % MOST_RULES)
    return out


# ------------------------------------------------------------------------------------------------- what can be known
def _output(*argv):
    r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3)
    if r.returncode:
        raise OSError("%s: exit code %d" % (argv[0], r.returncode))
    return r.stdout.decode("utf-8", "replace")


def _somebody_logind():
    """By logind's IdleHint. A terminal (SSH too) has it from its last key press. A desktop has to report it, and not
    all do: "not idle" without ever having said when is no answer."""
    ids = [line.split()[0] for line in _output("loginctl", "list-sessions", "--no-legend").splitlines() if line.split()]
    answers = []
    for i in ids:
        try:
            s = dict(line.split("=", 1) for line in _output("loginctl", "show-session", i, "-p", "Class", "-p", "State", "-p",
                                                             "IdleHint", "-p", "IdleSinceHint").splitlines() if "=" in line)
        except OSError:         # it has ended meanwhile
            continue
        if s.get("Class") == "user" and s.get("State") != "closing":
            answers.append(False if s.get("IdleHint") == "yes" else
                           True if s.get("IdleSinceHint", "0") not in ("", "0", "n/a") else None)
    return True if True in answers else None if None in answers else False


def somebody():
    """Has somebody used the keyboard or mouse in the last IDLE_S seconds? None: that cannot be known."""
    if platform.system() == "Darwin":
        m = re.search(r'"HIDIdleTime" = (\d+)', _output("/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOHIDSystem"))
        return int(m.group(1)) / 1e9 < IDLE_S if m else None
    if system.idle_seconds:             # (Windows)
        s = system.idle_seconds()
        return None if s is None else s < IDLE_S
    return _somebody_logind() if platform.system() == "Linux" else None


def _battery_sysfs(root="/sys/class/power_supply"):
    """(Not psutil: it takes the battery of a wireless mouse for the computer's.)"""
    def read(name, what):
        try:
            with open(os.path.join(root, name, what)) as f:
                return f.read().strip()
        except OSError:
            return ""
    names = os.listdir(root)
    if any(read(n, "type") not in ("Battery", "") and read(n, "online") == "1" for n in names):
        return False
    states = [read(n, "status") for n in names if read(n, "type") == "Battery" and read(n, "scope") != "Device"]
    return "Discharging" in states if any(s not in ("", "Unknown") for s in states) or not states else None


def battery():
    """Does the computer run on its battery? None: that cannot be known. (No battery at all: no.)"""
    if platform.system() == "Linux":
        return _battery_sysfs()
    b = psutil.sensors_battery()
    return False if b is None else None if b.power_plugged is None else not b.power_plugged


READ = {"active": lambda: somebody(), "battery": lambda: battery()}


class Situation(object):
    """What was last seen. Nothing is looked at that no rule asks about."""

    def __init__(self, clock=time.monotonic):
        self.clock, self.seen, self.new, self.looked = clock, {}, {}, -1e9

    @staticmethod
    def read(sensor):
        try:
            return READ[sensor]()
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            return None

    def look(self, rules):
        """Called by the fast loop, in a thread: it may start a program."""
        needed = {r for r in rules if r in READ}
        seen, new = self.seen, self.new         # (those of this look: see forget)
        for gone in set(seen) - needed:
            seen.pop(gone, None)
            new.pop(gone, None)
        t = self.clock()
        if not needed or t - self.looked < LOOK_EVERY_S:
            return
        self.looked = t
        for sensor in needed:
            v = self.read(sensor)
            if sensor not in seen:
                self._first(sensor, v, seen)
            elif v == seen[sensor]:
                new.pop(sensor, None)
            else:
                value, since = new.get(sensor, (None, None))
                if since is None or value != v:
                    new[sensor] = (v, t)
                elif t - since >= HOLD_S:
                    seen[sensor] = v
                    new.pop(sensor, None)

    def forget(self):
        """After a sleep: what was seen before says nothing now, so the next get() reads again. New dictionaries, so that a look
        that is still under way in its thread writes its answer into the old ones."""
        self.seen, self.new, self.looked = {}, {}, -1e9

    def get(self, sensor):
        """Read now if it never was (a new rule, or a coordinator that has just started)."""
        seen = self.seen
        if sensor not in seen:
            self._first(sensor, self.read(sensor), seen)
        return seen.get(sensor)

    def _first(self, sensor, v, seen):
        seen[sensor] = v
        if v is None:
            LOG.warning("limits by situation: this system doesn't tell %s; those rules are skipped", NOT_TOLD[sensor])

    def state(self, name, clock=None):
        """-> (in force: True, False or None for "cannot be known", why)."""
        if name in READ:
            v = self.get(name)
            if v is None:
                return None, "skipped: this system doesn't tell loadcap %s" % NOT_TOLD[name]
            if name == "battery":
                return v, "the computer runs on battery" if v else "the computer doesn't run on battery"
            return v, "keyboard or mouse used in the last %d minutes" % (IDLE_S / 60) if v else \
                "keyboard and mouse not used for %d minutes" % (IDLE_S / 60)
        clock = clock or time.strftime("%H:%M")
        start, end = name.split("-")
        return (start <= clock < end if start < end else clock >= start or clock < end), "it is %s" % clock


def words(name):
    return WORDS.get(name) or "from %s to %s" % tuple(name.split("-"))


def unsaid(core, reason):
    """A reason to wait for the files that every sandboxed command can read: that a limit counts now, not why. Whether
    somebody is at the computer is nobody's business there."""
    for name in list(WORDS) + list(core.settings()["limit_rules"]):
        reason = reason.replace(words(name), "now") if isinstance(reason, str) else reason
    return reason


# ------------------------------------------------------------------------------------------------- admission
def why_not(core, l, mine):
    """Why a rule in force keeps this Mac lease waiting next to the granted ones `mine`, or None."""
    caps = core.rule_caps()
    if "max_mac_jobs" in caps:
        most, name = caps["max_mac_jobs"]
        if len(mine) >= most:
            return _Local("at most %s at a time %s (your rule)" % (count(most, "job"), words(name)))
    for key, field, what in (("max_cpu_cores", "cpu_cores", "CPU cores (%g of %g asked for, your limit %s)"),
                             ("max_ram_gb", "ram_gb", "RAM (%.1f of %g GB asked for, your limit %s)")):
        held = sum(g[field] or 0 for g in mine)
        if key in caps and core._over_limit(l, mine, field, held, caps[key][0]):
            return _Local("waiting for " + what % (held, caps[key][0], words(caps[key][1])))
    return None


def too_big(core, l, _granted=None):
    """The words for a Mac lease that alone is more than a rule in force allows, or None. (One of order.HOLDS. A size that
    loadcap guessed is cut to the rule instead: fit_guess.)"""
    caps, guessed = core.rule_caps(), (l.get("guessed") or "").split(",")
    for key, field, what in (("max_cpu_cores", "cpu_cores", "%g CPU cores"), ("max_ram_gb", "ram_gb", "%g GB RAM")):
        if key in caps and field not in guessed and (l[field] or 0) > caps[key][0]:
            return _Local("asks for %s, and your limit is %g %s: it waits until that is over" % (
                what % round(l[field], 1), caps[key][0], words(caps[key][1])))
    return None


class WhenMixin(object):
    """The rules by situation, as the rest of Core sees them."""

    def rule_caps(self):
        """{cap: (value, situation)}: the strictest of the rules in force, where it is stricter than the permanent cap."""
        return self._rule_caps(self.settings())

    def _rule_caps(self, st, rules=None):
        """Read the clock once so adjacent rules cannot both be missed. For the display keep the same readings."""
        out, clock = {}, None
        for name, caps in st["limit_rules"].items():
            if name in READ:
                on, why = self.situation.state(name)
            else:
                clock = clock or time.strftime("%H:%M")
                on, why = self.situation.state(name, clock)
            if on:
                for k, v in caps.items():
                    if v < (out[k][0] if k in out else st[k] or float("inf")):
                        out[k] = (v, name)
            if rules is not None:
                rules.append({"when": name, "caps": caps, "in_force": on, "why": why})
        return out

    def only_a_rule(self, l, granted):
        """The words for a waiting lease (its row, as asked for) that nothing but a rule in force keeps from starting now, next
        to the granted ones; else None, also when others have gone ahead of it for long enough. Nobody is in front of it. A
        guess is judged by what it would ask for in each case."""
        if l["backend"] != "mac" or not self.rule_caps() or (
                l.get("passed") and now() - l["passed"] >= RULE_PATIENCE_S):
            return None
        ruled, free = dict(l), dict(l)
        self.fit_guess(ruled, granted)
        why = why_not(self, ruled, [g for g in granted if g["backend"] == "mac"])
        if not why:
            return None
        self.fit_guess(free, granted, rules=False)
        return why if self._admit(free, granted, rules=False)[0] else None

    def limits_now(self):
        """The settings with the caps as they are at this moment: the permanent ones or a rule's, whichever is lower."""
        st = self.settings()
        return dict(st, **{k: v for k, (v, _) in self._rule_caps(st).items()})

    def limits_view(self):
        """For GET /state: the caps now, the situation each one comes from (null: the permanent one), and every rule."""
        st, rules = self.settings(), []
        caps = self._rule_caps(st, rules)
        return {"now": {k: caps[k][0] if k in caps else st[k] for k in CAPS},
                "by": {k: caps[k][1] if k in caps else None for k in CAPS},
                "rules": rules, "locked": LIMITS_LOCKED, "lock_problem": LIMITS_LOCK_PROBLEM or None,
                "default_headroom_gb": default_ram_headroom_gb(self.mac.get("ram_total_gb")),
                "job_ram": not system.WINDOWS}         # (_ram_check in job_limits.py)
