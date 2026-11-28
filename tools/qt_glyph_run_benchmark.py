"""Compare cold glyph-path assembly using already shaped Qt glyph runs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QImage, QPainter, QPainterPath, QTextLayout
from PySide6.QtWidgets import QApplication
from app.canvas.source_item import _append_glyph_run_path


def reference_append(path, run, x, y):
    raw_font = run.rawFont()
    for glyph, position in zip(run.glyphIndexes(), run.positions(), strict=False):
        outline = raw_font.pathForGlyph(glyph)
        outline.translate(x + position.x(), y + position.y())
        path.addPath(outline)


def shaped_runs(text, font):
    layout = QTextLayout(text, font)
    layout.beginLayout()
    line = layout.createLine()
    line.setLineWidth(2000)
    layout.endLayout()
    return tuple(line.glyphRuns())


def assemble(runs, append):
    path = QPainterPath()
    for run in runs:
        append(path, run, 12.25, 13.75)
    return path


def pixels(path):
    image = QImage(2048, 160, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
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
        result["glyphs"] = sum(len(run.glyphIndexes()) for run in runs)
        result["runs"] = len(runs)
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
