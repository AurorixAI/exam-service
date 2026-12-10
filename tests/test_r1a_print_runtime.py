"""READY-1 R1-A part E: the print renderer's home, its one browser, its process group, its cache and its alarm.

Why (the facts of 10.12): Chromium 156 exits with code 133 without a writable HOME, so every formula of a print went to the fallback renderer
and a minute went on failing launches; six prints at once took ~3 cores and ~700 MB.  What these tests keep true:

  (1) node/Chromium get ONE permanent writable HOME / XDG_* per container, the set of keys is the old one;
  (2) a hung child takes its whole process group with it, with a low priority; nothing is left behind;
  (3) one browser per container ACROSS processes; waiting > the limit is a 503 + Retry-After 5; a document's 60 s start after the lock;
  (4) the PDF cache: a repeat is not drawn, the key is snapshot + kind + variant + render version, two equal requests leave one row, a document the
      browser failed on is not stored, every access check comes before the cache;
  (5) a crashing Chromium (exit 133): ONE error per document, /health stays 200 with ``degraded``, the counter is shared by the processes;
  (6) the start-up probe takes the same lock and is the real thing (the real run in the image: scripts/print_renderer_probe.sh);
  (7) the switches are environment variables.
Real child processes and threads are used where the point is a process or a lock; every test has its own time limit (LESSONS 210/211)."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from src.api import router as router_module
from src.domain import print_cache, print_pdf, print_runtime
from src.domain.print_package import snapshot_sha256
from src.models.exam_models import ExamPrintPackage, ExamPrintPdf
from tests.conftest import TEST_ORG_ID, TEST_USER_ID, make_actor, make_exam_in_db
from tests.test_print_pdf import _print_snapshot
from tests.test_wcb_ex15_print_katex import Fake

pytestmark = pytest.mark.time_limit(60)

ROOT = Path(print_pdf.__file__).resolve().parents[2]
API = "/api/v1"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private print home for the test (the module remembers directories: forget them)."""
    path = tmp_path / "print-home"
    monkeypatch.setenv("EXAM_PRINT_HOME", str(path))
    monkeypatch.setattr(print_runtime, "_home_memo", {})
    return path


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _wait_dead(pid: int, seconds: float = 5.0) -> bool:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


# ── (1) HOME ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_children_get_one_permanent_writable_home(home, monkeypatch):
    monkeypatch.setenv("HOME", "/nonexistent")            # what the service user has: Chromium 156 dies with 133 on it
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    first = print_pdf._child_process_env()
    second = print_pdf._child_process_env()
    assert first["HOME"] == second["HOME"] == str(home) != "/nonexistent"       # permanent: the font cache survives from document to document
    assert first["XDG_CONFIG_HOME"].startswith(first["HOME"]) and first["XDG_CACHE_HOME"].startswith(first["HOME"])
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        probe = Path(first[name]) / "write-test"
        probe.write_text("x")                                                    # writable by the user of the service
        probe.unlink()
    assert (home.stat().st_mode & 0o777) == 0o700                                # private: nobody else's profile or lock
    assert set(first) <= set(print_pdf._CHILD_ENV_KEYS)                          # the set of keys is the old one: no secrets travel with it
    assert not set(first) & {"DATABASE_URL", "GEMINI_API_KEY", "INTERNAL_SERVICE_TOKEN", "REDIS_URL"}


def test_both_launches_use_the_same_environment_function(home, monkeypatch):
    """node (through ``environment``) and Chromium (directly) must both see the print home: the two launch sites of the old code."""
    seen = []

    def spy(cmd, **kwargs):
        seen.append((os.path.basename(str(cmd[0])), kwargs["env"]["HOME"]))
        if str(cmd[0]).endswith("node"):
            return types.SimpleNamespace(stdout="<!doctype html><!--failed:-->")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(print_pdf.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(print_pdf.Path, "is_file", lambda self: True)
    monkeypatch.setattr(print_runtime, "run_child", spy)
    print_pdf._render_katex_artifacts([("x^2", 12.0, "#000000")])
    assert [name for name, _ in seen] == ["node", "chromium"] and {h for _, h in seen} == {str(home)}


# ── (2) the group and the priority ────────────────────────────────────────────────────────────────────────────────────────

def test_a_timed_out_child_takes_its_whole_group_with_it(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        print_runtime.run_child(["sh", "-c", f"sleep 300 & echo $! > {pidfile}; sleep 300"], timeout=1.0, env={"PATH": os.environ["PATH"]})
    assert time.monotonic() - started < 10
    grandchild = int(pidfile.read_text())
    assert _wait_dead(grandchild), "a descendant of the timed-out child is still running"


def test_a_child_that_exits_by_itself_leaves_no_straggler(tmp_path):
    """The crashpad handler case: the browser is gone, a helper it started is not - it must not outlive the document."""
    pidfile = tmp_path / "straggler.pid"
    print_runtime.run_child(["sh", "-c", f"sleep 300 & echo $! > {pidfile}"], timeout=10, env={"PATH": os.environ["PATH"]})
    assert _wait_dead(int(pidfile.read_text()))


def test_a_failed_child_is_reported_with_its_exit_code_and_its_group_is_gone(tmp_path):
    pidfile = tmp_path / "p.pid"
    with pytest.raises(subprocess.CalledProcessError) as caught:
        print_runtime.run_child(["sh", "-c", f"sleep 300 & echo $! > {pidfile}; echo 'no --database here' >&2; exit 133"], timeout=10, env={"PATH": os.environ["PATH"]})
    assert caught.value.returncode == 133 and b"--database" in caught.value.stderr
    assert _wait_dead(int(pidfile.read_text()))


@pytest.mark.skipif(not __import__("shutil").which("nice"), reason="needs nice(1)")
def test_children_run_with_a_low_priority_as_a_command_prefix():
    """``nice -n 10`` ADDS 10 to the priority of the parent (the cap differs: 19 in Linux, 20 on macOS): the child is compared with what the
    ``nice`` prefix itself gives to a command started by this very process, and with the parent's own value."""
    probe = ["sh", "-c", "ps -o ni= -p $$"]
    reference = subprocess.run([shutil.which("nice"), "-n", str(print_runtime.CHILD_NICE), *probe], capture_output=True, text=True, timeout=10)
    out = print_runtime.run_child(probe, timeout=10, env={"PATH": os.environ["PATH"]}, text=True)
    assert print_runtime.CHILD_NICE == 10
    assert int(out.stdout.strip()) == int(reference.stdout.strip())
    assert int(out.stdout.strip()) >= os.nice(0)         # never a higher priority than the parent's


def test_a_hung_chromium_stops_the_batch_and_nothing_is_left(tmp_path, monkeypatch, home):
    """The real thing with stand-ins: «chromium» is a script that starts a sleeper and sleeps; the document's budget is 6 s."""
    pidfile = tmp_path / "sleeper.pid"
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\ncat >/dev/null\necho '<!doctype html><!--failed:--><body></body>'\n")
    chromium = tmp_path / "chromium"
    chromium.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nsleep 300\n")
    for script in (node, chromium):
        script.chmod(0o755)
    monkeypatch.setattr(print_pdf.shutil, "which", lambda name: {"node": str(node), "chromium": str(chromium)}.get(name))
    monkeypatch.setattr(print_pdf.Path, "is_file", lambda self: True)
    # the first start of a script just written can take seconds on macOS (the system scans it): the node stand-in is started once outside the budget,
    # and the budget is long enough for the first start of the Chromium stand-in
    subprocess.run([str(node)], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    token = print_pdf._katex_deadline.set(time.monotonic() + 6.0)
    try:
        started = time.monotonic()
        done = print_pdf._render_katex_artifacts([("x^2", 12.0, "#000000"), ("y^2", 12.0, "#000000")])
    finally:
        print_pdf._katex_deadline.reset(token)
    assert done == {} and time.monotonic() - started < 20
    assert _wait_dead(int(pidfile.read_text())), "Chromium's helper outlived the document"


# ── (3) one browser per container ─────────────────────────────────────────────────────────────────────────────────────────

_HOLDER = """
import sys, time
from src.domain import print_runtime
with print_runtime.browser_lock(30):
    began = time.time(); time.sleep(0.8); ended = time.time()
print(began, ended)
"""


def test_two_processes_never_run_the_browser_at_the_same_time(home):
    env = {**os.environ, "EXAM_PRINT_HOME": str(home), "PYTHONPATH": str(ROOT)}
    procs = [subprocess.Popen([sys.executable, "-c", _HOLDER], cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    spans = []
    for proc in procs:
        out, _ = proc.communicate(timeout=40)
        assert proc.returncode == 0
        began, ended = map(float, out.split())
        spans.append((began, ended))
    (a1, b1), (a2, b2) = sorted(spans)
    assert b1 <= a2 + 0.01, f"the two browser runs overlapped: {spans}"


def test_the_lock_is_not_shared_between_threads_of_one_process_either(home):
    """``flock`` belongs to the open file description: the file is opened again for every taking."""
    order = []

    def second():
        with print_runtime.browser_lock(5):
            order.append("second")

    with print_runtime.browser_lock(5):
        thread = threading.Thread(target=second, daemon=True)
        thread.start()
        time.sleep(0.4)
        order.append("first-still-holds")
    thread.join(timeout=5)
    assert order == ["first-still-holds", "second"]


def test_a_held_lock_is_a_busy_error_after_the_waiting_limit_and_is_free_afterwards(home):
    with print_runtime.browser_lock(1):
        started = time.monotonic()
        with pytest.raises(print_runtime.PrintBusy):
            with print_runtime.browser_lock(0.4):
                pytest.fail("the lock must not be given while it is held")
        assert 0.35 <= time.monotonic() - started < 3
    with print_runtime.browser_lock(0.4):          # the failed taking left nothing behind
        pass


def test_the_lock_is_released_on_every_way_out(home, monkeypatch):
    monkeypatch.setattr(print_pdf, "_prewarm_variant_math", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        print_pdf.render_print_pdf(_print_snapshot(), 1, key=False)
    with print_runtime.browser_lock(0.4):
        pass
    with pytest.raises(ValueError):                 # a missing variant is refused BEFORE the lock
        with print_runtime.browser_lock(1):
            print_pdf.render_print_pdf(_print_snapshot(), 9, key=False)
    with print_runtime.browser_lock(0.4):
        pass


def test_the_documents_budget_starts_after_the_lock_not_before(home, monkeypatch):
    left = []
    monkeypatch.setattr(print_pdf, "_prewarm_variant_math", lambda *a, **k: left.append(print_pdf._katex_time_left(1000.0)))
    release = threading.Event()
    held = threading.Event()

    def holder():
        with print_runtime.browser_lock(5):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)
    timer = threading.Timer(1.0, release.set)
    timer.daemon = True
    timer.start()
    started = time.monotonic()
    print_pdf.render_print_pdf(_print_snapshot(), 1, key=False)
    waited = time.monotonic() - started
    thread.join(timeout=5)
    assert waited >= 0.9                                                    # it really waited for the first document
    assert left and left[0] > print_pdf.KATEX_DOCUMENT_BUDGET_S - 0.5       # and its 60 s were not eaten by the wait


def test_a_busy_browser_is_a_503_with_retry_after_5_and_the_words_of_the_heavy_cap(client, db, home, monkeypatch):
    package = _package(db)
    monkeypatch.setattr(print_runtime, "LOCK_WAIT_SECONDS", 0.3)
    with print_runtime.browser_lock(1):
        busy = client.get(f"{API}/exams/{package.exam_id}/print-package/student/1.pdf")
    assert busy.status_code == 503 and busy.headers["retry-after"] == "5"
    assert busy.json()["detail"] == "Сейчас формируются другие отчёты и печатные файлы. Подождите немного и повторите."
    assert client.get(f"{API}/exams/{package.exam_id}/print-package/student/1.pdf").status_code == 200   # free again: the same request works


# ── (4) the cache ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def _package(db, *, exam_id="EXAM_R1A", status="ready", snapshot=None, org=TEST_ORG_ID, exam_status="print_ready"):
    exam = make_exam_in_db(db, status=exam_status)
    exam.id = exam_id
    exam.delivery_mode = "print"
    exam.org_id = org
    db.commit()
    snapshot = snapshot or _print_snapshot()
    package = ExamPrintPackage(
        id=f"PKG_{exam_id}", exam_id=exam.id, org_id=org, version=1, status=status, snapshot=snapshot,
        snapshot_sha256=snapshot_sha256(snapshot), created_by=TEST_USER_ID,
    )
    db.add(package)
    db.commit()
    return package


@pytest.fixture
def spy(monkeypatch):
    """Counts the documents really drawn; draws them for real (the fallback renderer on a machine without Chromium)."""
    real = router_module.render_print_pdf
    calls = []

    def counting(snapshot, variant_number, *, key, recheck=None, store=None):
        calls.append((variant_number, "teacher-key" if key else "student"))
        return real(snapshot, variant_number, key=key, recheck=recheck, store=store)

    monkeypatch.setattr(router_module, "render_print_pdf", counting)
    return calls


def _rows(db):
    db.expire_all()
    return db.query(ExamPrintPdf).count()


def test_a_repeat_is_served_from_the_cache_byte_for_byte_without_drawing(client, db, home, spy):
    package = _package(db)
    url = f"{API}/exams/{package.exam_id}/print-package/student/1.pdf"
    first = client.get(url)
    second = client.get(url)
    third = client.get(url)
    assert first.status_code == second.status_code == third.status_code == 200 and first.content.startswith(b"%PDF")
    assert second.content == first.content == third.content          # not a new drawing (a PDF carries its creation time)
    assert len(spy) == 1 and _rows(db) == 1
    assert second.headers["content-disposition"] == first.headers["content-disposition"]


def test_another_variant_kind_snapshot_or_render_version_is_drawn_again(client, db, home, spy, monkeypatch):
    package = _package(db)
    base = f"{API}/exams/{package.exam_id}"
    assert client.get(f"{base}/print-package/student/1.pdf").status_code == 200
    assert len(spy) == 1
    assert client.get(f"{base}/print-package/teacher-key/1.pdf").status_code == 200           # another kind
    assert len(spy) == 2
    assert client.get(f"{base}/print-package/student/1.pdf").status_code == 200
    assert len(spy) == 2                                                                      # the first one is still cached
    monkeypatch.setattr(print_runtime, "RENDER_REV", "r2-next")                               # another version of the renderer
    assert client.get(f"{base}/print-package/student/1.pdf").status_code == 200
    assert len(spy) == 3
    other = _print_snapshot()
    other["variants"].append({**other["variants"][0], "variant_number": 2})
    other_package = _package(db, exam_id="EXAM_R1B", snapshot=other)                           # another snapshot (and a variant 2 of it)
    monkeypatch.setattr(print_runtime, "RENDER_REV", print_runtime.RENDER_REV)
    assert client.get(f"{API}/exams/{other_package.exam_id}/print-package/student/1.pdf").status_code == 200
    assert client.get(f"{API}/exams/{other_package.exam_id}/print-package/student/2.pdf").status_code == 200
    assert len(spy) == 5 and _rows(db) == 5


def test_two_equal_requests_draw_once_and_leave_one_row(tmp_path, home, monkeypatch):
    """Two requests for the same file at the same time (two sessions, as two workers do): the second finds the first one's file after the lock."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from src.models.shared import Base

    engine = create_engine(f"sqlite:///{tmp_path / 'race.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    snapshot = _print_snapshot()
    digest = snapshot_sha256(snapshot)
    drawn = []
    real_prewarm = print_pdf._prewarm_variant_math

    def slow(doc, variant, *, key):
        """The real renderer, with the start of a document slowed down so that the two requests overlap (the lock and the cache write are the real ones)."""
        drawn.append(threading.current_thread().name)
        time.sleep(0.6)
        return real_prewarm(doc, variant, key=key)

    monkeypatch.setattr(print_pdf, "_prewarm_variant_math", slow)
    results, errors = [], []

    def request():
        session = factory()
        try:
            package = types.SimpleNamespace(snapshot=snapshot, id="PKG_RACE", snapshot_sha256=digest)
            results.append(router_module._print_pdf_bytes(session, package, "student", 1, "x", "x %s"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=request, name=f"req-{i}", daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors and len(results) == 2 and results[0] == results[1] and results[0].startswith(b"%PDF")
    assert len(drawn) == 1                                                  # ONE drawing for two equal requests: the first writes its file BEFORE it lets the browser go
    with factory() as session:
        assert session.query(ExamPrintPdf).count() == 1


def test_a_second_write_of_the_same_key_is_a_no_op(db, home):
    package = _package(db)
    for body in (b"%PDF-first", b"%PDF-second"):
        print_cache.write(db, package.id, package.snapshot_sha256, "student", 1, body)
    assert _rows(db) == 1 and print_cache.read(db, package.snapshot_sha256, "student", 1) == b"%PDF-first"


def test_a_document_the_browser_failed_on_for_a_passing_reason_is_never_stored(client, db, home, spy, monkeypatch):
    package = _package(db)
    url = f"{API}/exams/{package.exam_id}/print-package/student/1.pdf"
    fake = Fake(monkeypatch, chromium_fail_batches={0, 1, 2, 3, 4, 5, 6, 7})     # Chromium keeps failing (the node/Chromium of the document are the fake ones)
    monkeypatch.setattr(print_runtime, "run_child", fake)
    broken = client.get(url)
    assert broken.status_code == 200 and broken.content.startswith(b"%PDF")      # the paper is never empty: the fallback drew it
    assert _rows(db) == 0                                                          # ... but a PDF with the fallback's look is not kept
    healed = Fake(monkeypatch)
    monkeypatch.setattr(print_runtime, "run_child", healed)
    ok = client.get(url)
    assert ok.status_code == 200 and len(spy) == 2 and _rows(db) == 1              # the next request draws it again and THEN it is kept


def test_a_formula_katex_cannot_draw_at_all_does_not_keep_the_document_out_of_the_cache(client, db, home, spy, monkeypatch):
    package = _package(db)
    snapshot = package.snapshot
    first_latex = snapshot["variants"][0]["tasks"][0]["question_latex"]
    refused = [r"\frac{3}{4} + \sqrt{2x^2} = \frac{5}{6}", r"\frac{3}{4}", r"\sqrt{2x^2}", first_latex.strip("$")]
    fake = Fake(monkeypatch, refuse=set(refused))
    monkeypatch.setattr(print_runtime, "run_child", fake)
    assert client.get(f"{API}/exams/{package.exam_id}/print-package/student/1.pdf").status_code == 200
    assert _rows(db) == 1                                                          # refused for good (KaTeX itself): the fallback IS the document


def test_every_access_check_comes_before_the_cache(client, db, home, spy, monkeypatch):
    from src.main import app
    from src.core.auth import require_heavy_staff

    package = _package(db, exam_status="print_ready")
    url = f"{API}/exams/{package.exam_id}/print-package/teacher-key/1.pdf"
    student_url = f"{API}/exams/{package.exam_id}/print-package/student/1.pdf"
    assert client.get(url).status_code == 200 and client.get(student_url).status_code == 200      # both cached now (the teacher draws them)
    assert _rows(db) == 2 and len(spy) == 2

    app.dependency_overrides[require_heavy_staff] = lambda: make_actor("admin")
    refused = client.get(url)                                                                     # the key before the exam is over: the same refusal as before
    assert refused.status_code == 403 and "только после завершения" in refused.json()["detail"]
    assert client.get(student_url).status_code == 200                                              # the paper itself is fine for the administrator

    app.dependency_overrides[require_heavy_staff] = lambda: make_actor("teacher")
    foreign = _package(db, exam_id="EXAM_OTHER", org="ORG_FOREIGN")                                # a package of another centre
    foreign.snapshot_sha256 = package.snapshot_sha256                                              # ... even with the SAME digest: its PDF is cached
    db.commit()
    other = client.get(f"{API}/exams/{foreign.exam_id}/print-package/student/1.pdf")
    assert other.status_code in (403, 404)

    assert client.get(f"{API}/exams/{package.exam_id}/print-package/student/9.pdf").status_code == 404   # no such variant: before the cache too
    package.status = "cancelled"
    db.commit()
    assert client.get(student_url).status_code == 410                                              # a cancelled package: 410, not the cached file


def test_a_draft_preview_is_never_cached_and_is_drawn_every_time(client, db, home, monkeypatch):
    exam = make_exam_in_db(db, status="variants_ready")
    exam.delivery_mode = "print"
    db.commit()
    drawn = []
    monkeypatch.setattr(router_module, "render_student_exam_pdf", lambda snapshot, n: drawn.append(n) or b"%PDF-preview")
    monkeypatch.setattr(router_module, "_embed_print_figures", lambda snapshot: _async(snapshot))
    url = f"{API}/exams/{exam.id}/print-preview/student/1.pdf"
    assert client.get(url).status_code == 200 and client.get(url).status_code == 200
    assert len(drawn) == 2 and _rows(db) == 0


async def _async(value):
    return value


def test_the_cache_goes_with_its_package(db, home):
    package = _package(db)
    print_cache.write(db, package.id, package.snapshot_sha256, "student", 1, b"%PDF-x")
    assert _rows(db) == 1
    db.delete(package)
    db.commit()
    assert _rows(db) == 0                                                          # the foreign key removes it with the package (and so with the exam)


# ── (5) the alarm ─────────────────────────────────────────────────────────────────────────────────────────────────────────

class _CrashingChromium:
    """node works; Chromium exits with 133 and the crashpad message (the production failure of 10.12)."""

    def __init__(self):
        self.chromium_launches = 0

    def __call__(self, cmd, **kw):
        if str(cmd[0]).endswith("node"):
            return types.SimpleNamespace(stdout="<!doctype html><!--failed:-->")
        self.chromium_launches += 1
        raise subprocess.CalledProcessError(133, cmd, stderr=("chrome_crashpad_handler: --database is required\n" + "Trace/breakpoint trap " * 60).encode())


def test_a_crashing_chromium_is_one_error_per_document_and_the_health_says_degraded(client, db, home, monkeypatch, caplog):
    monkeypatch.setattr(print_pdf.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(print_pdf.Path, "is_file", lambda self: True)
    crash = _CrashingChromium()
    monkeypatch.setattr(print_runtime, "run_child", crash)
    _empty_formula_caches(monkeypatch)
    snapshot = _print_snapshot()
    snapshot["variants"][0]["tasks"] *= 6                                          # several batches' worth of formulas
    monkeypatch.setattr(print_runtime, "DEFAULT_KATEX_BATCH", 2)
    with caplog.at_level(logging.WARNING):
        result = print_pdf.render_print_pdf(snapshot, 1, key=False)
    assert result.pdf.startswith(b"%PDF") and result.cacheable is False
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR and "passing reason" in r.getMessage()]
    assert len(errors) == 1 and crash.chromium_launches >= 2                       # several failed launches, ONE error
    text = errors[0].getMessage()
    assert "133" in text and "--database is required" in text
    assert len(text.split("first: ")[1].split(" - exam")[0]) <= 330                # the exit code and the first 300 characters of stderr
    assert print_runtime.fallback_last_hour() == 1                                 # one document, one count

    _no_redis(monkeypatch)
    health = client.get("/health")
    assert health.status_code == 200                                                # a degraded renderer never turns the service «sick»
    body = health.json()
    assert body["print_renderer"] == "degraded" and body["print_fallback_last_hour"] == 1


def _empty_formula_caches(monkeypatch):
    """The formula caches live as long as the process: a test that wants the browser to be asked starts with them empty."""
    monkeypatch.setattr(print_pdf, "_MATH_ARTIFACT_CACHE", print_pdf._BoundedCache(100))
    monkeypatch.setattr(print_pdf, "_KATEX_BROKEN", print_pdf._BoundedCache(100))


def _no_redis(monkeypatch):
    monkeypatch.setattr("src.core.redis_client.get_redis_client", lambda: types.SimpleNamespace(ping=lambda: True))


def test_the_health_is_ok_on_a_quiet_container(client, home, monkeypatch):
    _no_redis(monkeypatch)
    body = client.get("/health").json()
    assert body["print_renderer"] == "ok" and body["print_fallback_last_hour"] == 0


def test_the_counter_is_shared_by_the_two_worker_processes(home):
    env = {**os.environ, "EXAM_PRINT_HOME": str(home), "PYTHONPATH": str(ROOT)}
    other = "from src.domain import print_runtime as r; r.note_fallback_event(); print(r.fallback_last_hour())"
    out = subprocess.run([sys.executable, "-c", other], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and out.stdout.strip() == "1"
    assert print_runtime.fallback_last_hour() == 1                                  # the other process's event is seen here
    print_runtime.note_fallback_event()
    assert subprocess.run([sys.executable, "-c", "from src.domain import print_runtime as r; print(r.fallback_last_hour())"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=30).stdout.strip() == "2"


def test_events_older_than_an_hour_do_not_count(home, monkeypatch):
    now = print_runtime._now_epoch()
    (home).mkdir(parents=True, exist_ok=True)
    (home / "fallback-events").write_text(f"{now - 7200:.0f}\n{now - 3500:.0f}\n{now - 10:.0f}\n")
    assert print_runtime.fallback_last_hour() == 2


# ── (6) the probe ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_start_up_probe_draws_one_formula_under_the_same_lock(home, monkeypatch):
    fake = Fake(monkeypatch)
    holder = []
    original = fake.__call__

    def checking(cmd, **kw):
        try:                                           # inside the probe the browser lock is taken by the probe itself
            with print_runtime.browser_lock(0.1):
                holder.append("lock-was-free")
        except print_runtime.PrintBusy:
            holder.append("lock-held")
        return original(cmd, **kw)

    monkeypatch.setattr(print_runtime, "run_child", checking)
    ok, detail = print_pdf.probe_print_renderer(wait_seconds=1)
    assert ok and set(holder) == {"lock-held"}
    assert print_runtime.read_probe_result()["ok"] is True and print_runtime.renderer_health()["print_renderer"] == "ok"


def test_a_failed_probe_is_an_error_and_degraded_until_a_later_probe_succeeds(home, monkeypatch, caplog):
    monkeypatch.setattr(print_pdf.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(print_pdf.Path, "is_file", lambda self: True)
    monkeypatch.setattr(print_runtime, "run_child", _CrashingChromium())
    with caplog.at_level(logging.WARNING):
        ok, detail = print_pdf.probe_print_renderer(wait_seconds=1)
    assert not ok and "133" in detail
    assert sum(1 for r in caplog.records if r.levelno >= logging.ERROR and "probe FAILED" in r.getMessage()) == 1
    assert print_runtime.renderer_health()["print_renderer"] == "degraded"
    Fake(monkeypatch)
    assert print_pdf.probe_print_renderer(wait_seconds=1)[0]
    assert print_runtime.renderer_health()["print_renderer"] == "ok"


def test_a_probe_that_cannot_get_the_browser_is_skipped_not_failed(home, monkeypatch):
    Fake(monkeypatch)
    with print_runtime.browser_lock(1):
        ok, detail = print_pdf.probe_print_renderer(wait_seconds=0.3)
    assert ok and "skipped" in detail and print_runtime.read_probe_result() is None


def test_the_probe_runs_in_the_background_so_the_service_is_ready_at_once(home, monkeypatch):
    import src.main as main_module

    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(print_pdf, "probe_print_renderer", lambda **k: (started.set(), release.wait(5)))
    begun = time.monotonic()
    main_module._start_print_renderer_probe()
    assert time.monotonic() - begun < 1.0 and started.wait(5)                     # returned while the probe is still «running»
    assert home.is_dir() and (home / ".cache").is_dir()                           # and the print home exists
    release.set()
    monkeypatch.setenv("PRINT_STARTUP_PROBE", "0")
    started.clear()
    main_module._start_print_renderer_probe()
    assert not started.wait(0.3)                                                    # the switch turns it off


# ── (7) the switches ──────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_cache_switch_turns_the_cache_off_without_a_rebuild(client, db, home, spy, monkeypatch):
    monkeypatch.setenv("PRINT_PDF_CACHE", "0")
    package = _package(db)
    url = f"{API}/exams/{package.exam_id}/print-package/student/1.pdf"
    assert client.get(url).status_code == 200 and client.get(url).status_code == 200
    assert len(spy) == 2 and _rows(db) == 0


def test_the_one_browser_switch_turns_the_lock_off(home, monkeypatch):
    monkeypatch.setenv("PRINT_ONE_BROWSER", "0")
    with print_runtime.browser_lock(0.2):
        with print_runtime.browser_lock(0.2):           # nobody waits
            pass
    assert not (home / "browser.lock").exists()


def test_the_batch_and_scale_switches_reach_the_browser(home, monkeypatch):
    monkeypatch.setenv("PRINT_KATEX_BATCH", "3")
    monkeypatch.setenv("PRINT_KATEX_SCALE", "2")
    seen = []

    def spy_run(cmd, **kw):
        if str(cmd[0]).endswith("node"):
            seen.append(("node", len(__import__("json").loads(kw["input"])["formulas"])))
            return types.SimpleNamespace(stdout="<!doctype html><!--failed:-->")
        seen.append(("chromium", next(str(a) for a in cmd if str(a).startswith("--force-device-scale-factor"))))
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(print_pdf.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(print_pdf.Path, "is_file", lambda self: True)
    monkeypatch.setattr(print_runtime, "run_child", spy_run)
    print_pdf._render_katex_artifacts([(f"x^{i}", 12.0, "#000") for i in range(7)])
    assert [n for kind, n in seen if kind == "node"] == [3, 3, 1]
    assert {n for kind, n in seen if kind == "chromium"} == {"--force-device-scale-factor=2"}
    assert print_pdf._katex_raster_dpi() == 192                                    # the size on the page does not change with the scale
    monkeypatch.delenv("PRINT_KATEX_BATCH")
    monkeypatch.delenv("PRINT_KATEX_SCALE")
    assert print_pdf._katex_batch_size() == print_runtime.DEFAULT_KATEX_BATCH and print_pdf._katex_raster_dpi() == 96 * print_runtime.DEFAULT_KATEX_SCALE


def test_a_nonsense_switch_value_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("PRINT_KATEX_BATCH", "many")
    monkeypatch.setenv("PRINT_KATEX_SCALE", "999")
    assert print_runtime.katex_batch_size() == print_runtime.DEFAULT_KATEX_BATCH
    assert print_runtime.katex_scale() == 4                                         # clamped, never an absurd window
