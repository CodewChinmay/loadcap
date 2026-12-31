"""Running jobs that nobody waits for any more. Only said, never acted on: a job can be meant to go on alone.

RUN: its `loadcap run` has verifiably ended while the command goes on: it was killed after nohup (otherwise its command ends with it,
run_guard.py). Nobody gets the exit code, so nobody waits.

AGENT: the `loadcap run` is still there, but the coding agent that started it has ended. Agents start their commands in sessions
of their own, so killing one often leaves the shell and the `loadcap run`. It is only said when, while the agent lived, nothing
but shells and the like stood between the two, and they still do: a command sent to the background (`loadcap run ... &`) loses its
shell. Also not after nohup or setsid, and not in a terminal, where somebody may look on. An agent that ends by itself and leaves a
command to its background tool looks the same as one that was killed, so the words (run_wait.unwaited) claim no more than is known.

Anything else is nobody's business here: no agent (cron, launchd, CI, a closed terminal), or something that can't be read. On Windows
the first kind doesn't exist, because the command ends with its `loadcap run` (windows.py), and the second is not looked for: there a
process keeps the number of a parent that has ended.

It is looked at in check_jobs, every 6 seconds; GET /state only reads the answer."""
import re

from .. import leftover_kinds, process_id, run_wait, system
from ..process_id import is_gone as waiter_gone
from .procs import PROC_ERRORS

ALONE_ON_PURPOSE = re.compile(r"(?<![\w-])(?:nohup|setsid|disown|daemonize)(?![\w-])")


def started_by(pid):
    """-> (the agents above process `pid`, the shells between it and the nearest one), each as [(pid, birth)], or None: no agent
    started it, it may be meant to go on without one, or that can't be told."""
    import psutil
    if system.WINDOWS:
        return None
    agents, between = [], []
    try:
        if process_id.terminal(psutil.Process(pid)):
            return None
        for a in process_id.ancestors(pid):
            p, who = psutil.Process(a), (a, process_id.birth(a))
            argv = p.cmdline()
            if who[1] is None:
                return None
            if leftover_kinds.agent(argv):
                agents.append(who)
            elif not agents:
                if not leftover_kinds.is_wrapper(argv) or ALONE_ON_PURPOSE.search(" ".join(argv)):
                    return None
                between.append(who)
    except PROC_ERRORS:
        return None
    return (agents, between) if agents else None


class UnwaitedMixin(object):        # self.unwaited: {job id: run_wait.RUN or AGENT}
    def unwaited_tick(self):
        found, starters = {}, {}
        # (in these words: only state != 'finished' goes through the index of open jobs, not the whole history)
        for j in self.db.q("SELECT * FROM jobs WHERE waiter_pid IS NOT NULL AND pid IS NOT NULL AND state != 'finished' AND "
                           "state != 'needs_relaunch' AND COALESCE(exited,0)=0 AND COALESCE(relaunch_wait,0)=0"):
            jid = j["id"]
            # (a training that reports by itself is followed on the dashboard; a direct run has words of its own)
            if not self.plain_run(j) or self.runs_directly(j):
                continue
            if waiter_gone(j["waiter_pid"], j["waiter_birth"]):
                found[jid] = run_wait.RUN
                continue
            by = starters[jid] = self._starters[jid] if jid in self._starters else started_by(j["waiter_pid"])
            if by and all(waiter_gone(*a) for a in by[0]) and not any(waiter_gone(*b) for b in by[1]):
                found[jid] = run_wait.AGENT
        self._starters = starters
        # (at two looks in a row: a `loadcap run` that has just ended says a moment later how)
        said = {jid: how for jid, how in found.items() if self._unwaited_seen.get(jid) == how}
        self._unwaited_seen = found
        if said != self.unwaited:
            self.unwaited = said
            self.changed()
