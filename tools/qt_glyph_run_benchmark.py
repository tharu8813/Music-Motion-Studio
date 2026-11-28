"""Compare cold glyph-path assembly using already shaped Qt glyph runs."""
from __future__ import annotations

import argparse
import hashlib
import json
from math import ceil, floor
import os
from pathlib import Path
from statistics import median
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QFont, QFontDatabase, QImage, QPainter, QPainterPath, QRawFont, QTextLayout, QTextOption
from PySide6.QtWidgets import QApplication
from app.canvas.source_item import _append_glyph_run_path


def reference_append(path, run, x, y):
    raw_font = run.rawFont()
    for glyph, position in zip(run.glyphIndexes(), run.positions(), strict=False):
        outline = raw_font.pathForGlyph(glyph)
        outline.translate(x + position.x(), y + position.y())
        path.addPath(outline)


UNIQUE_LATIN = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"


def benchmark_font():
    """Require a real font, not repeated .notdef glyphs from headless fallback."""
    registered = []
    if os.name == "nt":
        root = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        for name in ("arial.ttf", "segoeui.ttf", "malgun.ttf", "tahoma.ttf"):
            file = root / name
            if file.is_file():
                font_id = QFontDatabase.addApplicationFont(str(file))
                if font_id >= 0:
                    registered.extend(QFontDatabase.applicationFontFamilies(font_id))
    families = list(dict.fromkeys(["Arial", "Segoe UI", *registered,
                                  *QFontDatabase.families()]))
    for family in families:
        font = QFont(family, 24)
        raw = QRawFont.fromFont(font)
        if not raw.isValid():
            continue
        glyphs = list(raw.glyphIndexesForString(UNIQUE_LATIN))
        if (len(glyphs) == len(UNIQUE_LATIN) and all(glyphs)
                and len(set(glyphs)) == len(glyphs)
                and not raw.pathForGlyph(glyphs[0]).isEmpty()):
            print(json.dumps({"font_preflight": {
                "requested_family": family, "raw_family": raw.familyName(),
                "registered_families": registered, "platform": QApplication.platformName(),
                "distinct_latin_glyphs": len(set(glyphs)),
            }}), flush=True)
            return font
    raise RuntimeError("No usable font with distinct Latin glyphs; benchmark cannot measure glyph reuse")


def shaped_runs(text, font, width=1200):
    layout = QTextLayout(text, font)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(option)
    layout.beginLayout()
    runs, covered, y = [], 0, 0.0
    try:
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            line.setPosition(QPointF(0, y))
            if line.textStart() != covered or line.textLength() <= 0:
                raise AssertionError("Unexpected QTextLayout coverage")
            covered += line.textLength()
            y += line.height()
            runs.extend(line.glyphRuns())
    finally:
        layout.endLayout()
    if covered != len(text.encode("utf-16-le")) // 2:
        raise AssertionError("Fixture was not shaped in full")
    return tuple(runs)


def assemble(runs, append):
    path = QPainterPath()
    for run in runs:
        append(path, run, 12.25, 13.75)
    return path


def pixels(path):
    bounds = path.boundingRect()
    left = min(0, floor(bounds.left()) - 2)
    top = min(0, floor(bounds.top()) - 2)
    width = max(1, ceil(bounds.right()) - left + 2)
    height = max(1, ceil(bounds.bottom()) - top + 2)
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(-left, -top)
        painter.fillPath(path, Qt.GlobalColor.white)
    finally:
        painter.end()
    return bytes(image.constBits())


def run(rounds):
    app = QApplication.instance() or QApplication([])
    font = benchmark_font()
    cases = {}
    fixtures = {
        "repeated_latin": "Never never never let it go " * 3,
        "mixed_script": "한글 가사 한글 가사 Hello Hello مرحبا مرحبا 123",
        "varied": UNIQUE_LATIN,
        "short": "Now playing",
        "short_repeat": "ha ha ha",
        "boundary_repeat": "ABCDABCDABCDABCD",
        "low_repeat": "ABCDEFGHIJKLMNOPABCDE",
    }
    methods = {"baseline": reference_append, "candidate": _append_glyph_run_path}
    for label, text in fixtures.items():
        runs = shaped_runs(text, font)
        indexes = [list(run.glyphIndexes()) for run in runs]
        glyphs = sum(map(len, indexes))
        def cache_selected(row):
            return len(row) >= 16 and len(set(row)) * 2 <= len(row)
        expected_calls = sum(len(set(row)) if cache_selected(row) else len(row)
                             for row in indexes)
        font_runs = [{"family": run.rawFont().familyName(),
                      "glyphs": len(row), "distinct": len(set(row)),
                      "missing": row.count(0), "cache_selected": cache_selected(row)}
                     for run, row in zip(runs, indexes, strict=True)]
        print(json.dumps({"fixture_preflight": label, "font_runs": font_runs}), flush=True)
        if any(0 in row for row in indexes):
            raise RuntimeError(f"Missing glyphs in {label}; cannot measure valid text")
        if not glyphs or any(len(set(row)) > 128 for row in indexes):
            raise AssertionError("Unexpected empty or oversized benchmark run")
        if label == "varied" and sum(len(set(row)) for row in indexes) != glyphs:
            raise AssertionError("Unique-glyph control contains repeats")
        if label in ("repeated_latin", "boundary_repeat") and expected_calls >= glyphs:
            raise AssertionError("Repeated fixture has no outline reuse")
        if label in ("short", "short_repeat", "low_repeat", "varied") and expected_calls != glyphs:
            raise AssertionError("Direct-path control unexpectedly selected caching")
        expected = assemble(runs, reference_append)
        if expected.isEmpty():
            raise AssertionError(f"Empty glyph outline: {label}")
        expected_pixels = pixels(expected)
        for method in methods.values():
            candidate = assemble(runs, method)
            if candidate != expected or pixels(candidate) != expected_pixels:
                raise AssertionError(f"Glyph geometry or pixels differ: {label}")
        samples = {name: [] for name in methods}
        for i in range(rounds):
            order = ("baseline", "candidate", "candidate", "baseline")
            if i % 2:
                order = ("candidate", "baseline", "baseline", "candidate")
            for name in order:
                started = perf_counter()
                for _ in range(40):
                    path = assemble(runs, methods[name])
                elapsed = perf_counter() - started
                if path != expected:
                    raise AssertionError(f"Path changed: {label}")
                samples[name].append(elapsed * 1000 / 40)
        result = {name: {"median_ms": median(values), "samples_ms": values}
                  for name, values in samples.items()}
        result["pixel_sha256"] = hashlib.sha256(expected_pixels).hexdigest()
        result["glyphs"] = glyphs
        result["runs"] = len(runs)
        result["text_utf16_units"] = len(text.encode("utf-16-le")) // 2
        result["expected_baseline_outline_calls"] = glyphs
        result["expected_candidate_outline_calls"] = expected_calls
        result["outline_calls_saved"] = glyphs - expected_calls
        result["font_runs"] = font_runs
        cases[label] = result
        print(json.dumps({label: result}), flush=True)
    return {"scope": "Qt already-shaped glyph path assembly only; no shaping, full Canvas, GPU or export timing.",
            "rounds": rounds, "cases": cases}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 20:
        parser.error("Use 1..20 rounds")
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(run(args.rounds), stream, indent=2)
