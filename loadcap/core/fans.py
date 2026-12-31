"""The fan limit and the live CPU cap: readings, levels, and pausing / resuming jobs for heat."""
import json
import os

import psutil

from .. import system
from .config import (CPU_DUTY_FLOOR, CPU_RECOVER_STEP, FAN_PRESETS, HEAT_ATLIMIT_S, HEAT_COOL_STEP_S,
    HEAT_DUTY, HEAT_LIMIT_OVER_MIN_RPM, HEAT_MARGIN_RPM, HEAT_MIN_MARGIN_RPM, HEAT_NODATA_S, HEAT_OVER_S, HEAT_PAUSE_S, HEAT_RESUME_S,
    HEAT_STALE_S, HEAT_STEP_S, LOCAL, LOG, LOW_HOLD_S, NO_JOBS_CAP, RATE_HOLD_S, THE_MACHINE)
from .procs import group_members, now, one_look
from .real_use import cpu_times, spent
from .validate import (ApiError, fnum)

OTHER_LIMIT = ", so this target doesn't slow %s (another limit does)"
NOT_SLOWED = {"active": False, "duty": 1.0, "controlled_pct": 0.0, "uncontrolled_pct": 0.0, "unreachable": False, "action": ""}


class FansMixin(object):
    # The fan limit ("heat"). While any fan is over it for HEAT_OVER_S, the jobs that may be signalled (_authority) are slowed:
    # straight to level 3 (background priority, taskpolicy -b, and 50 % duty), then one level per HEAT_STEP_S up to 5. Level 1 is
    # background priority alone; levels 2-5 also stop and continue them in slices of HEAT_SLICE_S (HEAT_DUTY). Still over after
    # HEAT_PAUSE_S at level 5: the least important, newest Mac job is paused with reason "heat" (also one that can only be
    # asked). It unwinds slowly: one level down per HEAT_COOL_STEP_S below the release threshold, or per HEAT_ATLIMIT_S at or
    # under the limit. None of this is published.
    def fan_limit_rpm(self):
        """The limit in RPM, or None when there is none ("full"). A preset is never closer to the fans' own minimum speed
        than a custom limit may be: "quiet" could not be met where they idle at 2000 RPM or more, and every job would stay paused."""
        st = self.settings()
        if st["fan_limit"] == "custom":
            return int(st["fan_max_rpm"])
        rpm = FAN_PRESETS.get(st["fan_limit"])
        return max(rpm, self.fan_min + HEAT_LIMIT_OVER_MIN_RPM) if rpm and self.fan_min else rpm

    def fan_sample(self, s, t=None):
        """One reading from the fan monitor (fanwatch prints a JSON line every 5 s: {"ts", "fans": [{"rpm", "min", "max"}],
        "thermal", "ok", "fans_known"}). A line that is not that is ignored. It is only stored: heat_tick acts on it.
        "ok": false, or no fans at all from a Mac that has some ("fans_known" above 0, or fans seen before), is not a reading
        of 0 RPM: the sensor is unavailable. A Mac without fans ("fans_known": 0) reads 0."""
        if isinstance(s, (bytes, str)):
            try:
                s = json.loads(s)
            except ValueError:
                return False
        if not isinstance(s, dict) or not isinstance(s.get("fans"), list):
            return False
        fans, mins = [], []
        for f in s["fans"][:16]:
            rpm = fnum(f.get("rpm")) if isinstance(f, dict) else None
            if rpm is None or rpm < 0:
                continue
            mx, mn = fnum(f.get("max")), fnum(f.get("min"))
            fans.append({"rpm": int(round(rpm)), "max": int(round(mx)) if mx is not None and mx > 0 else None})
            if mn is not None and mn > 0:
                mins.append(mn)
        if s["fans"] and not fans:
            return False
        if mins and int(round(max(mins))) != self.fan_min:
            # the slowest the fans ever spin: the highest of their minimums (the limit looks at the fastest fan)
            self.fan_min = int(round(max(mins)))
            self.db.kv_set("fan_min_rpm", self.fan_min)
        known = fnum(s.get("fans_known"))
        has_fans = known > 0 if known is not None else self.fan_min is not None
        ok = s.get("ok") is not False and (bool(fans) or not has_fans)
        thermal = s.get("thermal") if s.get("thermal") in ("nominal", "fair", "serious", "critical") else None
        self.fans = {"at": now() if t is None else t, "fans": fans, "thermal": thermal, "ok": ok}
        return True

    def mac_view(self, t=None):
        """The Mac's numbers as the local state shows them: the last sample plus the fans and the thermal state (None while there
        is no current reading), and the free disk space while a dashboard shows it."""
        f = self.fans
        fresh = f is not None and (now() if t is None else t) - f["at"] <= HEAT_STALE_S
        return dict(self.mac, fans=f["fans"] if fresh and f.get("ok", True) else None, thermal=f["thermal"] if fresh else None,
                    disk_free_gb=self.home_free)

    def fan_release_rpm(self, limit):
        """Below this the fans count as quiet again: HEAT_MARGIN_RPM under the limit, but never less than HEAT_MIN_MARGIN_RPM
        above the speed they idle at (or nothing would ever be let go), and never above the limit itself."""
        return min(limit, max(limit - HEAT_MARGIN_RPM, self.fan_min + HEAT_MIN_MARGIN_RPM if self.fan_min else 0))

    def throttle_active(self):
        """True while the CPU cap or fan limit is armed/active (app.py runs loop_fast at 1 s cadence)."""
        return bool(self.cap_on() or self.heat["level"] or self._throttled or self._tier3 or self._limited)

    def cap_on(self):
        """Is there a live CPU target now, or does one still slow anything?"""
        return any(c["limit_pct"] > 0 or c["active"] for c in (self.cpu_cap, self.cpu_cap["jobs"]))

    def _effective_throttle(self):
        """Combine fan limit and CPU-% caps into (bg_on, effective_duty, equiv_level). Background priority is for the fans: on the
        efficiency cores a job makes much less heat, but it also gets far less than a CPU target leaves it."""
        if system.limit_cpu is not None:
            return False, 1.0, 0                # (_cap_by_rate does it, and there is no fan limit)
        bg_on = self.heat["level"] >= 1
        eff_duty = min(self._machine_throttle()[1], float(self.cpu_cap["jobs"]["duty"]))
        if not bg_on and eff_duty >= 0.99:
            return False, 1.0, 0
        el = 5 if eff_duty <= 0.25 else 4 if eff_duty <= 0.40 else 3 if eff_duty <= 0.60 else 2 if eff_duty < 0.99 else 1
        return bg_on, eff_duty, max(int(self.heat["level"] or 0), el)

    def _machine_throttle(self):
        """What the limits for the whole machine ask for (the fans, the CPU cap): (low, duty). low: what may not be
        stopped gets background priority, also for the CPU cap: agents' children (_tier3_sync), a job in a terminal."""
        level, c = self.heat["level"], self.cpu_cap
        for_fans = HEAT_DUTY[level] if level >= 2 else 1.0
        for_cpu = float(c["duty"]) if c["active"] else 1.0
        return level >= 1 or self._cpu_cap["slowed"] is not None, min(for_fans, for_cpu)

    @one_look()
    def _controlled_times(self):
        """{who: (since when it is there, {pid: its CPU times})} of what can be slowed: the jobs, and agents' children that are
        sliced (opt-in). No times: none of its processes can be read."""
        out = {}
        for j in self.active_jobs(cloud=False):
            kind, pid, started = self._authority(j) if self._throttle_ok(j) else (None, 0, None)
            if kind is None or started is None or self._guarded(kind, pid):
                continue
            kids = self._throttled[j["id"]]["kids"] if j["id"] in self._throttled else self._beside(kind, pid)
            pids = (group_members(pid) or [] if kind == "group" else [pid]) + [k[0] for k in kids]
            times, hidden = {}, False
            for p in pids:
                try:
                    times[p] = cpu_times(int(p))
                except (OSError, AttributeError, psutil.Error):
                    hidden = True               # (one of another user: the others count all the same)
            times = {p: x for p, x in times.items() if x is not None}
            if times or hidden:
                out[j["id"]] = started, times
        for (pid, started), info in self._tier3.items():
            if info.get("duty"):
                try:
                    times = cpu_times(int(pid))
                except (OSError, AttributeError, psutil.Error):
                    continue
                if times is not None:
                    out[(pid, started)] = started, {pid: times}
        return out

    def _controlled_pct(self, t, cores):
        """What the jobs that can be slowed have used since the last look, in percent of the machine, or None the first time.
        Processes that have ended since then count too (real_use.spent): most compilers live for less than a second."""
        m, now_seen = self._cpu_cap, {}
        since, was = m["at"], m["seen"]
        used = 0.0
        for who, (started, times) in self._controlled_times().items():
            before, owed = was.get(who) or ({} if since and started >= since else times, [])
            s, owed = spent(before, times, owed, t)
            used += s
            now_seen[who] = times, owed
        m["at"], m["seen"] = t, now_seen
        return 100.0 * used / (t - since) / cores if since is not None and 0 < t - since < 30 else None

    def cap_limit(self, key="cpu_cap_pct"):
        """A live CPU target at this moment, in percent of the machine (0: none): the permanent one or that of a rule by
        situation, whichever is lower (when.py). jobs_cap_pct: the one that counts loadcap's jobs alone."""
        return int(self.limits_now()[key] or 0)

    def _cap_targets(self):
        """Both targets for the same instant, even when a rule changes from one kind to the other."""
        st = self.limits_now()
        return int(st["cpu_cap_pct"] or 0), int(st["jobs_cap_pct"] or 0)

    def cap_changed(self):
        """The settings have changed: say at once what a new target means, not only with the next tick."""
        c = self.cpu_cap
        limit, jobs = self._cap_targets()
        total, others = float(self.mac.get("cpu_pct") or 0.0), c["others_pct"] or 0.0
        if jobs != c["jobs"]["limit_pct"]:
            uses = [u["seen"][-1][2] if u["seen"] else None for u in self._use.values()]        # (None: it has just started)
            used = 100.0 * sum(x or 0 for x in uses) / max(1, self.mac.get("cores") or 1)
            c["jobs"] = dict(c["jobs"], limit_pct=jobs, used_pct=round(used, 1), action=self._jobs_words(jobs, used) if jobs and None not in uses else "")
        if limit != c["limit_pct"]:
            c["limit_pct"] = limit
            c.update(total_pct=round(total, 1), uncontrolled_pct=others, unreachable=0 < limit <= others,
                     action=self._cap_words(limit, total, others) if limit else "")

    @staticmethod
    def _cap_words(limit, total, others, how=None, run=None):
        """What the live target does now, for people. how: how far the jobs are slowed for it, None: they aren't (yet). run: the
        share of the time they run, whatever slows them. None: a new setting, before the next reading."""
        if others >= limit:
            return "other programs alone use %.0f%% of the computer, so jobs are slowed as far as loadcap goes%s" % (
                others, ", to about a fifth of their speed" if system.limit_cpu is None else ": together they get %g%% of the CPU" % (limit * CPU_DUTY_FLOOR))
        if how:
            return "holding CPU under %d%% (%s)" % (limit, how)
        if run == 1.0 and total > limit:       # _duty_for leaves a small excess alone
            return "everything together uses %g%%: jobs aren't slowed" % round(total, 1)
        return "everything together uses %.0f%%%s" % (total, ", so jobs are being slowed" if total > limit else
                                                      OTHER_LIMIT % "jobs" if run is not None and run < 0.99 else ": jobs aren't slowed")

    @staticmethod
    def _jobs_words(limit, used, slowed=False, run=None):
        """...and what the target for the jobs alone does."""
        if not slowed:
            if run == 1.0 and used > limit and system.limit_cpu is None:
                return "the jobs use %g%% of the computer: they aren't slowed" % round(used, 1)
            return "the jobs use %.0f%% of the computer%s" % (used, ", so they are being slowed" if used > limit else
                                                              OTHER_LIMIT % "them" if run is not None and run < 0.99 else ": they aren't slowed")
        if run <= CPU_DUTY_FLOOR and used > limit * 1.15 and system.limit_cpu is None:
            return "the jobs use %.0f%%, although they are slowed as far as loadcap goes" % used
        return "holding the jobs at %d%%: they use %.0f%% and %s" % (limit, used, "are slowed" if system.limit_cpu else "run %d%% of the time" % round(run * 100))

    def cpu_cap_tick(self, t=None):
        """Every second: hold the whole machine under one live target and the jobs alone under the other (cap_limit), by the share
        of the time that the jobs run. Down at once, up in steps. In slices they run at full speed and then not at all, so a
        reading of one second says nothing: what counts is the average over the last four readings (several slices), and how
        much of it they ran."""
        t = now() if t is None else t
        c, m = self.cpu_cap, self._cpu_cap
        limit, jobs = self._cap_targets()
        c["limit_pct"] = limit
        if not self.mac_awake:
            limit = jobs = 0
        if system.limit_cpu is not None:
            self._cap_by_rate(t, limit, jobs)
            return
        if limit > 0 or jobs > 0:
            total, seconds, ran = float(self.mac.get("cpu_pct") or 0.0), t - (m["at"] or t), self._effective_throttle()[1]
            used = self._controlled_pct(t, max(1, int(self.mac.get("cores") or os.cpu_count() or 1)))
            if used is None:            # (the first look doesn't tell yet. As if it all were the jobs': never too strict)
                m["slices"], used = [], total if m["seen"] else 0.0
            else:
                m["slices"] = (m["slices"][-3:] if ran < 0.99 else []) + [(seconds, used, total, ran)]
                long = sum(x[0] for x in m["slices"])
                used, total, ran = (sum(x[0] * x[n] for x in m["slices"]) / long for n in (1, 2, 3))
            mine = max(0.0, min(total, used))
        else:
            m.update(at=None, seen={}, slices=[])
        before = c["active"], c["duty"], c["unreachable"], c["jobs"]["active"], c["jobs"]["limit_pct"]
        if limit <= 0:
            c.update(NOT_SLOWED)
            m["slowed"] = None
        else:
            duty = min(self._duty_for(limit - (total - mine), mine, ran), round(c["duty"] + CPU_RECOVER_STEP, 3))
            if duty < 1.0 or m["slowed"] is not None and t - m["slowed"] >= LOW_HOLD_S:
                m["slowed"] = t if duty < 1.0 else None
            c.update(active=duty < 1.0, duty=duty, total_pct=round(total, 1), controlled_pct=round(mine, 1),
                     uncontrolled_pct=round(total - mine, 1), unreachable=total - mine >= limit)
        if jobs <= 0:
            c["jobs"] = dict(NO_JOBS_CAP)
        elif not m["slices"]:
            c["jobs"] = dict(c["jobs"], limit_pct=jobs)
        else:
            duty = min(self._duty_for(jobs, used, ran), round(c["jobs"]["duty"] + CPU_RECOVER_STEP, 3))
            c["jobs"] = {"limit_pct": jobs, "active": duty < 1.0, "duty": duty, "used_pct": round(used, 1), "action": ""}
        run = self._effective_throttle()[1]             # (the stricter one of the two, and the fan limit)
        if limit > 0:
            c["action"] = self._cap_words(limit, total, total - mine, "jobs run %d%% of the time" % round(run * 100) if c["active"] and run >= c["duty"] else None, run)
        if jobs > 0 and m["slices"]:
            unread = m["seen"] and not any(times for times, _owed in m["seen"].values())
            c["jobs"]["action"] = "loadcap can't read here what the jobs use, so this target does nothing" if unread else \
                self._jobs_words(jobs, used, c["jobs"]["active"] and run >= c["jobs"]["duty"], run)
        if before != (c["active"], c["duty"], c["unreachable"], c["jobs"]["active"], c["jobs"]["limit_pct"]):
            LOG.info("cpu_cap: limit=%d%% total=%.1f%% ctrl=%.1f%% duty=%.2f; jobs only: limit=%d%% used=%.1f%% duty=%.2f",
                     limit, c["total_pct"], c["controlled_pct"], c["duty"], jobs, c["jobs"]["used_pct"], c["jobs"]["duty"])
            self.changed()

    @staticmethod
    def _duty_for(allowed, used, ran):
        """The share of the time at which the jobs, which used so much while they ran for `ran` of it, use just what they may."""
        duty = ran * allowed / max(used, 0.1)
        return 1.0 if duty >= 0.99 else round(max(CPU_DUTY_FLOOR, duty), 3)

    def _cap_by_rate(self, t, limit, jobs_limit=0):
        """The CPU cap on Windows: no slices, no background priority. Windows itself can hold a job to a share of the
        machine (system.limit_cpu). Whatever other programs leave of the cap is divided among the jobs, every second:
        one that uses less than an equal share gets what it uses and some room, the others divide the rest. So
        together they cannot go over the cap, also when one of them suddenly wants more. jobs_limit: the target for the jobs
        alone, where what other programs use plays no part.
        A limit is written as seldom as possible, because Windows starts counting afresh each time: written every second, 40 % let 46 %
        through, and five times a second 88 % (measured on GitHub's computers, December 2026; left alone 40 %)."""
        c, m = self.cpu_cap, self._cpu_cap
        cores = max(1, int(self.mac.get("cores") or os.cpu_count() or 1))
        jobs, most = {}, {}                     # most: jobs with a limit of their own (--max-cpu), in percent of the machine
        for j in self.active_jobs(cloud=False):
            if limit <= 0 and jobs_limit <= 0 and not j.get("max_cpu"):
                continue
            kind, pid, _started = self._authority(j) if self._throttle_ok(j) else (None, 0, None)
            cpu_s = system.cpu_seconds(pid) if kind == "group" else None
            if cpu_s is not None:
                jobs[pid] = cpu_s
                if j.get("max_cpu"):
                    most[pid] = min(100.0, 100.0 * j["max_cpu"] / cores)
        stuck = self._rates_lift([g for g in self._rates if g not in jobs])
        for g, cpu_s in jobs.items():           # (did its limit hold it back since the last look? limit_bites)
            r = self._rates.setdefault(g, {"pct": None, "cpu_s": None})
            seen_at, seen_s = r.get("seen") or (t, cpu_s)
            if t - seen_at >= 0.2 and (r["pct"] or 100) < 100 and cpu_s - seen_s >= 0.85 * r["pct"] / 100.0 * cores * (t - seen_at):
                r["bites"] = True
            if t - seen_at >= 0.2 or "seen" not in r:
                r["seen"] = (t, cpu_s)
        if jobs_limit <= 0 and c["jobs"] != NO_JOBS_CAP:
            c["jobs"] = dict(NO_JOBS_CAP)
            self.changed()
        if limit <= 0 and jobs_limit <= 0:
            for g in most if most and self._watchdog_sync() else ():
                if self._rates[g]["pct"] != most[g]:
                    try:
                        system.limit_cpu(g, most[g])
                        self._rates[g]["pct"] = most[g]
                    except OSError as e:
                        LOG.warning("CPU limit of group %d: %s", g, e)
            m.pop("last", None)
            m.pop("others", None)
            if c["action"] != stuck or c["active"] and not stuck:
                c.update(NOT_SLOWED, active=bool(stuck), action=stuck)
                self.changed()
            return
        # The machine and the jobs are read at the same moment: a reading of one second against one of another would
        # count the jobs' own load as that of other programs.
        busy_s, last, new = system.machine_cpu_seconds(), m.get("last"), [g for g in jobs if self._rates[g]["cpu_s"] is None]
        for g in new:
            self._rates[g]["cpu_s"] = jobs[g]
        used, total = {}, float(self.mac.get("cpu_pct") or 0.0)
        if last and t - last[0] >= 0.2:
            full_s = (t - last[0]) * cores / 100.0          # CPU seconds in one percent of the machine
            total = min(100.0, (busy_s - last[1]) / full_s)
            used = {g: min(100.0, (jobs[g] - self._rates[g]["cpu_s"]) / full_s) for g in jobs if g not in new}
            if not new:                         # (what a new one has used so far is not known)
                m["others"] = [x for x in m.get("others", ()) if t - x[0] < RATE_HOLD_S] + [(t, total - sum(used.values()))]
        elif last:
            return
        m["last"] = (t, busy_s)
        others = max([x[1] for x in m.get("others", ())] + [0.0])       # (their most in the last seconds: it varies all the time)
        for g in jobs:
            self._rates[g]["cpu_s"] = jobs[g]
        ctrl = min(total, sum(used.values()))
        budget = max(limit - others, limit * CPU_DUTY_FLOOR) if limit > 0 else 100.0
        if jobs_limit > 0:
            budget = min(budget, jobs_limit)
        held = {g for g in used if self._rates[g]["pct"] is not None and used[g] >= 0.85 * self._rates[g]["pct"]}
        wants = {g: min(most.get(g, 100.0), 100.0 if g in held or g not in used else used[g] * 1.3 + 2) for g in jobs}
        rest, shares = budget, {}
        for n, g in enumerate(sorted(jobs, key=lambda g: wants[g])):
            shares[g] = min(wants[g], rest / (len(jobs) - n))
            rest -= shares[g]
        failed = ""
        if jobs and self._watchdog_sync():      # (first who lifts them if this process goes)
            for g, share in shares.items():
                share = min(most.get(g, 100.0), share + rest / len(jobs))
                r, up = self._rates[g], share - (self._rates[g]["pct"] or 0.0)
                # (down at once, but for half a percent of all together. Up a little: only now and then)
                if r["pct"] is None or r["pct"] > most.get(g, 100.0) or up < -0.5 / len(jobs) or \
                        up > 0.5 and (up > 0.25 * r["pct"] or t - r.get("at", 0.0) >= RATE_HOLD_S):
                    try:
                        system.limit_cpu(g, share)
                        r.update(pct=share, at=t)
                    except OSError as e:
                        failed = str(e)
        elif jobs:
            failed = "the process that would lift the limits again does not start"
        if held:
            m["last_over"] = t
        failed = "Windows does not let loadcap limit a job's CPU: " + failed if failed else ""
        active = bool(jobs) and t - m["last_over"] < 3.0        # (what a held job gets varies from second to second)
        before = (c["active"], c["unreachable"], c["jobs"]["active"])
        if jobs_limit > 0:
            duty = round(budget / 100.0, 3) if active else 1.0
            c["jobs"] = {"limit_pct": jobs_limit, "active": active, "duty": duty, "used_pct": round(ctrl, 1),
                         "action": stuck or failed or self._jobs_words(jobs_limit, ctrl, active and budget >= jobs_limit, duty)}
        active = active and limit > 0
        c.update(active=active, duty=round(min(1.0, budget / 100.0), 3) if active else 1.0, total_pct=round(total, 1),
                 controlled_pct=round(ctrl, 1), uncontrolled_pct=round(total - ctrl, 1), unreachable=0 < limit <= total - ctrl)
        c["action"] = "" if limit <= 0 else stuck or failed or self._cap_words(
            limit, total, total - ctrl, "jobs get up to %.0f%% of the CPU" % budget if active else None)
        if (c["active"], c["unreachable"], c["jobs"]["active"]) != before:
            self.changed()

    def _rates_lift(self, groups=None):
        """Windows: these jobs (None: all) get their CPU limit lifted. One that Windows refuses stays in the list, for the
        next tick. -> "", or what to say about those"""
        failed = ""
        for g in list(self._rates) if groups is None else groups:
            if self._rates[g]["pct"] is not None:
                try:
                    system.limit_cpu(g, None)       # (nothing to do for a job that has gone)
                except OSError as e:
                    if not failed:
                        failed = "Windows has not lifted the CPU limit of every job yet (%s); trying again" % (e.strerror or e)
                    if self._rates[g]["cpu_s"] is not None:         # (once, not with every tick)
                        LOG.warning("CPU limit of group %d: %s", g, e)
                    self._rates[g]["cpu_s"] = None
                    continue
            del self._rates[g]
        return failed

    def heat_tick(self, t=None):
        """Every 1-2 s: the fan limit and the CPU cap, and then what is slowed for either (_throttle_sync)."""
        t = now() if t is None else t
        self._continue_leftovers()
        self.cpu_cap_tick(t)
        self.limits_tick()
        h, m = self.heat, self._heat
        limit = h["limit_rpm"] = self.fan_limit_rpm()
        if limit is None and not self.cap_on() and m["paused"] is False and h["status"] == "ok" and \
                not h["level"] and not self._throttled and not self._tier3:
            return
        if m["paused"] is None:                 # after a start: jobs paused for heat are found in the database
            m["paused"] = bool(self._heat_paused())
        f = self.fans
        usable = f is not None and t - f["at"] <= HEAT_STALE_S and f.get("ok", True)
        rpm = max([x["rpm"] for x in f["fans"]] or [0]) if usable else None
        if limit is None or not self.mac_awake:
            # no fan limit, or asleep: fan level goes to 0 (CPU cap still syncs below when awake)
            m.update(above=None, below=None, atlimit=None, nodata=None, suspended=False)
            if h["level"]:
                self._heat_level(0, t, "the fan limit is off" if limit is None else "%s is asleep" % THE_MACHINE)
            if limit is None:
                self._heat_resume(t, "the fan limit was switched off", everything=True)
            self._heat_status("cooling" if m["paused"] else "ok", t)
            self._throttle_sync(t)
            return
        if rpm is None:
            # That is neither "over" nor "quiet": the level stays where it is and no clock runs. After HEAT_NODATA_S the limit is
            # suspended, visibly, until readings return.
            m.update(above=None, below=None, atlimit=None)
            m["nodata"] = m["nodata"] or t
            if not m["suspended"] and t - m["nodata"] >= HEAT_NODATA_S:
                m["suspended"] = True
                if h["level"]:
                    self._heat_level(0, t, "no fan readings for %d min" % (HEAT_NODATA_S / 60))
                self._heat_resume(t, "fan readings unavailable for %d min" % (HEAT_NODATA_S / 60), everything=True)
                self.event("Fan readings unavailable for %d min; limit suspended: %sjobs run at full speed, and jobs "
                           "paused for the fans are resumed, until readings return" % (HEAT_NODATA_S / 60, LOCAL),
                           level="warn", private=True)
            self._heat_status("no_readings", t)
            self._throttle_sync(t)
            return
        m.update(nodata=None, suspended=False)
        m["above"] = (m["above"] or t) if rpm > limit else None
        m["below"] = (m["below"] or t) if rpm < self.fan_release_rpm(limit) else None
        m["atlimit"] = (m["atlimit"] or t) if rpm <= limit else None
        if m["above"] is not None and t - m["above"] >= HEAT_OVER_S:
            if h["status"] != "over" and not h["level"]:
                self.event("Fans over your limit (%d RPM, limit %d): slowing the %sjobs that can be slowed" % (rpm, limit, LOCAL),
                           level="warn", private=True)
            self._heat_status("over", t)
            if h["level"] == 0:
                self._heat_level(3, t)
            elif h["level"] < 5 and t - m["stepped"] >= HEAT_STEP_S:
                self._heat_level(h["level"] + 1, t)
            elif h["level"] == 5 and t - max(m["level5"] or t, m["paused_at"]) >= HEAT_PAUSE_S:
                self._heat_pause_one(t)
        else:
            if h["level"] and (m["below"] is not None and t - max(m["below"], m["stepped"]) >= HEAT_COOL_STEP_S or
                               m["atlimit"] is not None and t - max(m["atlimit"], m["stepped"]) >= HEAT_ATLIMIT_S):
                self._heat_level(h["level"] - 1, t)
            if m["paused"]:
                if m["below"] is not None and t - max(m["below"], m["resumed"]) >= HEAT_RESUME_S:
                    self._heat_resume(t, "the fans are under your limit again")
                elif not h["level"] and m["atlimit"] is not None and \
                        t - max(m["atlimit"], m["resumed"], m["stepped"]) >= HEAT_RESUME_S:
                    self._heat_resume(t, "the fans have stayed at or under your limit")
            status = "cooling" if (h["level"] or m["paused"]) else "ok"
            if status == "ok" and h["status"] in ("over", "cooling"):
                self.event("Fans are back under your limit: %sjobs run at full speed" % LOCAL, private=True)
            self._heat_status(status, t)
        self._throttle_sync(t)

    def fan_changed(self):
        """The settings have changed: say at once what a new fan limit means. The next tick acts on it."""
        t, f, h = now(), self.fans, self.heat
        before, limit = h["limit_rpm"], self.fan_limit_rpm()
        h["limit_rpm"] = limit
        rpm = max([x["rpm"] for x in f["fans"]] or [0]) if f is not None else 0
        if limit is None:
            if h["level"]:
                self._heat_level(0, t, "the fan limit is off")
            self._heat_status("ok", t)
        elif h["status"] == "over" and f is not None and rpm <= limit:
            self._heat_status("cooling", t)
        elif h["status"] == "cooling" and limit != before and rpm > limit:
            self._heat["above"] = t - HEAT_OVER_S       # (the jobs are slowed already: no need to wait and see)
            self._heat_status("over", t)
        elif h["status"] == "ok":
            h["action"] = ""            # (it may still say that the limit is off)

    def _heat_status(self, status, t):
        if self.heat["status"] != status:
            self.heat.update(status=status, since=t)
            self.changed()

    def _heat_level(self, level, t, why=""):
        h, m = self.heat, self._heat
        h["level"] = level
        m["stepped"], m["level5"] = t, (t if level == 5 else None)
        h["action"] = ((LOCAL + "jobs run at full speed") if level == 0 else (LOCAL + "jobs moved to background priority") if level == 1
                       else "%sjobs run %d%% of the time, at background priority" % (LOCAL, round(HEAT_DUTY[level] * 100))) + (
                           " (%s)" % why if why else "")
        self.changed()

    def _heat_paused(self):
        """Jobs held for the fan limit, the most important first."""
        return self.db.q("SELECT j.id, j.label FROM jobs j LEFT JOIN sessions s ON s.id = j.session_id "
                         "WHERE j.reason='heat' AND j.desired='paused' AND j.state IN ('paused','pausing','needs_relaunch') "
                         "ORDER BY COALESCE(s.priority, 2), j.created_at")

    def _heat_pause_one(self, t):
        """Slowing everything was not enough: pause one Mac job, the least important and, among those,
        the newest. A user pause is never touched."""
        h, m = self.heat, self._heat
        m["paused_at"] = t
        cands = [j for j in self.active_jobs(cloud=False)
                 if j["state"] in ("running", "resuming") and j["desired"] == "running" and not j["exited"]
                 and not j.get("relaunch_wait") and not j["cancel_requested"]
                 and (j["pid"] or not self._lease_queued(j))]       # (one that is still queued makes no heat)
        if not cands:
            h["action"] = "every %sjob is slowed or paused; nothing more can be done" % LOCAL
            return
        j = self.least_important(cands)[0]
        ask = self._authority(j)[0] is None     # not a process client.py reported: its session has to pause it
        self.request_pause(j["id"], "heat")
        m["paused"] = True
        h["action"] = "paused '%s'" % j["label"]
        self.job_event(j, "Paused '%s': the fans are still over your limit with every job slowed%s. It resumes when they are quiet"
                       % (j["label"], "; its session was asked to pause it" if ask else ""), "warn", private=True)
        if ask:
            self.outbox(j["session_id"], "command", {
                "kind": "stop_job", "job_id": j["id"], "label": j["label"], "reason": "heat",
                "text": "The fans have been over the user's limit for minutes although every job was slowed. Please pause "
                        "'%s' now (save first) and report POST /jobs/%s/state {\"state\": \"paused\", \"reason\": \"heat\"}. "
                        "It is resumed (a job_change with desired running) when the fans are quiet." % (j["label"], j["id"]),
                "at": now()})
        self.changed()

    def _heat_resume(self, t, why, everything=False):
        """Resume what was paused for heat: one job per HEAT_RESUME_S of quiet fans (all of them at once
        would bring the heat straight back), or everything when the limit no longer applies."""
        m = self._heat
        rows = self._heat_paused()
        for j in rows if everything else rows[:1]:
            try:
                self.request_resume(j["id"], actor=why)
            except ApiError:
                pass
        m["resumed"] = t
        m["paused"] = bool(self._heat_paused())
