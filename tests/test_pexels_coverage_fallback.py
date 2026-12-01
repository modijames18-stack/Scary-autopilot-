"""Regression tests for combining scene-matched stock providers."""

import unittest
from unittest.mock import Mock, patch

import autopilot


WATER_TOPIC = "Water scarcity and drying rivers"


class PexelsCoverageFallbackTests(unittest.TestCase):
    def test_pexels_adds_unique_relevant_clips_even_when_pixabay_has_a_match(self):
        pixabay = Mock()
        pixabay.raise_for_status.return_value = None
        pixabay.json.return_value = {
            "hits": [{
                "id": 101,
                "tags": "groundwater well river",
                "duration": 7,
                "videos": {"large": {"url": "https://cdn.example/pixabay-water.mp4"}},
            }]
        }

        pexels = Mock()
        pexels.raise_for_status.return_value = None
        pexels.json.return_value = {
            "videos": [{
                "id": 202,
                "title": "Groundwater well river basin",
                "duration": 9,
                "video_files": [{
                    "file_type": "video/mp4",
                    "width": 1920,
                    "link": "https://cdn.example/pexels-water.mp4",
                }],
            }]
        }

        pexels_calls = []

        def fake_get(url, *args, **kwargs):
            if url == "https://pixabay.com/api/videos/":
                return pixabay
            if url == "https://api.pexels.com/videos/search":
                pexels_calls.append(kwargs)
                return pexels
            raise AssertionError("Unexpected stock provider URL")

        with patch.dict(
            "os.environ",
            {"PIXABAY_API_KEY": "test-pixabay", "PEXELS_API_KEY": "test-pexels"},
            clear=True,
        ):
            with patch("autopilot.requests.get", side_effect=fake_get):
                candidates = autopilot.find_candidates(
                    ["groundwater well river monitoring"],
                    "short",
                    720,
                    topic=WATER_TOPIC,
                    scene_text="Groundwater wells supply river basins.",
                )

        self.assertEqual(
            candidates,
            [
                ("px101", "https://cdn.example/pixabay-water.mp4", 7.0),
                ("pe202", "https://cdn.example/pexels-water.mp4", 9.0),
            ],
        )
        self.assertEqual(len(pexels_calls), 1)
        self.assertNotIn("orientation", pexels_calls[0]["params"])

    def test_pixabay_only_remains_available_without_a_pexels_key(self):
        pixabay = Mock()
        pixabay.raise_for_status.return_value = None
        pixabay.json.return_value = {
            "hits": [{
                "id": 303,
                "tags": "groundwater well river",
                "duration": 7,
                "videos": {"large": {"url": "https://cdn.example/pixabay-only.mp4"}},
            }]
        }

        with patch.dict(
            "os.environ",
            {"PIXABAY_API_KEY": "test-pixabay", "PEXELS_API_KEY": ""},
            clear=True,
        ):
            with patch("autopilot.requests.get", return_value=pixabay) as get:
                candidates = autopilot.find_candidates(
                    ["groundwater well river monitoring"],
                    "short",
                    720,
                    topic=WATER_TOPIC,
                    scene_text="Groundwater wells supply river basins.",
                )

        self.assertEqual(
            candidates,
            [("px303", "https://cdn.example/pixabay-only.mp4", 7.0)],
        )
        self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
