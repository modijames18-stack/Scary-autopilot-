"""Tests for retaining episode review evidence when generation fails safely."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import autopilot


class EpisodeReviewFailureTests(unittest.TestCase):
    def test_failure_manifest_preserves_script_sources_and_captions(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            (work / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nFACT: test\n", encoding="utf-8")
            meta = {
                "title": "A River Under Pressure",
                "topic": "Water scarcity and drying rivers",
                "description": "An evidence-led water investigation.",
                "narration": "FACT: UN-Water reports water stress. FORECAST: Some basins may face pressure. WHAT-IF: Imagine a hypothetical dry season. SOLUTIONS: Monitor aquifers and repair leaks. What should communities do?",
                "sources": [{
                    "title": "UN-Water",
                    "url": "https://www.unwater.org/water-facts/water-scarcity",
                    "supports": "Water scarcity and water stress.",
                }],
                "visual_scenes": [{
                    "text": "Reservoir levels are measured by local agencies.",
                    "keywords": ["reservoir monitoring", "water gauges"],
                }],
                "visual_clip_audit": [{
                    "scene": 1,
                    "status": "failed",
                    "failure": "No suitable footage",
                    "matched_clip_count": 0,
                }],
            }
            with patch.object(autopilot, "WORK", work):
                path = autopilot.write_episode_review_manifest(
                    meta, "short", 12.5, None,
                    failure="No suitable footage for scene 1",
                    failed_stage="scene footage and rendering",
                )
            manifest = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["outcome"], "generation_failed")
            self.assertEqual(manifest["failed_stage"], "scene footage and rendering")
            self.assertIn("No suitable footage", manifest["failure"])
            self.assertEqual(manifest["narration"], meta["narration"])
            self.assertEqual(manifest["sources"], meta["sources"])
            self.assertEqual(manifest["captions_file"], "captions.srt")
            self.assertIsNone(manifest["video_file"])
            self.assertEqual(manifest["visual_clip_audit"], meta["visual_clip_audit"])

    def test_build_video_records_scene_with_no_matching_clips(self):
        meta = {
            "topic": "Water scarcity and drying rivers",
            "visual_scenes": [{
                "text": "A river gauge measures falling water levels.",
                "keywords": ["river gauge", "water monitoring"],
            }],
        }
        with patch.object(autopilot, "fetch_clips", return_value=([], [])):
            with self.assertRaisesRegex(RuntimeError, "No unused stock footage"):
                autopilot.build_video("short", meta, 10.0)
        audit = meta["visual_clip_audit"]
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["status"], "failed")
        self.assertEqual(audit[0]["matched_clip_count"], 0)
        self.assertIn("river gauge", audit[0]["searches"][0])
        self.assertGreater(audit[0]["required_coverage_seconds"], 10.0)

    def test_build_video_records_partial_coverage_and_source_ids(self):
        meta = {
            "topic": "Water scarcity and drying rivers",
            "visual_scenes": [{
                "text": "A river gauge measures falling water levels.",
                "keywords": ["river gauge", "water monitoring"],
            }],
        }
        clip_records = [{
            "source_id": "px-clip-1",
            "provider": "pixabay",
            "duration_seconds": 7.0,
            "search_keywords": ["river gauge"],
        }]

        def short_coverage(*args, used_ids=None, **kwargs):
            if used_ids is not None:
                used_ids.add("px-clip-1")
            return [("clip.mp4", 7.0)], clip_records

        with patch.object(autopilot, "fetch_clips", side_effect=short_coverage):
            with self.assertRaisesRegex(RuntimeError, "Only 7.0s of unique"):
                autopilot.build_video("short", meta, 10.0)
        audit = meta["visual_clip_audit"]
        self.assertEqual(audit[0]["status"], "failed")
        self.assertEqual(audit[0]["source_ids"], ["px-clip-1"])
        self.assertEqual(audit[0]["available_duration_seconds"], 7.0)
        self.assertGreater(audit[0]["required_coverage_seconds"], 10.0)


if __name__ == "__main__":
    unittest.main()
