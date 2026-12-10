"""READY-1 R1-A E10: a page that holds a header or a section heading alone is forbidden.

The first task of a page (the first page under the header, or the page right after a section heading) that does not fit the page does not move
away - that left page 1 empty and made the set 11 -> 13 pages: its figure shrinks (to 60 % of its height at most, never below 30 mm), and when that
is not enough the task is torn BETWEEN its statement-with-figure and its options, which go to the next page under the same number.  Elsewhere a task
is never torn.  The renderer is the real one (fallback formulas: the point is the page geometry, not the browser); the pages are read from the
calls the renderer makes, not from the bytes of the PDF."""
from __future__ import annotations

import base64
import importlib.util
import re
import shutil
from io import BytesIO
from pathlib import Path

import pytest
from reportlab.lib.units import mm

from src.domain import print_pdf
from src.domain.print_package import build_default_print_layout, build_print_snapshot

pytestmark = pytest.mark.time_limit(180)

ROOT = Path(print_pdf.__file__).resolve().parents[2]


def _figure(width: int = 400, height: int = 1000) -> dict:
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (width, height), (220, 232, 245)).save(buffer, format="PNG")
    return {"content_type": "image/png", "data_base64": base64.b64encode(buffer.getvalue()).decode("ascii"), "sha256": "lead"}


def _task(n: int, skill: str, sentences: int = 1) -> dict:
    task = {
        "task_id": f"lead-{n}", "skill_name": skill,
        "question_text": "Найдите значение выражения.",
        # the statement the paper prints is ``question_latex`` (``question_text`` only backs up an empty one)
        "question_latex": " ".join(["Найдите значение выражения при заданных условиях и запишите результат."] * sentences)
        + r" $\frac{1}{4}+\frac{2}{5}+\frac{3}{6}+\frac{4}{7}+\frac{5}{8}=\frac{3}{7}$",
        "correct_answer": "3/8", "correct_answer_latex": r"\frac{3}{8}",
        "answer_options": ["3/8", "4/7", "3/7", "7/3"], "answer_options_latex": [r"\frac{3}{8}", r"\frac{4}{7}", r"\frac{3}{7}", r"\frac{7}{3}"],
    }
    return task


def _snapshot(tasks_by_skill: list[list[dict]], figures: set[str]) -> dict:
    tasks = [task for group in tasks_by_skill for task in group]
    variants = [{"variant_number": 1, "tasks": tasks}]
    snap = build_print_snapshot(
        exam_id="lead", title="Контрольная работа", subject="Математика", group_name="Математика-9", class_level=9, lesson_id="lead-lesson",
        lesson_date="2026-12-10", total_time_minutes=45, variants=variants, layout=build_default_print_layout(variants),
    )
    for task in snap["variants"][0]["tasks"]:
        if task["task_id"] in figures:
            task["question_image"] = _figure()
    return snap


class _Pages:
    """What the renderer drew on each page of the student paper (not of the answer sheet): task badges and section headings."""

    def __init__(self, monkeypatch) -> None:
        self.badges: list[tuple[int, str]] = []
        self.headings: list[int] = []
        self.sheet_from: int | None = None
        self.fits: list[tuple[float, bool]] = []
        real_badge, real_heading, real_sheet = print_pdf._draw_task_badge, print_pdf._draw_section_heading, print_pdf._draw_answer_sheet
        real_fit = getattr(print_pdf, "_lead_task_fit", None)

        def badge(doc, ordinal):
            self.badges.append((doc.page, str(ordinal)))
            return real_badge(doc, ordinal)

        def heading(doc, section):
            self.headings.append(doc.page)
            return real_heading(doc, section)

        def sheet(doc, variant):
            self.sheet_from = doc.page + 1
            return real_sheet(doc, variant)

        def fit(*args):
            result = real_fit(*args)
            self.fits.append(result)
            return result

        monkeypatch.setattr(print_pdf, "_draw_task_badge", badge)
        monkeypatch.setattr(print_pdf, "_draw_section_heading", heading)
        monkeypatch.setattr(print_pdf, "_draw_answer_sheet", sheet)
        if real_fit is not None:
            monkeypatch.setattr(print_pdf, "_lead_task_fit", fit)

    def check(self, pdf: bytes) -> int:
        """No page of the paper is a header alone or a heading alone; returns the number of pages of the PDF."""
        pages = len(re.findall(rb"/Type\s*/Page(?![s\w])", pdf))
        last = (self.sheet_from - 1) if self.sheet_from else pages
        with_task = {page for page, _ in self.badges}
        for page in range(1, last + 1):
            assert page in with_task, f"page {page} of {last} holds no task (header or heading alone)"
        for page in self.headings:
            assert page in with_task, f"the section heading on page {page} has no task under it"
        return pages


@pytest.fixture
def fallback(monkeypatch):
    """Formulas drawn by the fallback renderer: no browser, the same geometry rules."""
    monkeypatch.setattr(print_pdf, "_render_katex_artifacts", lambda *a, **k: {})


def _bench():
    spec = importlib.util.spec_from_file_location("print_bench", ROOT / "scripts" / "print_bench.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("kit", ["fractions", "systems", "figures"])
def test_no_page_of_the_three_sample_kits_is_a_header_or_a_heading_alone(kit, fallback, monkeypatch):
    pages = _Pages(monkeypatch)
    pdf = print_pdf.render_print_pdf(_bench().snapshot(kit), 1, key=False).pdf
    count = pages.check(pdf)
    if kit == "figures":
        assert (1, "1") in pages.badges            # task 1 is on page 1, under the header
    assert count <= 13


@pytest.mark.skipif(not (shutil.which("chromium") or shutil.which("chromium-browser")), reason="needs Chromium (the enlarged KaTeX formulas)")
def test_figures_kit_with_the_enlarged_katex_formulas_starts_on_page_one(monkeypatch):
    pages = _Pages(monkeypatch)
    pdf = print_pdf.render_print_pdf(_bench().snapshot("figures"), 1, key=False).pdf
    count = pages.check(pdf)
    assert (1, "1") in pages.badges and count <= 12


def test_a_tall_lead_task_shrinks_its_figure_then_is_torn_between_statement_and_options(fallback, monkeypatch):
    """Longer and longer statements under a 232 pt (82 mm) figure: first the task fits whole, then with a smaller figure (never under 60 %), then torn."""
    seen = {"shrunk": False, "torn": False}      # (whether the shortest statement fits whole depends on the font metrics of the machine)
    for sentences in range(1, 20):      # (a statement of 23+ sentences is itself longer than a page: not this rule)
        monkeypatch.undo()
        monkeypatch.setattr(print_pdf, "_render_katex_artifacts", lambda *a, **k: {})
        pages = _Pages(monkeypatch)
        snap = _snapshot([[_task(1, "Планиметрия", sentences)]], {"lead-1"})
        pdf = print_pdf.render_print_pdf(snap, 1, key=False).pdf
        pages.check(pdf)
        assert (1, "1") in pages.badges                                  # the task starts on page 1 whatever its size
        if not pages.fits:
            assert pages.badges.count((1, "1")) == 1 and [b for b in pages.badges if b[1] == "1"] == [(1, "1")]
            continue
        scale, torn = pages.fits[0]
        assert 0.6 <= scale <= 1.0 or (scale == 1.0)
        if torn:
            seen["torn"] = True
            ones = [b for b in pages.badges if b[1] == "1"]
            assert ones == [(1, "1"), (2, "1")]                          # the number is repeated on the page of the options
        else:
            seen["shrunk"] = True
            assert scale < 1.0 and [b for b in pages.badges if b[1] == "1"] == [(1, "1")]
    assert all(seen.values()), seen


def test_a_section_after_a_full_page_never_leaves_its_heading_alone(fallback, monkeypatch):
    """A second section whose first task is tall: the heading moves WITH the task to a fresh page, and there the task is made to fit."""
    for sentences in (1, 6, 12, 18):
        monkeypatch.undo()
        monkeypatch.setattr(print_pdf, "_render_katex_artifacts", lambda *a, **k: {})
        pages = _Pages(monkeypatch)
        first = [_task(i, "Арифметика", 1) for i in (1, 2, 3)]
        second = [_task(4, "Планиметрия", sentences)]
        snap = _snapshot([first, second], {"lead-4"})
        pages.check(print_pdf.render_print_pdf(snap, 1, key=False).pdf)
        assert len(pages.headings) == 2


def test_a_task_that_is_not_the_lead_of_its_page_is_never_torn(fallback, monkeypatch):
    """Several tall tasks in a row: each goes whole to the next page, the lead rule does not apply to them (a figure keeps its size)."""
    pages = _Pages(monkeypatch)
    tasks = [_task(i, "Планиметрия", 1) for i in range(1, 6)]
    snap = _snapshot([tasks], {t["task_id"] for t in tasks})
    pages.check(print_pdf.render_print_pdf(snap, 1, key=False).pdf)
    assert len(pages.fits) <= 1                                          # only the lead task of page 1 may be squeezed; the others are whole on pages of their own
    assert [b[1] for b in pages.badges] == ["1", "2", "3", "4", "5"]


def test_lead_task_fit_keeps_the_figure_readable():
    class Fig:
        height = 232.0
    scale, torn = print_pdf._lead_task_fit(Fig, 330.0, 100.0, 400.0)      # 30 pt too much: a smaller figure is enough
    assert not torn and scale == pytest.approx(1.0 - 30.0 / 232.0)
    scale, torn = print_pdf._lead_task_fit(Fig, 330.0, 300.0, 400.0)      # the options do not fit even with the smallest figure: torn
    assert torn and 0.6 <= scale <= 1.0
    scale, torn = print_pdf._lead_task_fit(None, 330.0, 300.0, 400.0)     # nothing to shrink
    assert torn and scale == 1.0
    small = type("Small", (), {"height": 40 * mm})
    scale, torn = print_pdf._lead_task_fit(small, 500.0, 200.0, 560.0)    # never under 30 mm: 30/40 = 0.75
    assert scale >= 0.75
