"""The coordinator's log never needs more than about 10 MB: coordinator.log and the older coordinator.log.1.

launchd, systemd or `loadcap start` open the file and hand it over as stdout and stderr. A renamed file would go on growing
under its new name, so the text is copied to the older file and the open one is emptied.
"""
import atexit
import logging
import os
import shutil
import sys
import threading
import time
import traceback

from . import service

MAX_BYTES = 5000000         # of each of the two files
AGAIN_S = 60.0              # an error that keeps coming is counted, and the count is written this often
KINDS = 50                  # different errors that are counted at the same time

_lock = threading.Lock()    # nobody writes between the copy and the emptying
_trims = 0


def trim():
    """Move a log that got too long to the older file. Only the coordinator's own: with `loadcap serve 2> my.log` or in a
    terminal, stderr is something else, which stays as it is. -> was it moved?"""
    global _trims
    try:
        size, path = os.fstat(2).st_size, service.log_path()
        if size <= MAX_BYTES:
            return False
        ours = [fd for fd in (1, 2) if _is(fd, path)]
        if 2 not in ours:
            return False
        try:
            if os.path.lexists(path + ".1"):
                os.unlink(path + ".1")
            with open(path, "rb") as log, open(path + ".1", "xb") as older:     # (a new file: never written through a link)
                if size > MAX_BYTES + 1000000:      # (from a version without a limit: its newest part)
                    log.seek(size - MAX_BYTES)
                    log.readline()
                shutil.copyfileobj(log, older)
            shutil.copymode(path, path + ".1")
        except OSError:
            pass                                    # (a full disk: the limit counts more than the old lines)
        os.ftruncate(2, 0)
        for fd in ours:                             # on Windows the file isn't open for appending: it would go on at the old place
            os.lseek(fd, 0, os.SEEK_END)
    except (OSError, ValueError):
        return False
    _trims += 1
    return True


def _is(fd, path):
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except OSError:
        return False


class Handler(logging.StreamHandler):
    """Writes to stderr. The same traceback again is counted instead, until the log starts anew."""

    def __init__(self, stream=None):
        super().__init__(stream)
        self._seen = {}             # (logger, message, traceback) -> [times since the last line, a record for that line, when]
        self._at_trim = _trims

    def emit(self, record):
        with _lock:
            try:
                self._emit(record)
                if trim():
                    self._anew()
            except Exception:
                self.handleError(record)

    def close(self):
        with _lock:
            self._anew()
        super().close()

    def _emit(self, record):
        if self._at_trim != _trims:     # (the other handler did it)
            self._anew()
        now, key = time.monotonic(), None
        if record.exc_info and record.exc_info[0]:
            key = (record.name, record.getMessage(), "".join(traceback.format_exception(*record.exc_info)))
        if key in self._seen:
            self._seen[key][0] += 1
        else:
            super().emit(record)
            if key:
                if len(self._seen) >= KINDS:
                    self._tell(self._seen.pop(next(iter(self._seen))))
                self._seen[key] = [0, self._short(record), now]
        for entry in self._seen.values():
            if now - entry[2] >= AGAIN_S:
                self._tell(entry)

    def _anew(self):
        """The traceback isn't in this file any more: it is written in full when it comes again."""
        self._at_trim = _trims
        for entry in self._seen.values():
            self._tell(entry)
        self._seen.clear()

    @staticmethod
    def _short(record):
        """What the later line needs of a record. (The record itself would keep everything in the failed call alive.)"""
        error = "".join(traceback.format_exception_only(*record.exc_info[:2])).strip().split("\n")[-1]
        return {"name": record.name, "levelno": record.levelno, "levelname": record.levelname,
                "msg": "%s: same error %%d more time%%s (%s)" % tuple(
                    s.replace("%", "%%") for s in (record.getMessage(), error[:300]))}

    def _tell(self, entry):
        times, short, _ = entry
        if times:
            entry[0], entry[2] = 0, time.monotonic()
            super().emit(logging.makeLogRecord(dict(short, args=(times, "" if times == 1 else "s"))))


def setup():
    """Before anything else in the coordinator's process."""
    trim()          # (also here: one that fails at its start and is started again every 10 s never gets further)
    handler = Handler(sys.stderr)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=[handler])
    atexit.register(handler.close)      # (the last count, if it exits by itself; uvicorn makes Python forget this handler)


def for_uvicorn():
    """uvicorn's own logging, whose errors in requests can repeat as well, through the same handler."""
    from uvicorn.config import LOGGING_CONFIG as usual
    default = {"class": "loadcap.coordinator_log.Handler", "formatter": "default", "stream": "ext://sys.stderr"}
    return dict(usual, handlers=dict(usual["handlers"], default=default))
