"""Run-time of the print renderer (READY-1 R1-A, part E): where node/Chromium live, how many may run and what we know about them.

* ONE permanent ``HOME`` per container (E1).  Without a writable ``HOME`` Chromium 156 exits with code 133 (crashpad wants a database
  directory) and every formula of a print goes to the fallback renderer; a ``HOME`` per document would rebuild the font cache every time.
* ONE browser per container (E3): a ``flock`` on a file in that ``HOME`` - the two uvicorn workers and every thread of them share it.  The file is
  opened again for every taking (``flock`` belongs to the open file description, so two threads of one process exclude each other too).
* A child runs in its own process group with ``nice`` 10 (E2): on a timeout or an error the whole group is killed, so no browser, crashpad
  handler or node is left behind, and printing does not take the processor from exams and payments.  ``nice`` is a command prefix, not
  ``preexec_fn`` (a fork with threads around can deadlock).
* What the operator can see (E6): the fallback events of the last hour (shared by the two processes - a file under a lock), the result of the
  start-up probe and the versions - ``/health`` shows them, the service never stops serving because of them.

The switches (E7) are environment variables read at the moment of use; the default is the new behaviour:
``PRINT_PDF_CACHE`` (0 = no cache), ``PRINT_ONE_BROWSER`` (0 = no lock), ``PRINT_KATEX_BATCH`` (formulas per browser start),
``PRINT_KATEX_SCALE`` (device scale factor of the raster), ``EXAM_PRINT_HOME`` (the directory), ``PRINT_STARTUP_PROBE`` (0 = no probe).
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

from src.core import business_clock

log = logging.getLogger(__name__)

# Version of what the renderer draws.  It is part of the key of a cached PDF: change it with any change of the layout, the fonts or the formulas.
RENDER_REV = "r4-katex-tall-rows"

DEFAULT_KATEX_BATCH = 6
DEFAULT_KATEX_SCALE = 3
LOCK_WAIT_SECONDS = 25.0     # how long a document waits for the browser before the person is told «busy» (503, Retry-After 5)
LOCK_POLL_SECONDS = 0.1
CHILD_NICE = 10
STDERR_KEPT = 300
_EVENTS_FILE = "fallback-events"
_PROBE_FILE = "probe.json"
_PRUNE_ABOVE_BYTES = 8192


class PrintBusy(Exception):
    """Another document holds the browser and the waiting time is over: the caller answers 503 + Retry-After."""


def _flag(name: str, default: bool = True) -> bool:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _number(name: str, default, low, high, kind=int):
    try:
        value = kind(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return min(max(value, low), high)


def cache_enabled() -> bool:
    return _flag("PRINT_PDF_CACHE")


def one_browser_enabled() -> bool:
    return _flag("PRINT_ONE_BROWSER")


def startup_probe_enabled() -> bool:
    return _flag("PRINT_STARTUP_PROBE")


def katex_batch_size() -> int:
    return _number("PRINT_KATEX_BATCH", DEFAULT_KATEX_BATCH, 1, 64)


def katex_scale() -> int:
    return _number("PRINT_KATEX_SCALE", DEFAULT_KATEX_SCALE, 1, 4)


# ── E1: the permanent HOME ───────────────────────────────────────────────────────────────────────────────────────────────────

_home_memo: dict[str, Path] = {}


def print_home() -> Path:
    """The directory of this container for node/Chromium (``HOME``, ``XDG_*``, the lock, the counters); created on first use, mode 0700, ours."""
    wanted = os.environ.get("EXAM_PRINT_HOME") or os.path.join(tempfile.gettempdir(), f"exam-print-home-{os.getuid()}")
    known = _home_memo.get(wanted)
    if known is not None and known.is_dir():
        return known
    path = Path(wanted)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    for sub in (".config", ".cache"):
        (path / sub).mkdir(mode=0o700, exist_ok=True)
    if path.stat().st_uid != os.getuid() or not os.access(path, os.W_OK | os.X_OK):
        # somebody else's directory under that name: take a private one instead of a HOME we cannot write to
        path = Path(tempfile.mkdtemp(prefix="exam-print-home-"))
        for sub in (".config", ".cache"):
            (path / sub).mkdir(mode=0o700, exist_ok=True)
        log.warning("the print home %s is not ours: using %s", wanted, path)
    _home_memo[wanted] = path
    return path


def home_environment() -> dict[str, str]:
    """The VALUES of the home variables for a child process (the set of keys stays the one of ``_CHILD_ENV_KEYS``)."""
    home = print_home()
    return {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache")}


# ── E3: one browser per container ────────────────────────────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def browser_lock(wait_seconds: float | None = None) -> Iterator[None]:
    """Hold the container's only browser for a whole document.  ``PrintBusy`` when it stays taken longer than ``wait_seconds`` (default 25 s).

    The lock is released on EVERY way out (an error, a timeout, the caller's exception) and by the kernel when the process dies."""
    if not one_browser_enabled():
        yield
        return
    wait = LOCK_WAIT_SECONDS if wait_seconds is None else wait_seconds
    fd = os.open(print_home() / "browser.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        give_up_at = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up_at:
                    raise PrintBusy("the print browser of this container is busy") from None
                time.sleep(LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ── E2: a child in its own group, with a low priority ────────────────────────────────────────────────────────────────────────

def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_child(cmd, *, input=None, text=False, timeout, env, check=True) -> subprocess.CompletedProcess:
    """``subprocess.run`` for node/Chromium: own process group, ``nice`` 10, the whole group killed on a timeout, an error and at the end
    (a crashpad handler or a renderer that outlived the browser must not outlive the document either).

    Output goes to temporary FILES, not pipes: a straggler that inherited a pipe would keep ``communicate`` waiting for an end of file that
    only comes with its own death."""
    argv = [str(part) for part in cmd]
    nice = shutil.which("nice")
    if nice:
        argv = [nice, "-n", str(CHILD_NICE), *argv]
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as stdin:
        if input is not None:
            stdin.write(input.encode("utf-8") if isinstance(input, str) else input)
            stdin.flush()
            stdin.seek(0)
        proc = subprocess.Popen(
            argv, stdin=stdin if input is not None else subprocess.DEVNULL, stdout=out, stderr=err, env=env, start_new_session=True,
        )
        try:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_group(proc.pid)
                with contextlib.suppress(Exception):
                    proc.wait(timeout=5)
                raise subprocess.TimeoutExpired(list(cmd), timeout) from None
            except BaseException:
                _kill_group(proc.pid)
                with contextlib.suppress(Exception):
                    proc.wait(timeout=5)
                raise
        finally:
            _kill_group(proc.pid)   # stragglers of a process that exited by itself
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(), err.read()
    if text:
        stdout, stderr = stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, list(cmd), output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(list(cmd), proc.returncode, stdout, stderr)


def describe_failure(exc: BaseException) -> str:
    """One line for the log: the exit code and the first 300 characters of stderr (E6a)."""
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = exc.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        tail = " ".join((stderr or "").split())[:STDERR_KEPT]
        program = os.path.basename(str(exc.cmd[0])) if exc.cmd else "?"
        return f"{program} exit code {exc.returncode}: {tail}"
    if isinstance(exc, subprocess.TimeoutExpired):
        program = os.path.basename(str(exc.cmd[0])) if exc.cmd else "?"
        return f"{program} timed out after {exc.timeout} s"
    return f"{type(exc).__name__}: {str(exc)[:STDERR_KEPT]}"


# ── E6: what the operator sees ───────────────────────────────────────────────────────────────────────────────────────────────

def _now_epoch() -> float:
    return business_clock.utc_now_aware().timestamp()


@contextlib.contextmanager
def _events_file() -> Iterator[Any]:
    """The counter file, exclusively locked (the two workers are separate processes)."""
    fd = os.open(print_home() / _EVENTS_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield fd
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_events(fd: int) -> list[float]:
    os.lseek(fd, 0, os.SEEK_SET)
    raw = b""
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        raw += chunk
    stamps = []
    for token in raw.decode("ascii", "ignore").split():
        try:
            stamps.append(float(token))
        except ValueError:
            continue
    return stamps


def note_fallback_event() -> None:
    """One document used the fallback renderer for a passing reason (the browser failed, timed out or ran out of budget)."""
    try:
        now = _now_epoch()
        with _events_file() as fd:
            size = os.fstat(fd).st_size
            if size > _PRUNE_ABOVE_BYTES:
                keep = [s for s in _read_events(fd) if now - s < 3600]
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.write(fd, "".join(f"{s:.0f}\n" for s in keep).encode("ascii"))
            os.lseek(fd, 0, os.SEEK_END)
            os.write(fd, f"{now:.0f}\n".encode("ascii"))
    except OSError:
        log.exception("cannot record a print fallback event")


def fallback_last_hour() -> int:
    try:
        now = _now_epoch()
        with _events_file() as fd:
            return sum(1 for s in _read_events(fd) if now - s < 3600)
    except OSError:
        return 0


def write_probe_result(ok: bool, detail: str, chromium: str = "") -> None:
    try:
        path = print_home() / _PROBE_FILE
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps({"ok": bool(ok), "at": _now_epoch(), "detail": detail[:STDERR_KEPT], "chromium": chromium[:80]}), encoding="utf-8"
        )
        os.replace(temporary, path)
    except OSError:
        log.exception("cannot record the print probe result")


def note_real_print_ok() -> None:
    """A document was really drawn through Chromium without a passing failure: a failed start-up probe no longer holds ``degraded`` (E-4).

    The probe file is rewritten only when it says «failed» (the usual document does one cheap read); the Chromium version it names stays."""
    try:
        probe = read_probe_result()
        if probe is not None and not probe.get("ok", False):
            write_probe_result(True, "recovered: a document was printed through Chromium", str(probe.get("chromium") or ""))
            log.info("print renderer: a real document was printed - the failed start-up probe no longer counts")
    except Exception:  # noqa: BLE001 - a health note must never fail a print
        log.exception("cannot clear the failed print probe")


def read_probe_result() -> dict[str, Any] | None:
    try:
        return json.loads((print_home() / _PROBE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def renderer_health() -> dict[str, Any]:
    """The print fields of ``/health``: ``print_renderer`` is ``degraded`` after a failed start-up probe or a fallback of the last hour."""
    probe = read_probe_result()
    events = fallback_last_hour()
    degraded = events > 0 or (probe is not None and not probe.get("ok", False))
    return {
        "print_renderer": "degraded" if degraded else "ok",
        "print_fallback_last_hour": events,
        "print_chromium": (probe or {}).get("chromium") or "unknown",
    }


def chromium_version() -> str:
    program = shutil.which("chromium") or shutil.which("chromium-browser")
    if not program:
        return "not installed"
    try:
        out = subprocess.run([program, "--version"], capture_output=True, text=True, timeout=10, env={"PATH": os.environ.get("PATH", ""), **home_environment()})
        return out.stdout.strip() or out.stderr.strip()[:STDERR_KEPT]
    except Exception as exc:  # noqa: BLE001 - a version line must never stop the service
        return f"unknown ({type(exc).__name__})"
