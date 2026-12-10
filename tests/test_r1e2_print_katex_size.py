"""READY-1 R1-A E9: the formulae of the printed paper are drawn by KaTeX at the size of the fallback renderer, dark, and a lone fraction is not smaller than the digits.

Two groups: (1) the picture itself - needs node, Chromium and KaTeX (the Linux image of the service; skipped without them): the height of a digit,
the colour, a tall formula is not cut by its row, a batch of one formula is not blank; (2) the rules that need no browser: which formulae are set in
display style, that the fallback never sees ``\\displaystyle``, that the cache key of the paper is the one the pre-flight asked for.
"""
from __future__ import annotations

import shutil
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageFont

from src.domain import print_pdf, print_runtime

pytestmark = pytest.mark.time_limit(240)

ROOT = Path(print_pdf.__file__).resolve().parents[2]
HAS_KATEX = bool(shutil.which("node") and (shutil.which("chromium") or shutil.which("chromium-browser")) and (ROOT / "node_modules" / "katex").is_dir())
needs_katex = pytest.mark.skipif(not HAS_KATEX, reason="needs node, Chromium and KaTeX (the Linux image)")
COLOR = "#101B35"
OPTION_SIZE = print_pdf._styles()["option"].fontSize
TASK_SIZE = print_pdf.TASK_FORMULA_FONT_SIZE


def _ink_rows(png: bytes, threshold: int = 100):
    """(first, last) ink row and the contiguous runs of ink rows of a picture, in pixels."""
    alpha = Image.open(BytesIO(png)).convert("RGBA").getchannel("A").point(lambda v: 255 if v > threshold else 0)
    width, height = alpha.size
    pixels = alpha.load()
    has = [any(pixels[x, y] for x in range(width)) for y in range(height)]
    runs, start = [], None
    for y, flag in enumerate(has + [False]):
        if flag and start is None:
            start = y
        if not flag and start is not None:
            runs.append((start, y - 1))
            start = None
    return runs


def _text_digit_height_pt(size: float) -> float:
    """The height of a digit in the document font (DejaVu Sans, the font of the paper's text) at ``size`` pt."""
    path = next(p for p in print_pdf._font_candidates("DejaVuSans.ttf") if p.exists())
    font = ImageFont.truetype(str(path), 1000)
    box = font.getbbox("7")
    return (box[3] - box[1]) * size / 1000


def _katex(latex: str, size: float, *, display: bool = False):
    request = print_pdf._display_style(latex) if display else latex
    artifact = print_pdf._render_katex_artifacts([(request, size, COLOR), (r"\mathrm{x}", size, COLOR)]).get((request, size, COLOR))
    assert artifact is not None, latex
    return artifact


@needs_katex
@pytest.mark.parametrize("size", [OPTION_SIZE, TASK_SIZE])
def test_a_digit_of_a_formula_is_as_tall_as_a_digit_of_the_text(size):
    artifact = _katex("7", size)
    digit_pt = (lambda runs: (runs[0][1] - runs[0][0] + 1) * 72 / print_pdf._katex_raster_dpi())(_ink_rows(artifact.png))
    wanted = _text_digit_height_pt(size)
    print(f"\nE9 size {size}: digit of KaTeX {digit_pt:.2f} pt, digit of the text {wanted:.2f} pt, {digit_pt / wanted:.0%}")
    assert digit_pt >= 0.95 * wanted


@needs_katex
def test_a_lone_fraction_has_digits_as_tall_as_the_text_not_smaller():
    artifact = _katex(r"\frac{3}{8}", OPTION_SIZE, display=True)
    runs = _ink_rows(artifact.png)
    assert len(runs) >= 3, runs                              # numerator, the bar, denominator
    numerator_pt = (runs[0][1] - runs[0][0] + 1) * 72 / print_pdf._katex_raster_dpi()
    assert numerator_pt >= 0.95 * _text_digit_height_pt(OPTION_SIZE)
    inline = _ink_rows(_katex(r"\frac{3}{8}", OPTION_SIZE).png)
    assert (inline[0][1] - inline[0][0]) < (runs[0][1] - runs[0][0])   # inside a line of text the fraction stays in the line style


@needs_katex
def test_the_formula_is_as_dark_as_the_text():
    artifact = _katex("1234567890", OPTION_SIZE)
    image = Image.open(BytesIO(artifact.png)).convert("RGBA")
    ink = [px for px in image.getdata() if px[3] >= 250]
    assert ink and all(max(abs(a - b) for a, b in zip(px[:3], (0x10, 0x1B, 0x35))) <= 2 for px in ink)             # the colour of the text, not a grey
    alphas = [px[3] for px in image.getdata() if px[3] > 0]
    assert sum(alphas) / len(alphas) >= 195                                    # the fallback renderer: 209-218, the light KaTeX of a264e36: 187


@needs_katex
@pytest.mark.parametrize("latex, margin", [
    (r"\begin{cases}\frac{x}{2}+\frac{y}{3}=1\\\frac{x}{4}-\frac{y}{5}=2\\\frac{z}{6}=\frac{1}{7}\end{cases}", 12),          # a system of three rows with fractions
    (r"\begin{cases}\frac{x}{2}+\frac{y}{3}=1\\\frac{x}{4}-\frac{y}{5}=2\\\frac{z}{6}=\frac{1}{7}\\w=1\end{cases}", 1),     # four rows: the limit - still whole
    (r"\sqrt{\frac{\frac{1}{2}+\frac{3}{4}}{\frac{5}{6}}}", 12),                                                                  # a fraction in a fraction under a root
    (r"\frac{1}{1+\frac{1}{1+\frac{1}{x}}}", 12),
])
def test_a_tall_formula_is_not_cut_by_its_row(monkeypatch, latex, margin):
    rows = []
    real = print_pdf._crop_transparent_math_png
    monkeypatch.setattr(print_pdf, "_crop_transparent_math_png", lambda png: (rows.append(png), real(png))[1])
    _katex(latex, TASK_SIZE, display=True)
    row = Image.open(BytesIO(rows[0])).convert("RGBA").getchannel("A")
    width, height = row.size
    assert height == print_pdf._KATEX_BATCH_ROW_HEIGHT * print_runtime.katex_scale()
    # the first and the last pixel rows are empty (a cut formula has ink in them); ``margin`` more free rows above and below it
    assert row.crop((0, 0, width, margin)).getbbox() is None and row.crop((0, height - margin, width, height)).getbbox() is None


@needs_katex
def test_the_last_formula_of_a_document_alone_in_its_batch_is_not_blank():
    artifact = print_pdf._render_katex_artifacts([(r"\frac{1}{2}", OPTION_SIZE, COLOR)])[(r"\frac{1}{2}", OPTION_SIZE, COLOR)]
    runs = _ink_rows(artifact.png)
    assert runs and artifact.height < 40          # a blank row was not cropped: the picture was the whole row (84 pt) before


# ── no browser ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_render_version_of_the_cached_pdf_changed():
    assert print_runtime.RENDER_REV != "r1-katex"


def test_the_batch_leaves_the_memory_margin():
    assert print_runtime.DEFAULT_KATEX_BATCH == 6 and print_pdf._KATEX_BATCH_ROW_HEIGHT == 128 and print_pdf.KATEX_PRINT_SCALE == 1.38


@pytest.mark.parametrize("value, flags", [
    (r"$\frac{1}{2}$", [True]),                              # a formula alone: display
    (r"$$\frac{1}{2}$$", [True]),
    (r"Найдите $\frac{1}{2}$ от числа", [False]),            # inside a line of text: the line style
    (r"Решите:$$\frac{1}{2}+x$$ и $\sqrt{x}$", [True, False]),
])
def test_which_formulae_are_set_in_display_style(value, flags):
    assert [flag for kind, _, flag in print_pdf._math_parts(value) if kind == "math"] == flags


def test_the_prewarm_asks_for_the_formula_the_page_draws():
    for value in (r"$\frac{1}{2}$", r"Найдите $\frac{1}{2}$ от числа"):
        asked = [r[0] for r in print_pdf._formula_requests_from_value(value, font_size=12.5, color=COLOR)]
        display = print_pdf._math_parts(value)[0][2] if print_pdf._math_parts(value)[0][0] == "math" else print_pdf._math_parts(value)[1][2]
        assert asked == [print_pdf._display_style(r"\frac{1}{2}") if display else r"\frac{1}{2}"]


def test_a_system_is_set_in_its_display_form_and_the_switch_is_not_doubled():
    system = r"\begin{cases}\frac{x}{2}=1\\x-y=0\end{cases}"
    shown = print_pdf._display_style(system)
    assert shown == system.replace("{cases}", "{dcases}") and print_pdf._display_style(shown) == shown and print_pdf._plain_style(shown) == system
    once = print_pdf._display_style(r"\frac{1}{2}")
    assert once.startswith("\\displaystyle ") and print_pdf._display_style(once) == once and print_pdf._plain_style(once) == r"\frac{1}{2}"


def test_the_fallback_renderer_never_sees_the_display_switch(monkeypatch):
    seen = []
    monkeypatch.setattr(print_pdf, "_render_katex_artifact", lambda formula, size, color: seen.append(formula))
    monkeypatch.setattr(print_pdf, "_MATH_ARTIFACT_CACHE", print_pdf._BoundedCache(10))
    plain = print_pdf._render_math_artifact(r"\frac{3}{8}", 10.6, COLOR)
    lone = print_pdf._render_math_artifact(r"\frac{3}{8}", 10.6, COLOR, display=True)
    assert seen == [r"\frac{3}{8}", "\\displaystyle \\frac{3}{8}"]               # KaTeX is asked in display style ...
    if plain is not None:                                                         # ... and MathText draws the same picture as before (no \displaystyle in it)
        assert lone is not None and lone.png == plain.png
