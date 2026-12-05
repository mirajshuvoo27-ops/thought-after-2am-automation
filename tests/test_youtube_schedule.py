import unittest
from datetime import datetime, timezone

from youtube_upload import build_body, next_publish_at


class ScheduledUploadTests(unittest.TestCase):
    def test_body_is_private_and_scheduled(self):
        body = build_body({"title": "Test", "description": "Description"}, "2026-12-06T17:00:00Z")
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertEqual(body["status"]["publishAt"], "2026-12-06T17:00:00Z")

    def test_publish_at_is_required(self):
        with self.assertRaises(ValueError):
            build_body({"title": "Test"}, None)

    def test_noon_eastern_in_winter(self):
        now = datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc)
        self.assertEqual(next_publish_at("morning", now), "2026-12-06T17:00:00Z")

    def test_noon_eastern_in_summer(self):
        now = datetime(2026, 7, 6, 14, 0, tzinfo=timezone.utc)
        self.assertEqual(next_publish_at("morning", now), "2026-07-06T16:00:00Z")

    def test_late_run_moves_to_next_day(self):
        now = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
        self.assertEqual(next_publish_at("morning", now), "2026-12-07T17:00:00Z")

    def test_invalid_slot_rejected(self):
        with self.assertRaises(ValueError):
            next_publish_at("night")


if __name__ == "__main__":
    unittest.main()
