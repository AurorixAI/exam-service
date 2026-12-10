"""READY-1 R1-A rev3 E-2: the formulas taller than a KaTeX row are drawn again TOGETHER, not one browser start each.

The browser is a fake that knows the height of every formula (``H<css px>:<name>`` in its LaTeX) and cuts a formula at the edge of its row like the
real page does (rows are ``overflow: hidden``: the cut formula leaves ink on the edge of ITS row and none in its neighbours).  What is kept true:
  * pass 1 draws the document in ordinary batches; every clipped formula of the whole document is collected and drawn again together in rows of 256 px
    (3 per start), what is still cut goes one by one into a 512 px row, what does not fit even that goes to the fallback with a WARNING;
  * NO browser start draws a bigger screenshot than an ordinary batch (the memory rule: 6 rows x 128 px) - measured on the image: ~360 MB at this size;
  * a failing tall pack costs only its own formulas; a neighbour of a tall formula is not drawn again at all (the page script keeps rows apart).
The real-Chromium counterpart of these rules is ``test_r1e3_katex_tall_formulas.py`` (the Linux image)."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import time
import types
from pathlib import Path

import pytest

from src.domain import print_pdf, print_runtime

pytestmark = pytest.mark.time_limit(60)

COLOR = "#101B35"
ROOT = Path(print_pdf.__file__).resolve().parents[2]
SCALE = print_runtime.katex_scale()


def _formulas(heights: list[int]) -> list[tuple[str, float, str]]:
    return [(rf"H{h}:f{i}", 12.5, COLOR) for i, h in enumerate(heights)]


class TallFake:
    """node writes the rows' geometry into the page it «returns»; Chromium reads it back and draws each formula centred in its row, cut at the row."""

    def __init__(self, monkeypatch, *, node_fail_rows=(), chromium_fail_rows=()):
        self.starts: list[dict] = []          # one entry per Chromium start: rows, row_height, window height
        self.node_fail_rows, self.chromium_fail_rows = set(node_fail_rows), set(chromium_fail_rows)
        monkeypatch.setattr(print_pdf.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(print_pdf.Path, "is_file", lambda self: True)
        monkeypatch.setattr(print_runtime, "run_child", self)
        monkeypatch.setattr(print_pdf, "_KATEX_BROKEN", print_pdf._BoundedCache(100))
        monkeypatch.setattr(print_pdf, "_MATH_ARTIFACT_CACHE", print_pdf._BoundedCache(100))

    def __call__(self, cmd, **kw):
        if str(cmd[0]).endswith("node"):
            payload = json.loads(kw["input"])
            row_height = int(payload["rowHeight"])
            if row_height in self.node_fail_rows:
                raise subprocess.CalledProcessError(1, cmd)
            heights = [int(re.match(r"H(\d+):", f["latex"]).group(1)) for f in payload["formulas"]]
            meta = json.dumps({"row": row_height, "min": int(payload.get("minRows") or 0), "heights": heights})
            return types.SimpleNamespace(stdout=f"<!doctype html><head><!--failed:--><!--meta:{meta}--></head>")
        html = Path(str(cmd[-1])[len("file://"):]).read_text()      # the page node wrote (the last argument is its file:// address)
        meta = json.loads(re.search(r"<!--meta:(.*?)-->", html).group(1))
        window_height = int(re.search(r"--window-size=1600,(\d+)", " ".join(map(str, cmd))).group(1))
        shot = next(a for a in cmd if str(a).startswith("--screenshot=")).split("=", 1)[1]
        rows = max(len(meta["heights"]), meta["min"])
        assert window_height == meta["row"] * rows
        self.starts.append({"rows": rows, "row": meta["row"], "window": window_height, "formulas": len(meta["heights"])})
        if meta["row"] in self.chromium_fail_rows:
            raise subprocess.CalledProcessError(1, cmd)
        from PIL import Image, ImageDraw

        image = Image.new("RGBA", (1600 * SCALE, window_height * SCALE), (255, 255, 255, 0))
        draw = ImageDraw.Draw(image)
        for index, height in enumerate(meta["heights"]):
            top, bottom = index * meta["row"] * SCALE, (index + 1) * meta["row"] * SCALE
            middle, ink = (top + bottom) // 2, height * SCALE
            draw.rectangle((20, max(top, middle - ink // 2), 160, min(bottom - 1, middle + ink // 2)), fill=(16, 27, 53, 255))   # cut at ITS row
        image.save(shot)
        return types.SimpleNamespace(stdout=b"")


@pytest.fixture
def document(monkeypatch):
    state = print_pdf._DocumentState()
    tokens = (print_pdf._document_state.set(state), print_pdf._katex_deadline.set(time.monotonic() + 120))
    yield state
    print_pdf._katex_deadline.reset(tokens[1])
    print_pdf._document_state.reset(tokens[0])


def _starts_at(fake, row):
    return [s for s in fake.starts if s["row"] == row]


def test_all_the_tall_formulas_of_a_document_are_drawn_again_together(monkeypatch, document):
    # 24 ordinary formulas and 10 tall ones, spread over the document: 150 and 170 px fit a 256 px row, 300 does not
    heights = [60] * 34
    for position, tall in zip(range(2, 34, 3), [150, 150, 170, 170, 150, 170, 300, 300, 150, 170]):
        heights[position] = tall
    requests = _formulas(heights)
    fake = TallFake(monkeypatch)
    done = print_pdf._render_katex_artifacts(requests)
    assert set(done) == set(requests) and not document.temporary_failures
    ordinary = _starts_at(fake, print_pdf._KATEX_BATCH_ROW_HEIGHT)
    assert len(ordinary) == -(-34 // print_runtime.katex_batch_size())                  # pass 1: ordinary batches over the whole document
    assert [s["formulas"] for s in _starts_at(fake, 256)] == [3, 3, 3, 1]              # all 10 clipped ones, 3 to a start (8 of them fit 256 px) ...
    assert [s["formulas"] for s in _starts_at(fake, 512)] == [1, 1]                     # ... the two of 300 px are still cut: one by one into 512 px
    assert len(fake.starts) == len(ordinary) + 4 + 2                                    # was: one start per clipped formula = len(ordinary) + 10
    print(f"\nE-2 10 tall formulas: starts {len(fake.starts)} (was {len(ordinary) + 10})")


def test_no_start_draws_a_bigger_screenshot_than_an_ordinary_batch(monkeypatch, document):
    fake = TallFake(monkeypatch)
    print_pdf._render_katex_artifacts(_formulas([150] * 9 + [300] * 4 + [60] * 20))
    limit = print_runtime.katex_batch_size() * print_pdf._KATEX_BATCH_ROW_HEIGHT * 1600
    assert fake.starts and all(s["window"] * 1600 <= limit for s in fake.starts), [s["window"] for s in fake.starts]


def test_the_memory_rule_follows_the_batch_size(monkeypatch, document):
    monkeypatch.setenv("PRINT_KATEX_BATCH", "2")                                         # an ordinary batch of 2 rows = 256 px: tall rows go one by one
    fake = TallFake(monkeypatch)
    print_pdf._render_katex_artifacts(_formulas([150] * 4))
    assert all(s["window"] <= 2 * 128 for s in fake.starts) and [s["formulas"] for s in _starts_at(fake, 256)] == [1, 1, 1, 1]


def test_a_formula_taller_than_the_tallest_row_goes_to_the_fallback_with_a_warning(monkeypatch, document, caplog):
    fake = TallFake(monkeypatch)
    requests = _formulas([60, 700, 60])
    with caplog.at_level(logging.WARNING, logger="src.domain.print_pdf"):
        done = print_pdf._render_katex_artifacts(requests)
    assert set(done) == {requests[0], requests[2]}
    assert any("does not fit a KaTeX row" in r.getMessage() for r in caplog.records)
    assert requests[1][0] in print_pdf._KATEX_BROKEN and not document.temporary_failures   # a lasting reason: the document stays cacheable


def test_a_failing_tall_pack_costs_only_its_own_formulas(monkeypatch, document):
    fake = TallFake(monkeypatch, chromium_fail_rows={256})
    requests = _formulas([150, 60, 150, 60, 300])
    done = print_pdf._render_katex_artifacts(requests)
    assert requests[1] in done and requests[3] in done                                   # the ordinary ones are kept
    assert requests[0] not in done and requests[2] not in done                           # the pack of 256 px failed: its formulas go to the fallback
    assert document.temporary_failures == 1                                              # one passing failure (the document is not cached)
    assert requests[4] not in done and not _starts_at(fake, 512)                         # it was in the failed pack: no second try that would hang the same way


def test_the_page_script_keeps_the_rows_apart():
    """Rows are ``overflow: hidden``: a tall formula is cut at its own row, so it never leaves ink in its neighbours' rows (before E-2 those were
    «infected» and drawn again one by one - and a stray fragment of a tall formula could stay in a neighbour's picture)."""
    script = (ROOT / "scripts" / "render_katex_html.cjs").read_text(encoding="utf-8")
    row_rule = script.split(".formula-row {", 1)[1].split(".formula-row .katex", 1)[0]
    assert "overflow: hidden" in row_rule


def test_the_render_version_was_raised_for_the_new_picture():
    assert print_runtime.RENDER_REV not in {"r1-katex", "r2-katex-large", "r3-katex-lead-task"}


def _row_with_ink_at(css_from_edge: float, *, edge: str):
    """A row of 128 CSS px x 1600 whose only ink is a bar ``css_from_edge`` CSS px away from the given edge (the gap between storeys on the edge)."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (1600 * SCALE, 128 * SCALE), (0, 0, 0, 0))
    gap = round(css_from_edge * SCALE)
    box = {
        "top": (100, gap, 400, gap + 20), "bottom": (100, 128 * SCALE - gap - 20, 400, 128 * SCALE - gap - 1),
        "right": (1600 * SCALE - gap - 20, 40, 1600 * SCALE - gap - 1, 80),
    }[edge]
    ImageDraw.Draw(image).rectangle(box, fill=(16, 27, 53, 255))
    return image


BAND = round(print_pdf._KATEX_EDGE_BAND_CSS_PX * SCALE)


@pytest.mark.parametrize("edge", ["top", "bottom"])
def test_ink_a_few_pixels_from_the_row_edge_counts_as_touching_it(edge):
    assert print_pdf._touches_row_edge(_row_with_ink_at(3, edge=edge), BAND)
    assert not print_pdf._touches_row_edge(_row_with_ink_at(3, edge=edge), SCALE)       # the old one-pixel band missed it
    assert not print_pdf._touches_row_edge(_row_with_ink_at(print_pdf._KATEX_EDGE_BAND_CSS_PX + 2, edge=edge), BAND)   # free padding: no false alarm


def test_the_band_is_half_the_padding_of_the_page_row():
    script = (ROOT / "scripts" / "render_katex_html.cjs").read_text()
    padding = int(re.search(r"padding:\s*(\d+)px", script).group(1))
    assert print_pdf._KATEX_EDGE_BAND_CSS_PX * 2 == padding


def test_ink_at_the_right_edge_counts_as_wider_than_the_window():
    assert print_pdf._touches_right_edge(_row_with_ink_at(0, edge="right"), BAND)
    assert not print_pdf._touches_right_edge(_row_with_ink_at(print_pdf._KATEX_EDGE_BAND_CSS_PX + 2, edge="right"), BAND)
    assert not print_pdf._touches_right_edge(_row_with_ink_at(3, edge="top"), BAND)


def test_a_formula_cut_at_the_right_goes_to_the_fallback_at_once_without_a_higher_row(monkeypatch, document, caplog):
    TallFake(monkeypatch)
    wide = _formulas([60])[0]
    ordinary = _formulas([60])[0][0].replace("f0", "f1"), 12.5, COLOR
    # the fake draws bars at x 20..160 (nothing at the right edge): the first row asked about reports a right-edge hit, the second none
    calls = []

    def right(row, band):
        calls.append(1)
        return len(calls) == 1

    monkeypatch.setattr(print_pdf, "_touches_right_edge", right)
    with caplog.at_level(logging.WARNING, logger="src.domain.print_pdf"):
        done = print_pdf._render_katex_artifacts([wide, ordinary])
    assert set(done) == {ordinary} and wide[0] in print_pdf._KATEX_BROKEN
    assert any("does not fit a KaTeX row" in r.getMessage() for r in caplog.records)
    assert not document.temporary_failures
