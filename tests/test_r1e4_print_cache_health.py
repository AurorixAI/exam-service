"""READY-1 R1-A rev3 E-3 / E-4 / E-5.

E-3  the PDF cache is cleaned: rows of earlier renderer versions and of voided packages go (at start, in the background; and in the same transaction
     as the voiding); a row of the current version of a live package stays.
E-4  ``degraded`` left by a failed start-up probe is cleared by the first document really drawn through Chromium (a document that never asked the
     browser, or one the browser failed on, does not clear it).
E-5  a statement longer than a whole page (no figure) goes on to the next pages row by row: nothing below the bottom margin, no endless loop."""
from __future__ import annotations

import logging
import threading
import types

import pytest

from src.api import router as router_module
from src.domain import print_cache, print_pdf, print_runtime
from src.domain.print_package import build_default_print_layout, build_print_snapshot
from src.models.exam_models import ExamPrintPackage, ExamPrintPdf
from tests.conftest import make_exam_in_db
from tests.test_print_pdf import _print_snapshot
from tests.test_r1a_print_runtime import _package, _rows, home  # noqa: F401  (the private print home fixture)
from tests.test_wcb_ex15_print_katex import Fake

pytestmark = pytest.mark.time_limit(60)


# ── E-3 ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _row(db, package, rev, variant=1, kind="student", digest=None):
    db.add(ExamPrintPdf(snapshot_sha256=digest or package.id, kind=kind, variant_number=variant, render_rev=rev, package_id=package.id, pdf=b"%PDF-x"))
    db.commit()


def test_prune_removes_earlier_versions_and_voided_packages_and_keeps_the_rest(db, home):
    live = _package(db, exam_id="EXAM_LIVE")
    gone = _package(db, exam_id="EXAM_VOID", status="voided")
    _row(db, live, print_runtime.RENDER_REV)                       # current version, live package: stays
    _row(db, live, "r1-old", variant=2)                            # earlier version of a live package: goes
    _row(db, live, print_runtime.RENDER_REV, kind="teacher-key")   # stays
    _row(db, gone, print_runtime.RENDER_REV)                       # current version but a voided package: goes
    _row(db, gone, "r2-old", variant=2)                            # goes
    assert _rows(db) == 5
    assert print_cache.prune(db) == 3
    assert _rows(db) == 2
    left = {(r.package_id, r.kind, r.render_rev) for r in db.query(ExamPrintPdf).all()}
    assert left == {(live.id, "student", print_runtime.RENDER_REV), (live.id, "teacher-key", print_runtime.RENDER_REV)}
    assert print_cache.prune(db) == 0                              # a second run (the other worker) finds nothing


def test_prune_never_raises(db, home, monkeypatch, caplog):
    def broken(*a, **k):
        raise RuntimeError("database gone")

    monkeypatch.setattr(db, "execute", broken)
    with caplog.at_level(logging.ERROR):
        assert print_cache.prune(db) == 0
    assert any("cleaning failed" in r.getMessage() for r in caplog.records)


def test_the_start_cleans_the_cache_in_the_background_and_the_switch_turns_it_off(db, home, monkeypatch):
    import src.main as main_module

    package = _package(db)
    _row(db, package, "r1-old")
    done = threading.Event()
    real = print_cache.prune
    monkeypatch.setattr(print_cache, "prune", lambda session: (real(session), done.set())[0])
    monkeypatch.setattr(main_module, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    monkeypatch.setenv("PRINT_STARTUP_PROBE", "0")
    main_module._start_print_renderer_probe()
    assert done.wait(10)
    assert _rows(db) == 0
    _row(db, package, "r1-old")
    done.clear()
    monkeypatch.setenv("PRINT_PDF_CACHE", "0")                     # cache switched off: nothing to clean, nothing touched
    main_module._start_print_renderer_probe()
    assert not done.wait(0.3) and _rows(db) == 1


def test_voiding_a_package_drops_its_cached_pdfs_in_the_same_transaction(db, home):
    package = _package(db)
    other = _package(db, exam_id="EXAM_OTHER")
    _row(db, package, print_runtime.RENDER_REV)
    _row(db, package, print_runtime.RENDER_REV, kind="teacher-key")
    _row(db, other, print_runtime.RENDER_REV)
    exam = db.get(router_module.GeneratedExam, package.exam_id)
    router_module._void_print_package_for_cancelled_lesson(db, exam, reason="lesson cancelled", actor_id="t1")
    db.commit()
    db.expire_all()
    assert db.get(ExamPrintPackage, package.id).status == "voided"
    assert {r.package_id for r in db.query(ExamPrintPdf).all()} == {other.id}


# ── E-4 ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _failed_probe(home):
    print_runtime.write_probe_result(False, "exit 133", "Chromium 156")
    assert print_runtime.renderer_health()["print_renderer"] == "degraded"


def _snapshot_with_formulas():
    return _print_snapshot()


def test_the_first_real_print_clears_a_failed_probe(home, monkeypatch):
    _failed_probe(home)
    Fake(monkeypatch)
    result = print_pdf.render_print_pdf(_snapshot_with_formulas(), 1, key=False)
    assert result.cacheable
    health = print_runtime.renderer_health()
    assert health["print_renderer"] == "ok" and health["print_chromium"] == "Chromium 156"      # the version of the probe is kept
    assert print_runtime.read_probe_result()["ok"] is True


def test_a_document_the_browser_failed_on_does_not_clear_it(home, monkeypatch):
    _failed_probe(home)
    monkeypatch.setattr(print_pdf.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(print_pdf.Path, "is_file", lambda self: True)

    def crash(cmd, **kw):
        raise RuntimeError("chromium exited with 133")

    monkeypatch.setattr(print_runtime, "run_child", crash)
    monkeypatch.setattr(print_pdf, "_MATH_ARTIFACT_CACHE", print_pdf._BoundedCache(100))
    monkeypatch.setattr(print_pdf, "_KATEX_BROKEN", print_pdf._BoundedCache(100))
    result = print_pdf.render_print_pdf(_snapshot_with_formulas(), 1, key=False)
    assert not result.cacheable
    assert print_runtime.read_probe_result()["ok"] is False


def test_a_document_that_never_asked_the_browser_does_not_clear_it(home, monkeypatch):
    _failed_probe(home)
    fake = Fake(monkeypatch)
    snapshot = _print_snapshot()
    for task in snapshot["variants"][0]["tasks"]:                     # nothing to draw through the browser
        task["question_latex"] = "Найдите число."
        task["question_text"] = "Найдите число."
        task["answer_options"], task["answer_options_latex"] = ["1", "2"], ["1", "2"]
        task["correct_answer"], task["correct_answer_latex"] = "1", "1"
    monkeypatch.setattr(print_pdf, "_MATH_ARTIFACT_CACHE", {})
    print_pdf.render_print_pdf(snapshot, 1, key=False)
    assert fake.count("chromium") == 0 and print_runtime.read_probe_result()["ok"] is False


def test_a_healthy_container_pays_nothing_for_the_check(home, monkeypatch):
    Fake(monkeypatch)
    written = []
    monkeypatch.setattr(print_runtime, "write_probe_result", lambda *a, **k: written.append(a))
    print_pdf.render_print_pdf(_snapshot_with_formulas(), 1, key=False)
    assert written == []                                               # no probe file (or an ok one): nothing is rewritten


# ── E-5 ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

SENTENCE = "Рассмотрите условие и найдите значение выражения при указанных ограничениях, а затем запишите результат в бланк ответов. "


def _long_statement_snapshot(sentences: int):
    task = {
        "task_id": "long-1", "skill_name": "Длинное условие", "question_text": "Условие.",
        "question_latex": SENTENCE * sentences + r"$\frac{1}{2}+\frac{1}{3}$ Чему равно значение?",
        "correct_answer": "5/6", "correct_answer_latex": r"\frac{5}{6}",
        "answer_options": ["5/6", "2/5", "1/6", "1"], "answer_options_latex": [r"\frac{5}{6}", r"\frac{2}{5}", r"\frac{1}{6}", "1"],
    }
    variants = [{"variant_number": 1, "tasks": [task]}]
    return build_print_snapshot(
        exam_id="long", title="Контрольная работа", subject="Математика", group_name="9", class_level=9, lesson_id="l",
        lesson_date="2026-12-10", total_time_minutes=45, variants=variants, layout=build_default_print_layout(variants),
    )


def test_a_statement_longer_than_a_page_goes_on_to_the_next_pages_and_stays_inside_the_margins(monkeypatch):
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as canvas_module

    drawn = []                                                          # (page, x, y) of every string the renderer puts on a page
    real = canvas_module.Canvas.drawString

    def spy(self, x, y, text, *a, **k):
        drawn.append((self.getPageNumber(), x, y, str(text)))
        return real(self, x, y, text, *a, **k)

    monkeypatch.setattr(canvas_module.Canvas, "drawString", spy)
    monkeypatch.setattr(print_pdf, "_MATH_ARTIFACT_CACHE", {})
    snapshot = _long_statement_snapshot(sentences=140)                  # ~ 3 pages of statement, no figure
    result = print_pdf.render_print_pdf(snapshot, 1, key=False)         # returns at all: the carry-over does not loop (the time limit would stop it)
    assert result.pdf.startswith(b"%PDF")
    body = [d for d in drawn if SENTENCE.split()[0] in d[3] or d[3] and d[3][0].isalpha() and "Страница" not in d[3] and "ALGO ·" not in d[3]]
    pages = {d[0] for d in body}
    assert len(pages) >= 3, f"the statement must run over at least 3 pages, got {sorted(pages)}"
    text_rows = [d for d in drawn if SENTENCE.split()[1] in d[3]]
    assert text_rows
    assert min(d[2] for d in text_rows) >= print_pdf.BOTTOM + print_pdf.CONTENT_FOOTER_CLEARANCE - 1 * mm, "a row of the statement under the bottom margin"
    assert max(d[2] for d in text_rows) <= print_pdf.PAGE_HEIGHT - 10 * mm
    assert all(d[1] >= print_pdf.MARGIN_X for d in text_rows)           # nothing left of the margin
    # the last words of the statement are printed (nothing was swallowed by the carry-over) and the options follow them
    assert any("Чему" in d[3] or "значение?" in d[3] for d in drawn)
    pdf_text_pages = result.pdf.count(b"/Type /Page")
    assert pdf_text_pages >= 4                                          # 3+ pages of statement and the page of the answer sheet
