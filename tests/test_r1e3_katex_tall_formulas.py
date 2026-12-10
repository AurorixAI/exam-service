"""READY-1 R1-A E10 (item 6): a formula taller than its row of the browser page is never cut off silently.

Rows are 128 px; a system of five lines of fractions does not fit one.  Its row's outermost pixels hold ink -> it is drawn again on its own in a
512 px row; what does not fit even that goes to the fallback renderer with a WARNING (and the document stays cacheable).  Needs the real Chromium
(the Linux image); elsewhere skipped."""
from __future__ import annotations

import logging
import shutil
import time
from io import BytesIO

import pytest

from src.domain import print_pdf, print_runtime

pytestmark = [
    pytest.mark.time_limit(240),
    pytest.mark.skipif(not (shutil.which("chromium") or shutil.which("chromium-browser")) or not shutil.which("node"), reason="needs node and Chromium"),
]

COLOR = "#101B35"


def _system(rows: int) -> str:
    lines = r" \\ ".join(rf"\frac{{{i + 1}}}{{{i + 3}}}x + \frac{{y}}{{{i + 2}}} = \frac{{{i + 5}}}{{{i + 7}}}" for i in range(rows))
    return rf"\begin{{cases}} {lines} \end{{cases}}"


THREE_STOREYS = r"\frac{1+\frac{1+\frac{1}{x}}{1+\frac{1}{y}}}{1+\frac{1}{1+\frac{1}{z}}}"
CHAIN = r"1+\cfrac{1}{2+\cfrac{1}{3+\cfrac{1}{4+\cfrac{1}{5+\cfrac{1}{6+\cfrac{1}{7+\cfrac{1}{8}}}}}}}"
TALL = [_system(5), _system(7), THREE_STOREYS, CHAIN]


@pytest.fixture
def document(monkeypatch):
    launches = []
    real = print_runtime.run_child

    def spy(cmd, **kwargs):
        launches.append(str(cmd[0]).rsplit("/", 1)[-1])
        return real(cmd, **kwargs)

    monkeypatch.setattr(print_runtime, "run_child", spy)
    monkeypatch.setattr(print_pdf, "_KATEX_BROKEN", print_pdf._BoundedCache(100))
    state = print_pdf._DocumentState()
    tokens = (print_pdf._document_state.set(state), print_pdf._katex_deadline.set(time.monotonic() + 120))
    yield launches, state
    print_pdf._katex_deadline.reset(tokens[1])
    print_pdf._document_state.reset(tokens[0])


def _edges_empty(artifact) -> bool:
    from PIL import Image

    alpha = Image.open(BytesIO(artifact.png)).convert("RGBA").getchannel("A")
    w, h = alpha.size
    return all(alpha.crop(box).getextrema()[1] == 0 for box in ((0, 0, w, 3), (0, h - 3, w, h)))


@pytest.mark.parametrize("latex", TALL, ids=["system-5", "system-7", "three-storeys", "long-chain"])
def test_a_formula_taller_than_a_row_is_drawn_whole(latex, document):
    launches, state = document
    result = print_pdf._render_katex_artifacts([(latex, 12.5, COLOR)])
    artifact = result.get((latex, 12.5, COLOR))
    assert artifact is not None, "a tall formula must be drawn by KaTeX in a tall row, not dropped"
    from PIL import Image

    height_px = Image.open(BytesIO(artifact.png)).height
    assert _edges_empty(artifact)                                    # nothing cut at the top or the bottom
    if latex in (TALL[1], TALL[3]):                                  # these are really higher than a 128 px row
        assert height_px > 128 * print_runtime.katex_scale()
    assert not state.temporary_failures


def test_ordinary_formulas_go_the_old_way_with_no_extra_browser_start(document):
    launches, _ = document
    formulas = [r"\frac{3}{8}", r"x^2+1", r"\sqrt{\frac{a}{b}}"]
    result = print_pdf._render_katex_artifacts([(f, 12.5, COLOR) for f in formulas])
    assert len(result) == 3
    assert launches.count("chromium") == 1 and launches.count("node") == 1


def test_a_tall_formula_and_its_neighbours_are_drawn_again_alone_and_all_come_out_whole(document):
    launches, _ = document
    mix = [r"\frac{3}{8}", _system(7), r"x^2+1"]
    result = print_pdf._render_katex_artifacts([(f, 12.5, COLOR) for f in mix])
    assert len(result) == 3 and all(_edges_empty(a) for a in result.values())
    # the batch, then ONE more start for the tall formula alone: rows are ``overflow: hidden`` (E-2), so its neighbours are not «infected» and not drawn again
    assert launches.count("chromium") == 2


def test_a_formula_beyond_the_tall_row_goes_to_the_fallback_with_a_warning_and_the_document_stays_cacheable(document, caplog):
    launches, state = document
    huge = _system(24)       # more than 4 rows of 128 px
    with caplog.at_level(logging.WARNING, logger="src.domain.print_pdf"):
        result = print_pdf._render_katex_artifacts([(huge, 12.5, COLOR)])
    assert (huge, 12.5, COLOR) not in result
    assert any("does not fit a KaTeX row" in r.getMessage() for r in caplog.records)
    assert huge in print_pdf._KATEX_BROKEN and not state.temporary_failures       # a lasting reason, not a failure of the browser


def test_a_neighbour_of_a_tall_formula_has_no_stray_ink_of_it(document):
    """E-2: before, a tall formula spilled into the row below (a stray «1» was printed under a fraction of the options): now rows are cut at their
    own edges and a neighbour comes out exactly as when it is drawn alone."""
    from PIL import Image

    small = r"\dfrac{9}{7}"
    alone = print_pdf._render_katex_artifacts([(small, 12.5, COLOR)])[(small, 12.5, COLOR)]
    print_pdf._MATH_ARTIFACT_CACHE.clear()
    mixed = print_pdf._render_katex_artifacts([(CHAIN, 12.5, COLOR), (small, 12.5, COLOR), (_system(7), 12.5, COLOR)])
    beside = mixed[(small, 12.5, COLOR)]
    assert Image.open(BytesIO(beside.png)).size == Image.open(BytesIO(alone.png)).size


def test_a_system_whose_gap_between_storeys_sits_on_the_row_edge_is_still_drawn_again(document):
    """R1-E5: a system of five lines leaves its ink ~1.7 CSS px from the edge of the 128 px row (the gap between the storeys is on the edge, the cut
    is invisible in the picture): a band of one pixel missed it and it was printed cut.  The band is half the row's padding (6 CSS px)."""
    launches, state = document
    latex = _system(5)
    result = print_pdf._render_katex_artifacts([(latex, 12.5, COLOR)])
    assert (latex, 12.5, COLOR) in result and _edges_empty(result[(latex, 12.5, COLOR)])
    assert launches.count("chromium") == 2          # the ordinary row, then the higher row: the formula was not kept from the first drawing
    assert not state.temporary_failures


def test_a_formula_wider_than_the_window_goes_to_the_fallback_with_a_warning_and_a_long_ordinary_one_is_drawn(document, caplog):
    launches, state = document
    wide = "+".join(rf"\frac{{{i}}}{{{i + 1}}}x^{{{i}}}" for i in range(1, 61))       # 60 terms: far beyond 1600 CSS px
    long_but_fine = "+".join(rf"\frac{{{i}}}{{{i + 1}}}" for i in range(1, 13))
    with caplog.at_level(logging.WARNING, logger="src.domain.print_pdf"):
        result = print_pdf._render_katex_artifacts([(wide, 12.5, COLOR), (long_but_fine, 12.5, COLOR)])
    assert (wide, 12.5, COLOR) not in result and wide in print_pdf._KATEX_BROKEN
    assert any("does not fit a KaTeX row" in r.getMessage() for r in caplog.records)
    assert (long_but_fine, 12.5, COLOR) in result and long_but_fine not in print_pdf._KATEX_BROKEN
    assert launches.count("chromium") == 1          # a higher row does not help a wide formula: no second drawing, the window width is not changed
    assert not state.temporary_failures
