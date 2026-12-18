import tempfile
import unittest
from pathlib import Path

from tubefin.models import MediaItem
from tubefin.recommendations import Recommendations, channel


def video(key, creator="Channel", title="Example"):
    return MediaItem(str(key), title, creator, source="youtube", payload={"channel_id": creator})


class RecommendationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.feed = Recommendations(self.root)
        self.addCleanup(self.feed.writer.shutdown)

    def test_history_modes_and_persistence_beyond_resume_limit(self):
        feed = self.feed
        for index in range(600):
            feed.watch(video(index))
        feed.watch(video(2), True)
        feed.save().result()
        restored = Recommendations(self.root)
        self.assertFalse(restored.allows(video(0)))
        restored.options["history"] = 1
        self.assertTrue(restored.allows(video(0)))
        self.assertFalse(restored.allows(video(2)))
        restored.options["history"] = 0
        self.assertTrue(restored.allows(video(2), True))
        self.assertFalse(feed.watch(MediaItem("601", "Other", source="jellyfin"), True))
        self.assertTrue(feed.allows(video(601)))

    def test_explicit_filters_survive_restart_independently_of_history(self):
        feed = self.feed
        feed.options.update(history=0, keywords="  FoO bar , NEWS, ")
        feed.dismiss(video(1))
        feed.blocked[channel(video(2, "B"))] = "B"
        feed.save().result()
        restored = Recommendations(self.root)
        self.assertFalse(restored.allows(video(1)))
        self.assertFalse(restored.allows(video(3, "B")))
        self.assertFalse(restored.allows(video(4, title="Latest News")))
        self.assertFalse(restored.allows(video(5, title="The foo bar show")))
        self.assertTrue(restored.allows(video(6)))

    def test_diversity_discovery_and_learning(self):
        feed = self.feed
        a, b, c = video(1), video(2), video(3, "New", "Robotics")
        self.assertEqual(feed.rank([a, b, c]), [a, c, b])
        feed.options["diversity"] = False
        self.assertEqual(feed.rank([a, b, c]), [a, b, c])
        feed.watch(video(4, title="Robotics"), True)
        self.assertEqual(feed.rank([a, c]), [c, a])
        feed.options["discovery"] = False
        self.assertEqual(feed.rank([a, c]), [a, c])
        feed.dismiss(video(5, "Channel", "Something"))
        self.assertEqual(feed.rank([a, c]), [c, a])
        feed.options["personalize"] = False
        self.assertEqual(feed.rank([a, c]), [a, c])

    def test_repeat_penalty_requires_two_distinct_feeds(self):
        feed = self.feed
        a, b = video(1), video(2, "Other")
        feed.pass_over([a])
        feed.pass_over([a])
        self.assertEqual(feed.rank([a, b]), [a, b])
        feed.passed.clear()
        feed.pass_over([a])
        self.assertEqual(feed.rank([a, b]), [b, a])
        feed.options["reduce_repeats"] = False
        self.assertEqual(feed.rank([a, b]), [a, b])
