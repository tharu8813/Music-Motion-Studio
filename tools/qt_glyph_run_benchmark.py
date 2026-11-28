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
from PySide6.QtGui import QFont, QImage, QPainter, QPainterPath, QTextLayout, QTextOption
from PySide6.QtWidgets import QApplication
from app.canvas.source_item import _append_glyph_run_path


def reference_append(path, run, x, y):
    raw_font = run.rawFont()
    for glyph, position in zip(run.glyphIndexes(), run.positions(), strict=False):
        outline = raw_font.pathForGlyph(glyph)
        outline.translate(x + position.x(), y + position.y())
        path.addPath(outline)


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
    cases = {}
    fixtures = {
        "repeated_latin": "Never never never let it go " * 3,
        "mixed_script": "한글 가사 한글 가사 Hello Hello مرحبا مرحبا 123",
        "varied": "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
        "short": "Now playing",
    }
    methods = {"baseline": reference_append, "candidate": _append_glyph_run_path}
    for label, text in fixtures.items():
        runs = shaped_runs(text, QFont("Arial", 24))
        indexes = [list(run.glyphIndexes()) for run in runs]
        glyphs = sum(map(len, indexes))
        expected_calls = sum(len(set(row)) for row in indexes)
        if not glyphs or any(len(set(row)) > 128 for row in indexes):
            raise AssertionError("Unexpected empty or oversized benchmark run")
        if label == "varied" and expected_calls != glyphs:
            raise AssertionError("Unique-glyph control contains repeats")
        if label == "repeated_latin" and expected_calls >= glyphs:
            raise AssertionError("Repeated fixture has no outline reuse")
        expected = assemble(runs, reference_append)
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
