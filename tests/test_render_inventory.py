"""Keep preflight evidence separate from actual frame comparisons."""
import unittest

from app.models.source import SourceType
from tools.render_inventory import render_inventory


class RenderInventoryTests(unittest.TestCase):
    def test_source_defaults_round_trip_and_keep_expected_layer_path(self):
        report = render_inventory()
        self.assertEqual(set(report["sources"]), {kind.value for kind in SourceType})
        dynamic = {"video", "audio_visualizer", "audio_waveform", "audio_level_meter", "particle_overlay"}
        for kind, row in report["sources"].items():
            with self.subTest(source=kind):
                self.assertEqual(row["changed_fields"], [])
                self.assertTrue(set(row["component_fields"]).issubset(report["source_fields"]))
                self.assertNotIn("preflight_error", row)
                self.assertEqual(row["layers"], ["canvas", "dynamic"] if kind in dynamic else ["canvas"])
