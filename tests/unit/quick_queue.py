"""Run the same queue checks more often in isolated subprocesses."""
from instance import Instance


class FrequentChecks(Instance):
    # Keep the real event loop and the two consecutive checks for a dead waiter.
    # Only the app's sampling delay changes, not uvicorn's or the command's clock.
    server_args = ["-c", """
import asyncio
from loadcap import app, server

class ShortTicks:
    def __getattr__(self, name):
        return getattr(asyncio, name)

    def sleep(self, delay):
        return asyncio.sleep(0.1 if delay in (1, 2) else delay)

app.asyncio = ShortTicks()
server.main()
""", "-m", "loadcap.server"]       # (unused: by these words loadcap knows its coordinator from other programs)


# A waiting command checks its lease every two seconds by default, every half second when it is next.
QUICK_RUN = """
from loadcap import cli, run_max_wait, run_retry
nap = run_max_wait.Limit.nap
run_max_wait.Limit.nap = lambda self, lease=None: min(0.1, nap(self, lease))
run_retry.PAUSE_S = 0.1
cli.main()
"""
