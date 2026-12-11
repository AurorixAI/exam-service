"""One condition for every test that needs the REAL KaTeX picture (LESSONS 248): the same four things as ``print_pdf._katex_installed()``.

A machine with Chromium and node but without ``node_modules/katex`` (the GitHub runner) has no KaTeX: such a test would run and fail there, so it is skipped.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HAS_KATEX = bool(
    (ROOT / "scripts" / "render_katex_html.cjs").is_file()
    and (ROOT / "node_modules" / "katex" / "dist" / "katex.min.css").is_file()
    and (shutil.which("chromium") or shutil.which("chromium-browser"))
    and shutil.which("node")
)
needs_katex = pytest.mark.skipif(not HAS_KATEX, reason="needs node, Chromium, scripts/render_katex_html.cjs and node_modules/katex (the Linux image); not on this machine")
