import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tubefin.config import ConfigStore
from tubefin.services import RecommendationFeed, YouTubeService


class RecommendationFeedTests(unittest.TestCase):
    def test_continuation_is_one_lazy_extraction_and_only_real_end_exhausts(self):
        with tempfile.TemporaryDirectory() as directory:
            cookie = Path(directory) / "snapshot"
            cookie.write_text("# Netscape HTTP Cookie File\n")
            service = YouTubeService(cookie_file=cookie)
            consumed = []

            def entries():
                for i in range(100):
                    consumed.append(i)
                    yield {"id": str(i), "title": "Video", "timestamp": 1704067200}

            client = MagicMock()
            client.__enter__.return_value = client
            client.extract_info.side_effect = [
                {
                    "_type": "url",
                    "url": "https://www.youtube.com/feed/recommended",
                    "ie_key": "YoutubeTab",
                },
                {"entries": entries()},
            ]
            with (
                patch.object(service, "_export_browser_cookies", return_value=str(cookie)),
                patch("yt_dlp.YoutubeDL", return_value=client) as downloader,
            ):
                feed = RecommendationFeed(service)
                first, done = feed.read_page(36)
                self.assertFalse(done)
                self.assertEqual(len(consumed), 36)
                options = downloader.call_args.args[0]
                self.assertTrue(options["extractor_args"]["youtubetab"]["approximate_date"])
                self.assertTrue(first[0].publication_label.startswith("1 "))
                second, done = feed.read_page(36)
                self.assertFalse(done)
                self.assertEqual(second[0].id, "36")
                last, done = feed.read_page(36)
                self.assertTrue(done)
                self.assertEqual(len(first + second + last), 100)
                self.assertEqual(client.extract_info.call_count, 2)
            self.assertFalse(cookie.exists())

    def test_cancel_prevents_further_extraction(self):
        service = YouTubeService()
        with patch.object(service, "_export_browser_cookies") as export:
            feed = RecommendationFeed(service)
            feed.cancel()
            self.assertEqual(feed.read_page(), ([], False))
            export.assert_not_called()

    def test_scaling_settings_round_trip_and_invalid_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            config = ConfigStore()
            config.path = Path(directory) / "config.json"
            config.directory = Path(directory)
            self.assertEqual(config.load_player_settings()["scaling_mode"], "default")
            config.save_player_settings(scaling_mode="nearest")
            self.assertEqual(config.load_player_settings()["scaling_mode"], "nearest")
            config.save_player_settings(scaling_mode="invalid")
            self.assertEqual(config.load_player_settings()["scaling_mode"], "default")
