"""A test that hangs must fail with its own name and the stacks of all threads, not stand still until the job of the build is stopped after an hour.

Two ways, because one is not enough (the build of 28.11 and 30.11 stood an hour with no name, the log of the build is not available to us, only the ``::error`` marks of the step are):

* soft - ``time_limit(seconds)``: a signal of the clock (``SIGALRM``) in the main thread raises ``TestHang`` in the test (setup, call and teardown each get the limit). The stderr
  of pytest is captured and shows only at the end of the run, so at once one line ``::error title=pytest hang::<nodeid> ran longer than <N> s`` goes to the REAL terminal
  (``REAL_OUT``, set in ``pytest_configure`` from the terminal writer; fallback ``sys.__stdout__``) and is flushed. The handler of a signal runs only between two
  instructions of Python: if the main thread stands inside C (a query of psycopg2, a read of a socket), it never runs.
* hard - one watchdog thread (a daemon, one per process): if a phase has not ended after ``limit + GRACE`` (60 s), the soft way did not answer. The watchdog writes
  ``::error title=pytest hang (hard stop)::<nodeid> ...`` and the stacks of all threads to the real terminal, flushes, and ``os._exit(70)``: the build fails fast with the name.
  It works also where the signal is not available (not the main thread). It is taken off in ``finally`` of the phase, a phase that ended never gets a false stop.

The default limit is ``DEFAULT_LIMIT`` (no honest test of this suite runs longer; the longest, a property test, is minutes); a file or a test sets its own, tighter one with
``@pytest.mark.time_limit(n)`` / ``pytestmark = pytest.mark.time_limit(n)``.
  finish is an error with the name of the lock, not a silence).
(Copy of auth-service-rp/tests/hang_guard.py without the Postgres lock-timeout helper: exam has no use for it yet.)
No signal where there is none (Windows) or outside the main thread: then only the hard way works."""
from __future__ import annotations

import contextlib
import faulthandler
import itertools
import os
import signal
import sys
import threading
import time

DEFAULT_LIMIT = 1200
GRACE = 60                       # seconds after the limit before the hard stop
HARD_STOP_CODE = 70
REAL_OUT = None                  # the real terminal, set by conftest (pytest_configure); None -> sys.__stdout__


class TestHang(Exception):
    __test__ = False


def limit_for(item) -> float:
    marker = item.get_closest_marker("time_limit")
    return float(marker.args[0]) if marker and marker.args else float(DEFAULT_LIMIT)


def _real_out(out=None):
    return out or REAL_OUT or sys.__stdout__ or sys.__stderr__


def _write_line(out, text: str) -> None:
    try:
        out.write(text + "\n")
        out.flush()
    except Exception:  # a broken terminal must not hide the failure itself
        pass


class _Watchdog:
    """One daemon thread per process; phases register a deadline and take it off in ``finally``."""

    def __init__(self):
        self._cond = threading.Condition()
        self._phases = {}
        self._ids = itertools.count()
        self._thread = None

    def add(self, seconds, grace, what, out) -> int:
        with self._cond:
            token = next(self._ids)
            self._phases[token] = (time.monotonic() + seconds + grace, what, seconds, out)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="hang-watchdog", daemon=True)
                self._thread.start()
            self._cond.notify_all()
            return token

    def remove(self, token) -> None:
        with self._cond:
            self._phases.pop(token, None)
            self._cond.notify_all()

    def _run(self):
        with self._cond:
            while True:
                now = time.monotonic()
                due = [p for p in self._phases.values() if p[0] <= now]
                if due:
                    _, what, seconds, out = due[0]
                    self._hard_stop(what, seconds, out)       # does not return (os._exit)
                wait = min((p[0] for p in self._phases.values()), default=None)
                self._cond.wait(None if wait is None else max(wait - now, 0.001))

    @staticmethod
    def _hard_stop(what, seconds, out):
        target = _real_out(out)
        _write_line(target, f"::error title=pytest hang (hard stop)::{what} ran longer than {seconds:g} s, the main thread did not answer the signal")
        try:
            faulthandler.dump_traceback(file=target, all_threads=True)
            target.flush()
        except Exception:
            pass
        os._exit(HARD_STOP_CODE)


_watchdog = _Watchdog()


@contextlib.contextmanager
def time_limit(seconds: float, what: str, grace: float = None, out=None):
    if seconds <= 0:
        yield
        return
    grace = GRACE if grace is None else grace
    token = _watchdog.add(seconds, grace, what, out)
    usable = hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread()
    previous = None
    if usable:
        def on_alarm(signum, frame):
            _write_line(_real_out(out), f"::error title=pytest hang::{what} ran longer than {seconds:g} s")
            sys.stderr.write(f"\n=== HANG: {what} ran longer than {seconds:g} s; stacks of all threads ===\n")
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            raise TestHang(f"{what} ran longer than {seconds:g} s (a hang is a failure with a name)")

        previous = signal.signal(signal.SIGALRM, on_alarm)
        signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        if usable:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        _watchdog.remove(token)
