"""Run one explicitly selected integration test with default FFmpeg input queues.

Test-only monkeypatches on parent-side argument builders. Spawned Canvas workers,
production application code and Python/OS backpressure remain unchanged.
"""
from __future__ import annotations

import argparse
import sys
import unittest
from unittest.mock import patch

from scripts.diagnose_ffmpeg_input_queues import (
    DEFAULT_QUEUE_TESTS, without_explicit_input_queue,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test", choices=DEFAULT_QUEUE_TESTS)
    args = parser.parse_args()
    from app.preview.canvas_process_stream import CanvasProcessStream
    from app.renderer.canvas_pipe import PipedCanvasStream

    changed = 0

    def wrap(original):
        def input_arguments(self):
            nonlocal changed
            result = without_explicit_input_queue(original(self))
            changed += 1
            return result
        return input_arguments

    with (
        patch.object(CanvasProcessStream, "input_arguments",
                     wrap(CanvasProcessStream.input_arguments)),
        patch.object(PipedCanvasStream, "input_arguments",
                     wrap(PipedCanvasStream.input_arguments)),
    ):
        suite = unittest.defaultTestLoader.loadTestsFromName(args.test)
        result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
    print(f"Experimental rawvideo inputs changed: {changed}", flush=True)
    return int(not result.wasSuccessful() or bool(result.skipped)
               or result.testsRun != 1 or changed == 0)


if __name__ == "__main__":
    raise SystemExit(main())
