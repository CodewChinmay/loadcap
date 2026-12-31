"""subprocess for the tests on Windows: a command and everything that it starts end together at a timeout.

subprocess.run(timeout=...) kills only the command itself there, and then waits without end for the pipes that a process
further down still holds: one test that hangs would take the whole run with it."""
import ctypes
import os
import subprocess
import sys

import psutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from loadcap import windows  # noqa: E402


class Tree(subprocess.Popen):
    """A Popen in a job object of its own, which also knows the processes that have lost their parent (Git Bash leaves such).
    Nothing can leave the job, so a coordinator that is to go on in the background isn't started this way."""

    def __init__(self, args, creationflags=0, **kw):
        super().__init__(args, creationflags=creationflags | windows._CREATE_SUSPENDED, **kw)
        self._job = windows._CreateJob(None, None)
        try:
            if not self._job or not windows._AssignProcess(self._job, int(self._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            psutil.Process(self.pid).resume()
        except BaseException:
            self.kill()
            raise

    def end(self):
        """End what is left of it. -> (stdout, stderr) up to now"""
        if self._job:
            windows._TerminateJob(self._job, 1)
            windows._CloseHandle(self._job)
            self._job = None
        return self.communicate(timeout=20)


def run(args, timeout, input=None, check=False, **kw):
    """subprocess.run() with a timeout that always works."""
    if input is not None:
        kw["stdin"] = subprocess.PIPE
    p = Tree(args, **kw)
    try:
        out, err = p.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired:
        out, err = p.end()
        raise subprocess.TimeoutExpired(args, timeout, out, err)
    except BaseException:
        p.end()
        raise
    windows._CloseHandle(p._job)
    done = subprocess.CompletedProcess(args, p.returncode, out, err)
    if check:
        done.check_returncode()
    return done
