"""The swap / RAM guard and stop requests: who is asked to save and stop, escalation to SIGTERM and
SIGKILL, and the only place that sends those signals (_signal_job)."""
import time

import psutil

from .. import system
from ..system import os, signal
from .base import ENDED
from .config import (ALLOW_RELAUNCH, COOP_ONLY, COOP_QUIET_S, GUARD_GRACE_S, GUARD_IDLE_S, GUARD_KILL_WAIT_S, GUARD_TERM_GRACE_S,
    STOP_TERM_GRACE_S, SWAP_SETTLE_S)
from .learned import _down
from .procs import (group_members, group_others, now, proc_started, proc_state)
from .validate import ApiError


RAM_SHORT = "only %.1f GB free, under the %g GB headroom"
RAM_WAITS = "waiting for free RAM to stay above %g GB"
RAM_WORDS = ("only ", "waiting for free RAM ")       # (how those two begin, and no other reason does)


class GuardMixin(object):
    def _ram_line(self, headroom):
        """-> (free RAM in GB below which the guard trips, what ends such a trip). The headroom, except while one job
        runs alone below it (alone.py): then half of what was expected to stay free next to it."""
        held = self.db.q("SELECT alone FROM leases WHERE status='granted' AND backend='mac' LIMIT 2")
        if len(held) == 1 and held[0]["alone"] is not None and held[0]["alone"] / 2.0 < headroom:
            return held[0]["alone"] / 2.0, min(held[0]["alone"] * 0.75, self._roomy_from(headroom))
        return headroom, self._roomy_from(headroom)

    def _roomy_from(self, headroom):
        """Free RAM in GB from which on it isn't little: the headroom and a margin. (A small machine has a small headroom:
        one of 8 GB might never have 1 GB more than that free again.)"""
        return headroom + min(self.guard_clear_margin_gb, headroom / 4.0)

    def _swap_settles(self, sw, short):
        """Swap that grew while memory wasn't short is idle memory that the system has put away. After one to two minutes
        of that it is the new baseline: else it would count as growth when memory is short some hours later."""
        if short:
            self._swap_seen = None
        elif self._swap_seen is None:
            self._swap_seen = (time.monotonic(), sw)
        elif time.monotonic() - self._swap_seen[0] >= SWAP_SETTLE_S:
            before = min(self._swap_seen[1], sw)
            self._swap_seen = (time.monotonic(), sw)
            if before > self.guard["swap_baseline_mb"]:
                self._swap_counts_from(before)

    def _swap_counts_from(self, mb):
        """What swap grows beyond this is growth for the guard."""
        self.guard["swap_baseline_mb"] = mb

    def _short_for_nothing(self, short):
        """short: free RAM is the only trouble. Has that been so for a while with no job of ours there? Then other
        programs hold the memory and nothing can be stopped: a trip would only keep the queue closed for as long as
        they do, also for a job that fits. Admission looks at the free RAM itself."""
        if not short or self._our_jobs_there():
            self._short_since = None
            return False
        if self._short_since is None:
            self._short_since = time.monotonic()
        return time.monotonic() - self._short_since >= GUARD_IDLE_S and self._guard_rested()

    def headroom_changed(self):
        """A trip about free RAM names the new headroom at once, not the old one until the next sample. (Only words: whether
        the trip is over is for the samples to say, as always.)"""
        g, free, headroom = self.guard, self.mac["ram_available_gb"], self.settings()["ram_headroom_gb"]
        if g["status"] == "tripped" and self._guard_ram:
            line, enough = self._ram_line(headroom)
            why = [RAM_SHORT % (_down(free), headroom)] if free < line else []
            why += [r for r in g["reason"].split("; ") if not r.startswith(RAM_WORDS)]
            g["reason"] = "; ".join(why) or RAM_WAITS % round(enough, 2)

    def guard_tick(self, sample):
        self.mac = sample
        st = self.settings()
        g = self.guard
        g["mode"], g["headroom_gb"] = st["guard_mode"], st["ram_headroom_gb"]
        g["free_gb"] = sample["ram_available_gb"]
        sw = sample["swap_used_mb"]
        if g["swap_baseline_mb"] is None or sw < g["swap_baseline_mb"]:
            # The first look, or swap shrank. (What swap was before a restart says nothing: it may have grown while no coordinator ran,
            # for days perhaps, and the first job would be stopped for that.)
            self._swap_counts_from(sw)
        # More swap alone says little: macOS and Linux put idle memory there with plenty of RAM free. It counts while the
        # system itself reports pressure (then "available" can look high: compressed memory, file cache) or RAM is little.
        roomy = sample["ram_available_gb"] >= self._roomy_from(st["ram_headroom_gb"])
        short = sample["pressure"] != "normal" or not roomy
        if system.SWAP_GROWS_WHEN_SHORT:
            self._swap_settles(sw, short)
        else:
            g["swap_baseline_mb"] = sw          # Windows: free RAM decides alone, no growth ever counts
        grew = st["guard_mode"] == "growth" and sw > g["swap_baseline_mb"] + st["swap_growth_mb"]
        reasons, watch = [], []
        line, enough = self._ram_line(st["ram_headroom_gb"])
        ram_short = sample["ram_available_gb"] < line
        if ram_short:
            reasons.append(RAM_SHORT % (_down(sample["ram_available_gb"]), st["ram_headroom_gb"]))
        elif sample["ram_available_gb"] < st["ram_headroom_gb"] * 1.25:
            watch.append("free RAM close to the headroom")
        if st["guard_mode"] == "strict" and sw > 0 and system.SWAP_GROWS_WHEN_SHORT:
            reasons.append("swap in use (%.0f MB)" % sw)
        elif grew and short:
            reasons.append("swap grew by %.0f MB" % (sw - g["swap_baseline_mb"]) + (
                "" if ram_short or sample["pressure"] == "critical" else " with memory pressure raised" if roomy else
                " with only %.1f GB free" % sample["ram_available_gb"]))
        if sample["pressure"] == "critical":
            reasons.append("memory pressure critical")
        elif sample["pressure"] == "warn":
            watch.append("memory pressure elevated")
        prev = g["status"]
        since = ram_short or self._short_since is not None or (prev == "tripped" and self._guard_ram)
        if self._short_for_nothing(since and sample["ram_available_gb"] < enough and len(reasons) == int(ram_short)):
            watch, reasons, ram_short, self._guard_ram = reasons + watch, [], False, False
        bad = bool(reasons)
        # Hysteresis: one odd sample neither trips the guard nor ends a trip, or it would flap around the headroom, granting and
        # refusing leases. A trip about free RAM, or while swap has grown, ends only after guard_clear_samples samples with enough
        # RAM; any other ends with its cause. Samples with grown swap count towards the trip from the first on, so that a
        # shortage that follows is acted on at once.
        self._guard_bad = self._guard_bad + 1 if bad or grew else 0
        if prev == "tripped":
            self._guard_ram = self._guard_ram or ram_short
            self._guard_good = self._guard_good + 1 if (not bad and sample["ram_available_gb"] >= enough) else 0
            tripped = bad or ((self._guard_ram or grew) and self._guard_good < self.guard_clear_samples)
        else:
            tripped = bad and self._guard_bad >= self.guard_trip_samples
            self._guard_ram, self._guard_good = tripped and ram_short, 0
        if tripped and not bad:
            watch = [RAM_WAITS % round(enough, 2)]
        g["status"] = "tripped" if tripped else ("watch" if (watch or reasons) else "ok")
        g["reason"] = "; ".join(reasons or watch)
        if g["status"] != prev:
            g["asked"] = None
            self.event("Swap/RAM guard: %s%s" % (g["status"], (" (%s)" % g["reason"]) if g["reason"] else ""),
                       level="warn" if g["status"] == "tripped" else "info")
            if prev == "tripped":
                if grew:                        # ...and so does the growth: this one is over, memory isn't short any more
                    self._swap_counts_from(sw)
                    self._guard_bad = 0         # (samples with grown swap had counted on)
                self._guard_asked.clear()       # the next trip starts afresh
                self._left_most = None
                self._target = None
                self._owed_resumes()            # Resumes pressed during the trip are carried out now
                self._stops_revoke()            # requests not yet enforced are withdrawn, not forgotten
                self.schedule()
        if self._stops_restored and not bad and not tripped:
            self._stops_restored = False
            self._stops_revoke()                # what the guard asked for before a restart is not needed any more
        if self._owed and not tripped and not bad:
            self._owed_resumes()                # (also the ones a restart found in the database)
        self._stops_tick(tripped and bad)       # every stop request is followed up on every sample
        if tripped and bad:                     # act only on a sample that is itself bad
            self._guard_act(reasons, sw)

    def _owed_resumes(self):
        """Carry out the Resumes that were pressed while the guard needed their job stopped (request_resume)."""
        self._owed = False
        for j in self.db.q("SELECT id FROM jobs WHERE resume_owed=1 AND desired='paused' AND state != 'finished'"):
            self.db.update("jobs", "id", j["id"], {"resume_owed": 0})
            r = self._stops.get(j["id"])
            if r is not None and r["stage"] not in ("term", "kill"):
                self._stops.pop(j["id"], None)      # withdrawn here, by the Resume
            try:
                self.request_resume(j["id"], actor="memory is free again; Resume was pressed during the guard trip")
            except ApiError:
                pass

    def _guard_act(self, reasons, sw):
        g = self.guard
        grew = g["mode"] == "growth" and any(r.startswith("swap grew") for r in reasons)
        if self._target:
            r, j = self._stops.get(self._target), self.job(self._target, must=False)
            if r is not None and (r["stage"] != "coop" or r.get("told") and j is not None and self._coop_running(j) and
                                  now() - r["asked_at"] < GUARD_GRACE_S):
                return      # its grace period or force-stop is under way, or its session was told only just now: one at a time
            # (asked whether or not swap has grown: _gone also clears away a group that has ended)
            gone = r is None and (j is None or j["state"] == "finished" or self._gone(j))
            self._target = None
            if gone and grew:
                self._swap_counts_from(sw)      # acted on this growth; only new growth trips again
            return          # (this sample may predate the memory that the job frees when it exits: the next job from a fresh one)
        forcing = [jid for jid, r in self._stops.items() if r["stage"] in ("term", "kill")]
        if forcing:         # a job from an earlier trip is still being force-stopped: nobody else is asked before it is gone
            self._target = forcing[0]
            self._guard_asked.add(forcing[0])
            return
        # Each job is asked once per trip. A notebook kernel that stays after its job said it exited still holds its memory
        # (_lingering), and so does a group whose leader has exited while a member runs on.
        jobs = [j for j in self.active_jobs(cloud=False) if not j["exited"] or self._lingering(j)]
        mac = [j for j in jobs if j["state"] in ("running", "resuming", "pausing", "paused") and
               (self._alive(j) is True or self._group_state(j["id"]) == "alive")]
        cands = [j for j in mac + [j for j in jobs if self._unverified(j)] if j["id"] not in self._guard_asked]
        for j in [j for j in cands if j["id"] in self._frozen and not j.get("resume_cmd")]:     # nothing could relaunch it
            cands.remove(j)
            self._guard_asked.add(j["id"])
            self.job_flag(j, "frozen_no_resume", "'%s' is frozen and holds RAM while memory is tight, but has no resume command so the guard "
                                                 "did not kill it; Stop or Resume it yourself" % j["label"], cooldown=300)
        if not cands:
            if grew and not mac and not any(self._coop_running(j) for j in jobs):
                # Nothing (left) to stop: the growth is accepted, else the guard would stay tripped until a reboot, as swap
                # doesn't shrink. Not while an asked job is still running: its memory has not been freed.
                self._swap_counts_from(sw)
            return
        t, why = self.guard_choice(cands, mac)      # the job that is the reason first (over_use.py)
        if t is None:
            return
        self.request_pause(t["id"], "guard", exit_after_save=True)
        j = self.job(t["id"])
        r = self._stop_open(j, prev=self._stops.get(t["id"]) or t)
        r["why"] = why
        self._target = t["id"]
        self._guard_asked.add(t["id"])
        tell = r["kind"] is None and self._alive(j) is not True     # nothing to wait for and nothing to signal
        if not self.plain_run(j):               # (a plain command hears nothing before the SIGTERM: it may well end by itself, or go on)
            self._guard_stopped_at = now()
        g["asked"] = {"job_id": t["id"], "label": t["label"], "why": why}
        self._guard_note(t, "asked '%s' to save and stop to free memory (%s)%s%s" % (
            t["label"], "; ".join(reasons), why and ": " + why, "; it has no process on record, so its session was told to stop it" if tell else ""),
            private=bool(why))      # (what a job uses is not for the public page)
        if tell:
            self._stop_tell(j, r, unconfirmed=self.reporterless(t))

    def _unverified(self, j):
        """A Mac job that may be running although no process can be verified for it (no pid on record, as with most jobs that a
        session runs by hand, or one that cannot be inspected): it can't be watched or signalled, but it holds memory all the
        same. Not one that waits for its relaunch or its lease: nothing runs yet."""
        return (j["backend"] == "mac" and not j["exited"] and j["state"] in ("running", "resuming", "pausing")
                and not j.get("relaunch_wait") and self._alive(j) is None and self._group_state(j["id"]) is None
                and not self._lease_queued(j))

    def _lease_queued(self, j):
        """The job has asked for a local lease and holds none yet. Also when it never got one: its client went
        away while it waited, and the reaper took the request back (nobody was left to start the command)."""
        rows = self.db.q("SELECT status, granted_at FROM leases WHERE job_id=? AND backend='mac'", (j["id"],))
        got = {r["status"] for r in rows}
        if "granted" in got:
            return False
        return "queued" in got or (got == {"released"} and not j.get("reported") and not any(r["granted_at"] for r in rows))

    def _coop_running(self, j):
        """Does a Mac job without a verified process still count as running? Yes until something says it stopped; also when it
        was marked paused only because it had never reported (request_pause)."""
        r = self._stops.get(j["id"])
        running = self._unverified(j) or bool(
            r and r.get("unconfirmed") and j["backend"] == "mac" and j["state"] == "paused"
            and not j["exited"] and not j.get("reported") and self._alive(j) is None)
        if not running or not self._session_quiet(j):
            return running
        # Nothing will ever say that the job stopped: it counts only while its session may still come back and fetch the request.
        return bool(r and r["stage"] == "coop" and not r.get("given_up") and now() - r["asked_at"] < COOP_QUIET_S)

    def _session_quiet(self, j):
        """Nobody is there who could be told about the job, or confirm anything for it: its session is stale (no heartbeats) or
        ended, or it has none."""
        s = self.session(j["session_id"], must=False)
        return s is None or s["status"] != "active"

    def _nobody_there(self, j):
        """A Mac job with no process on record whose session has gone quiet: nothing can confirm a
        Pause, and nothing can be told to stop it."""
        return (j["backend"] == "mac" and not j["pid"] and self._group_state(j["id"]) is None
                and self._session_quiet(j))

    def _guard_note(self, j, action, level="warn", private=None):
        self.guard["last_action"] = action
        self.guard["last_action_at"] = now()
        self.job_event(j, "Guard " + action, level, private=j.get("reason") == "heat" if private is None else private)

    def _stop_open(self, j, prev=None, force=False):
        """One stop request per job: a generation (jobs.stop_gen) and the exact process that may be signalled for it now
        (_authority). Its deadlines: SIGTERM GUARD_GRACE_S after the request, SIGKILL GUARD_TERM_GRACE_S after that. It ends when
        the process is gone, on Resume, or when the job is no longer asked to stop; another process that attaches gets a
        request of its own. force: the user's Stop: no grace period, and only the user takes it back. A request that replaces
        another one (prev) inherits that."""
        gen = int(j.get("stop_gen") or 0) + 1
        force = bool(force or (prev and prev.get("force_now")))
        self.db.update("jobs", "id", j["id"], {"stop_gen": gen, "stop_forced": int(force)})
        kind, pid, started = self._authority(j)
        was = prev["prev"] if prev and "prev" in prev else {"desired": (prev or j)["desired"] or "running"}
        self._stops[j["id"]] = {"gen": gen, "asked_at": now(), "stage": "asked", "at": None, "kind": kind,
                                "pid": pid, "started": started, "prev": was, "force_now": force}
        return self._stops[j["id"]]

    def _stops_restore(self):
        """After a restart: the rows say which jobs are still asked to stop. Those requests are opened again, each for the
        process that was re-adopted, so that they are followed up or withdrawn."""
        for j in self.db.q("SELECT * FROM jobs WHERE backend='mac' AND exit_after_save=1 AND desired='paused' AND "
                           "state IN ('pausing','paused') AND COALESCE(exited,0)=0"):
            forced = bool(j.get("stop_forced")) and j["state"] == "pausing"
            if forced or self._authority(j)[0] is not None:
                r = self._stop_open(j, prev={"prev": {"desired": "running" if j["reason"] == "guard" else "paused"}}, force=forced)
                r["restored"] = True            # (it may have had its SIGTERM already)
                self._stops_restored = True

    def _stop_gone(self, j, r):
        """The process this request was made for is verifiably gone."""
        if r["kind"] == "group":        # every member of the group, not just its leader
            return self._group_state(j["id"]) in (None, "dead")
        # After a restart we can still see workers whose leader died, even if we may no longer signal them.
        if r["kind"] is None and self.plain_run(j) and self._group_state(j["id"]) in ("alive", "unknown"):
            return False
        return (bool(j["exited"]) and not self._lingering(j)) or \
            (proc_state(r["pid"], r["started"]) if r["kind"] == "pid" else self._liveness(j)) == "dead"

    def _stops_tick(self, act):
        """Follow up every stop request on every sample, also when the trip has ended meanwhile (a job that has had its SIGTERM
        is followed to the end). `act`: the guard is tripped and this sample is itself bad; only then does a grace period
        that has run out lead to a SIGTERM."""
        for jid, r in list(self._stops.items()):
            j = self.job(jid, must=False)
            if j is None or j["state"] == "finished":
                self._stops.pop(jid, None)
                continue
            asked = bool(j["exit_after_save"]) and j["desired"] == "paused" and int(j.get("stop_gen") or 0) == r["gen"]
            same = self._authority(j) == (r["kind"], r["pid"], r["started"])
            if self._stop_gone(j, r):
                if asked and not same and not j["exited"] and self._liveness(j) == "alive":
                    self._stop_open(j, prev=r)      # another process has attached meanwhile: see below
                elif not self._user_stop_over(j):
                    self._stops.pop(jid, None)
                    if r["stage"] in ("term", "kill") and not j["exited"]:
                        # (only now: until its process has gone, the reason of a pause says whose it is, also after a restart)
                        by = {"reason": "guard", "resume_owed": 0} if not r.get("force_now") and self.stop_is_final(j) else {}
                        self._ended_silently(j, "stopped" if r.get("force_now") else "was force-stopped by the guard", "meanwhile",
                                             "To repeat it, run the command again." if self.stop_is_final(j) else
                                             "It is relaunched when memory is free: Resume was pressed meanwhile." if j.get("resume_owed") else "",
                                             "while it was stopping", stop_after_epoch=0, **by)
            elif not asked:
                self._stops.pop(jid, None)          # resumed, say: the request and its deadlines are void
            elif not same:
                self._stop_open(j, prev=r)          # another process is there now: a new request, with a full grace period
            else:
                self._stop_follow(j, r, act)

    def _stop_follow(self, j, r, act):
        """The next step of a stop request, when it is due: SIGTERM, SIGKILL, or its session is asked."""
        jid, user = j["id"], r.get("force_now")
        grace, tgrace = (0, STOP_TERM_GRACE_S) if user else (GUARD_GRACE_S, GUARD_TERM_GRACE_S)
        if r["stage"] == "asked":
            if not (act or user) or now() - r["asked_at"] < grace:
                return                      # give it time to save and exit
            if r["kind"] is None:
                self._stop_coop(j, r, None)
                return
            sent, what = self._signal_job(jid, r, signal.SIGTERM)
            if not sent:
                self._stop_coop(j, r, "still running %d s after being asked (not force-stopped: %s)" % (grace, what))
                return
            r.update(stage="term", at=now())
            if not user:
                self._guard_stopped_at = now()
            if system.STOPS_AT_ONCE and user:
                self.job_event(j, "Ended %s for '%s'" % (what, j["label"]))
            elif system.STOPS_AT_ONCE:
                self._guard_note(j, "ended '%s' (still running %d s after it was asked to stop)" % (j["label"], grace))
            elif user:
                self.job_event(j, "Sent SIGTERM to %s for '%s'; SIGKILL follows in %d s if still running" % (what, j["label"], tgrace))
            else:
                self._guard_note(j, "force-stopped '%s' (no response to the save request): sent SIGTERM to %s%s; "
                                    "SIGKILL follows if it is still running in %d s" % (
                                        j["label"], what, " (it had reported exiting, but its process stayed alive, e.g. a notebook kernel: "
                                        "this ends that process, the kernel)" if self._lingering(j) else "", tgrace))
        elif r["stage"] == "term" and now() - r["at"] >= tgrace:
            sent, what = self._signal_job(jid, r, signal.SIGKILL)
            if sent:
                r.update(stage="kill", at=now())
                self._guard_note(j, "force-stopped '%s' (no response to the save request): still running %d s "
                                    "after SIGTERM, sent SIGKILL to %s" % (j["label"], tgrace, what))
            else:
                self._stop_coop(j, r, "it is still running (not force-stopped: %s)" % what)
        elif r["stage"] == "kill" and now() - r["at"] >= GUARD_KILL_WAIT_S:
            self._stop_coop(j, r, "it is still running (not force-stopped: it is still there %d s after SIGKILL)" % GUARD_KILL_WAIT_S)
        elif r["stage"] == "coop" and not r.get("given_up") and self._nobody_there(j) and now() - r["asked_at"] >= COOP_QUIET_S:
            # From here on it doesn't count as running (_coop_running), so that the trip can end.
            r["given_up"] = True
            self.job_flag(j, "unconfirmed", "'%s' was asked to stop by the swap/RAM guard, but %s and nothing "
                                            "confirmed that it stopped; it may still be running" % (
                                                j["label"], "its session has gone quiet" if self.session(j["session_id"], must=False)
                                                else "it has no session that could be told"), cooldown=0)

    def _user_stop_over(self, j):
        """A job whose process has gone: was that the user's Stop? Then this completes it."""
        if not (self._stops.get(j["id"]) or {}).get("force_now") or j["reason"] != "user" or j["desired"] != "paused" or j["exited"]:
            return False
        self._stops.pop(j["id"])
        self._land_user_stop(j)
        return True

    def _land_user_stop(self, j):
        """A Stop of the user (also "Stop after next save") has ended the job's process: it is paused with its RAM and leases
        free, and Resume relaunches it from its last save. If nothing could be resumed (stop_is_final), it is finished
        ("stopped"). A Cancel requested meanwhile wins."""
        freed = "job stopped"
        if j["cancel_requested"]:
            f, note, freed = {"state": "finished", "end_reason": "cancelled"}, "'%s' cancelled", "job cancelled"
        elif self.stop_is_final(j):
            # (cancel_requested: every client, also an older one, knows by it that the job is over because somebody wanted that.
            # The reason was why it was held, not how it ended, unless the guard had ended it)
            f = dict(self._ended_before(j), state="finished", end_reason="stopped", cancel_requested=1, resume_owed=0,
                     reason="guard" if j["reason"] == "guard" and j["exited"] else None)
            note = "'%s' stopped (RAM freed): to repeat it, run the command again."
        else:
            f = {"state": "paused", "desired": "paused", "reason": "user", "paused_at": now()}
            note = "'%s' stopped (RAM freed): to repeat it, run the command again." if j["waiter_pid"] is not None and not ALLOW_RELAUNCH else \
                "'%s' stopped (RAM freed); Resume relaunches it from its last save."
        self._job_update(j, dict(ENDED, **f), note % j["label"], source="user", frees=freed)

    def _ask_to_stop(self, j, r, reason, words):
        """The coordinator can't stop the job: its session is asked to. -> the command's outbox id"""
        return self.outbox(j["session_id"], "command", {"kind": "stop_job", "job_id": j["id"], "label": j["label"], "reason": reason,
                                                        "stop_gen": r["gen"], "text": words, "at": now()})

    def _stop_coop(self, j, r, why):
        """Nothing (more) can be sent for this request: stop waiting on signals. Said once; the record stays (stage coop) so it
        is not said again. why=None: the job's process may not be signalled at all, so its session is asked to stop it."""
        r["stage"] = "coop"
        if self._target == j["id"]:
            self._target = None
        if r.get("force_now"):
            self._unfreeze_job(j["id"])         # (frozen, it could never do what its session asks of it)
            self.job_event(j, "Could not stop '%s' (%s); asked its session to stop it" % (j["label"], why or COOP_ONLY), "warn")
            if why is None:
                self._ask_to_stop(j, r, "user", "The user asked to stop '%s' and free its RAM, but the coordinator cannot signal it (%s). "
                                                "Please stop it yourself and report POST /jobs/%s/state {\"state\": \"paused\", \"exited\": true}."
                                  % (j["label"], COOP_ONLY, j["id"]))
        elif why is not None:
            self._guard_note(j, "could not stop '%s': %s" % (j["label"], why))
        else:
            self._guard_note(j, "can't force-stop '%s': %s; ask its session to stop it" % (j["label"], COOP_ONLY))
            self._ask_to_stop(j, r, "guard", "The swap/RAM guard asked '%s' to save and stop %d s ago and it is still running%s. The coordinator "
                                             "cannot force-stop it (%s). Please stop it yourself."
                              % (j["label"], GUARD_GRACE_S, " (%s)" % r["why"] if r.get("why") else "", COOP_ONLY))

    def _stop_tell(self, j, r, unconfirmed=False):
        """The job the guard just asked has no process on record: its session is told to stop it at once (not 45 s later).
        unconfirmed: the job had never reported, so request_pause marked it paused by itself; it still counts as running until
        the job or its session says otherwise (_coop_running)."""
        r.update(stage="coop", told=True, unconfirmed=bool(unconfirmed))
        r["cmd"] = self._ask_to_stop(j, r, "guard", "The swap/RAM guard needs the memory '%s' holds. The coordinator has no process on record for it "
                                                    "and cannot stop it. Please stop it now (save first if you can) and report "
                                                    "POST /jobs/%s/state {\"state\": \"paused\"}." % (j["label"], j["id"]))

    def _stops_revoke(self):
        """The trip is over. A request whose job has not had a SIGTERM yet is withdrawn: exit_after_save is cleared and, if the
        guard was all that held the job, it is set back to running."""
        for jid, r in list(self._stops.items()):
            if r["stage"] in ("term", "kill") or r.get("force_now"):    # (the user's Stop is not the guard's to withdraw)
                continue
            self._stops.pop(jid, None)
            j = self.job(jid, must=False)
            if j is None or j["state"] == "finished" or j["exited"] or not j["exit_after_save"] or \
                    int(j.get("stop_gen") or 0) != r["gen"] or self._gone(j):
                continue
            if r.get("told") and (self._delivered(r.get("cmd")) or (j["state"] == "paused" and j.get("reported"))):
                # Its session has been told to stop it (or has said that it did): it may be gone, and nothing can tell. (A
                # command that no heartbeat has fetched yet is withdrawn instead, see below and _superseded.)
                self._guard_note(j, "has enough memory again; '%s' stays paused (its session was told to stop it): "
                                    "Resume starts it again" % j["label"], level="info")
                continue
            if r["prev"]["desired"] != "paused" and j["reason"] == "guard":
                self._guard_note(j, "no longer needs '%s' to stop (memory recovered before it had stopped): "
                                    "it carries on" % j["label"], level="info")
                self.request_resume(jid, actor="memory recovered")
            else:
                kind, pid, started = self._authority(j)
                # (paused only after the guard had asked: a command that can't confirm it is held from here on)
                held = j["state"] == "pausing" and kind == "group" and not j.get("pid_self") and self._freeze_job(j, kind, pid, started)
                self._job_update(j, dict({"exit_after_save": 0}, **({"state": "paused", "paused_at": now()} if held else {})))
                self._guard_note(j, "no longer needs '%s' to exit (memory recovered); it stays paused (%s)"
                                 % (j["label"], self.reason_words(j["reason"])), level="info")

    def _delivered(self, outbox_id):
        o = self.db.one("SELECT delivered_at FROM outbox WHERE id=?", (outbox_id,)) if outbox_id else None
        return bool(o and o["delivered_at"])

    def _signal_job(self, jid, r, sig):
        """THE one place where the coordinator sends a signal. `r` is the stop request (see _stop_open).
        Everything is read and checked again right before the signal, and nothing is sent unless
        - the job is still asked to save and stop, by this very request (same generation),
        - the coordinator has authority over its process (_authority): a process group it started
          itself for the job, or the pid client.py reported about itself,
        - and that is exactly the process the request was made for (same pid, same creation time).
        A group gets the signal as a group, and what it has started in other groups gets it one by one (procs.group_others);
        client.py's own pid gets it alone, never its group. Never signalled: pid <= 1, the coordinator, its parent, its own
        process group. -> (sent, who was signalled / why not)"""
        j = self.job(jid, must=False)
        if j is None or j["backend"] != "mac" or j["state"] == "finished":
            return False, "it has stopped"
        if not (j["exit_after_save"] and j["desired"] == "paused") or int(j.get("stop_gen") or 0) != r["gen"]:
            return False, "it is no longer asked to stop"
        kind, pid, started = self._authority(j)
        if kind is None:
            return False, COOP_ONLY
        if (kind, pid, started) != (r["kind"], r["pid"], r["started"]):
            return False, "another process has taken the job over"
        if pid <= 1 or pid in (os.getpid(), os.getppid(), os.getpgrp()):
            return False, "that is the coordinator itself, its parent or its own process group"
        if started is None:
            return False, "no start time was recorded for its process, so it cannot be verified"
        self._throttle_release(jid)         # (a process stopped for the fan limit would not act on the signal)
        self._limit_release(jid)            # (nor one stopped for its own CPU limit)
        was_frozen = jid in self._frozen
        try:
            if kind == "group":
                g = self.groups.get(jid)
                if g is None or g["pgid"] != pid or (g["child"] is not None and g["child"].returncode is not None):
                    return False, "its process group is no longer tracked"
                # the leader is still alive (or our own unreaped child), or it has gone on our SIGTERM and others stay
                if proc_state(pid, started) == "alive" or self._known_members(g) or (
                        g["child"] is not None and psutil.Process(pid).status() == psutil.STATUS_ZOMBIE):
                    left = group_members(pid)
                    if left is None and system.NO_ACCESS:
                        return False, system.NO_ACCESS
                    if left and os.getpid() not in left:
                        others = group_others(pid)      # (before the first signal: with its parent a process's origin is gone)
                        if sig == signal.SIGTERM:
                            g["known"] = [(m, proc_started(m)) for m in left]
                        os.killpg(pid, sig)
                        for p, at in others:
                            if p > 1 and p not in (os.getpid(), os.getppid()) and proc_state(p, at) == "alive":
                                try:
                                    os.kill(p, sig)
                                except OSError:         # (it has just ended: the group has had its signal)
                                    pass
                        if sig == signal.SIGTERM and not system.WINDOWS:
                            # macOS: a member that is forked at that moment doesn't get it. When all the others have gone, only this
                            # says that it is the job's, and it gets the SIGKILL.
                            time.sleep(0.02)
                            g["known"] += [(m, proc_started(m)) for m in group_members(pid) or [] if m not in left]
                        if was_frozen and sig == signal.SIGTERM:
                            self._unfreeze_job(jid)     # SIGTERM then SIGCONT so the process runs its TERM handler
                        return True, "its process group"
                    return False, "its process group has no process left"
                return False, "pid %d is not the process the coordinator started" % pid
            if j["exited"] and not self._lingering(j):
                return False, "it has stopped"
            if not self._still(pid, started):
                return False, "pid %d now belongs to another process" % pid
            if system.refuse("save"):
                return False, system.refuse("save")
            os.kill(pid, sig)                       # only that process, never its group
            if was_frozen and sig == signal.SIGTERM:
                self._unfreeze_job(jid)             # SIGTERM then SIGCONT so the process runs its TERM handler
            return True, "its process"
        except (OSError, psutil.Error) as e:
            return False, "the signal failed: %s" % e
