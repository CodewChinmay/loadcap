"""`loadcap run` that gets a signal at one exact point of its way:  python -m chaos_run <point> <signal> run ... (tests/chaos.py)"""
import os
import sys

from loadcap import run_cmd, run_endings, run_guard, run_memory

# point: (where the function is, its name, does the signal come before or after it)
POINTS = {
    "job-before": (run_cmd.Run, "register", 0), "job-after": (run_cmd.Run, "register", 1),
    "lease-before": (run_cmd.Run, "open_lease", 0), "lease-after": (run_cmd.Run, "open_lease", 1),
    "claim-before": (run_cmd.Run, "last_look", 0), "claim-after": (run_cmd.Run, "last_look", 1),
    "start-before": (run_cmd.Run, "start", 0), "started": (run_memory.Limit, "popen", 1),
    "noted": (run_endings, "begun", 1), "guarded": (run_guard.Guard, "begin", 1),
    "told-before": (run_cmd.Run, "tell_start", 0), "told-after": (run_cmd.Run, "tell_start", 1),
    "end-before": (run_cmd.Run, "tell_end", 0), "end-between": (run_endings, "tell", 0), "end-after": (run_endings, "tell", 1),
    "tidy-after": (run_cmd.Run, "clean_up", 1)}


def arm(point, signum):
    owner, name, after = POINTS[point]
    real, sent = getattr(owner, name), []

    def hooked(*a, **kw):
        def send():
            if not sent:
                sent.append(1)
                os.kill(os.getpid(), signum)
        if not after:
            send()
        r = real(*a, **kw)
        if after:
            send()
        return r
    setattr(owner, name, hooked)


if __name__ == "__main__":
    arm(sys.argv[1], int(sys.argv[2]))
    sys.argv = ["loadcap"] + sys.argv[3:]
    from loadcap import cli
    cli.main()
