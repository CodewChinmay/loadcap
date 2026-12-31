"""Sleep and wake: checkpoint and pause Mac jobs before sleep, resume what sleep paused."""
import time

from .. import system
from .config import LOCAL, MACHINE, THE_MACHINE
from .procs import now
from .snapshot import _PUB_J

CLOCK_GAP_S = 20


class SleepMixin(object):
    # ------------------------------------------------------------------ sleep / wake
    def on_sleep(self):
        self.heat_release_all("%s is going to sleep" % THE_MACHINE)     # nothing sleeps stopped, and jobs save at full speed
        if not self.mac_awake:
            return []
        self.mac_awake = False
        self.drains_ok = 0
        self._asleep_mono = time.monotonic()
        waiting = []
        for j in self.active_jobs(cloud=False):
            if j["state"] in ("running", "resuming"):
                self.request_pause(j["id"], "sleep")
                waiting.append(j["id"])
        if self.settings()["pause_cloud_on_sleep"]:
            for j in self.active_jobs(cloud=True):
                if j["state"] in ("running", "resuming"):
                    self.request_pause(j["id"], "sleep")
        for j in self.active_jobs(cloud=True):
            if j["needs_mac"] or self.settings()["pause_cloud_on_sleep"]:
                self.relay_dirty.add(j["id"])
        # (the line that may be published counts publishable jobs only; the total goes into a private line)
        shown = len(self._publishable(waiting))
        self.event("%s is going to sleep: paused %d %sjob(s)" % (MACHINE, shown, LOCAL))
        if shown != len(waiting):
            self.event("%s is going to sleep: paused %d %sjob(s) in all, %d of them private"
                       % (MACHINE, len(waiting), LOCAL, len(waiting) - shown),
                       private=True)
        return waiting

    def _publishable(self, job_ids):
        """Those of the jobs that the public snapshot would show (not private themselves or through
        their session or tab, see _PUB_J)."""
        pub = {r["id"] for r in self.db.q(_PUB_J)}
        return [i for i in job_ids if i in pub]

    def finish_sleep(self, waiting):
        for jid in waiting:
            j = self.job(jid, must=False)
            if j and j["state"] == "pausing":
                self._job_update(j, {"state": "paused", "paused_at": now()},
                                 "'%s' marked paused for sleep (it had not confirmed its checkpoint yet)" % j["label"])

    def check_awake(self):
        """Self-heal for a missed wake notification. Called from the 2 s loop: the monotonic clock
        stands still while the Mac sleeps, so 60 s of it with mac_awake still false means the Mac has
        been up and running that long (or never went to sleep after all). Run the wake path."""
        if not self.mac_awake and time.monotonic() - self._asleep_mono > 60:
            self.on_wake("no wake notification, but %s has been awake for a minute" % THE_MACHINE)

    def clock_tick(self, wall, mono):
        """Every round of the 2 s loop: has the computer slept since the last one, or was its clock set?
        macOS and Linux: the monotonic clock stops during sleep; the wall clock does not. Windows: neither stops, but
        a round comes every 2 s, so one that is this late has slept."""
        last_wall, last_mono = self._clocks or (wall, mono)
        self._clocks = wall, mono
        gap = (wall - last_wall) - (0 if system.WINDOWS else mono - last_mono)
        if abs(gap) <= CLOCK_GAP_S:
            return
        if self.mac_awake:
            self.on_wake("clock gap of %ds" % (wall - last_wall))
        else:
            # The sleep watcher paused the jobs, and it also says when they may go on. A Mac with its lid closed gets up for
            # some seconds many times a night, and nobody is told: the jobs stay paused then. (If it stays up: check_awake)
            self._timers_again()
            self._asleep_mono = mono

    def on_wake(self, why="wake"):
        self._timers_again()
        was_asleep = not self.mac_awake
        self.mac_awake = True
        woken = []
        for j in self.db.q("SELECT id FROM jobs WHERE state IN ('paused','pausing') AND reason='sleep'"):
            self.request_resume(j["id"], actor="%s woke up" % MACHINE)
            woken.append(j["id"])
        n = len(woken)
        for j in self.active_jobs(cloud=True):
            self.relay_dirty.add(j["id"])
        if was_asleep or n:
            shown = len(self._publishable(woken))
            self.event("%s woke up (%s): resumed %d sleep-paused job(s); user-paused jobs stay paused" % (MACHINE, why, shown))
            if shown != n:
                self.event("%s woke up (%s): resumed %d sleep-paused job(s) in all, %d of them private" % (MACHINE, why, n, n - shown),
                           private=True)
        self.changed()
        return n

    def _timers_again(self):
        """What is measured by the wall clock starts anew: the computer slept meanwhile, or its clock was set."""
        self.last_wake_at = now()
        self.db.kv_set("last_wake_at", self.last_wake_at)
        self.drains_ok = 0              # what the cloud jobs sent meanwhile has yet to be fetched
        self.situation.forget()         # (before any job is let go: battery or mains, somebody there or not)
        self.fans = None                # a reading from before the sleep says nothing now; the fan limit's clocks start again
        self._heat.update(above=None, below=None, atlimit=None, nodata=None, suspended=False, stepped=now(), paused_at=now(),
                          resumed=now())
        if (self.guard.get("last_action_at") or 0) > now():
            self.guard["last_action_at"] = now()
        self._guard_stopped_at = min(self._guard_stopped_at, now())
        # a job the guard is waiting for (or force-stopping) had no time to react while the Mac slept:
        # its waits, which are wall-clock times, start again
        for r in self._stops.values():
            r["asked_at"] = now()
            if r["at"] is not None:
                r["at"] = now()
        self._guess_first.clear()       # (nothing could end while the computer slept: the patience of a guessed size starts anew)
