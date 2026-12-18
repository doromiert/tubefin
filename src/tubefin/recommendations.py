"""Local preferences and ranking for the signed-in YouTube Home feed."""

from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tubefin.library import JsonStore
from tubefin.models import MediaItem

DEFAULTS = {
    "history": 2,
    "personalize": True,
    "diversity": True,
    "discovery": True,
    "reduce_repeats": True,
    "keywords": "",
    "batch": 1,
    "send_feedback": True,
}


def channel(item: MediaItem) -> str:
    return str(
        item.payload.get("channel_id")
        or item.payload.get("channel_url")
        or (item.subtitle if item.subtitle.casefold() != "youtube" else "")
    ).rstrip("/")


def topics(item):
    return set(re.findall(r"[^\W\d_]{4,}", item.title.casefold())) - {
        "from",
        "with",
        "this",
        "that",
        "what",
        "your",
        "about",
        "have",
        "will",
        "video",
    }


class Recommendations:
    def __init__(self, directory: Path | None = None):
        self.store = JsonStore("recommendations.json", directory)
        self.writer = ThreadPoolExecutor(1, thread_name_prefix="feed-save")
        data = self.store.load({})
        if not isinstance(data, dict):
            data = {}
        self.options = DEFAULTS.copy()
        for key, default in DEFAULTS.items():
            value = data.get(key)
            if type(value) is type(default) and (type(value) is not int or 0 <= value <= 2):
                self.options[key] = value
        for key in ("history_ids", "finished", "dismissed"):
            values = data.get(key)
            setattr(
                self,
                key,
                {v for v in values if isinstance(v, str)} if isinstance(values, list) else set(),
            )
        for key in ("blocked", "skips", "channels", "words"):
            values = data.get(key)
            kind = str if key == "blocked" else int
            setattr(
                self,
                key,
                Counter({k: v for k, v in values.items() if type(v) is kind})
                if isinstance(values, dict)
                else Counter(),
            )
        self.passed = set()

    def save(self):
        state = dict(self.options)
        for key in (
            "history_ids",
            "finished",
            "dismissed",
            "blocked",
            "skips",
            "channels",
            "words",
        ):
            state[key] = getattr(self, key).copy()

        def write():
            for key in ("history_ids", "finished", "dismissed"):
                state[key] = sorted(state[key])
            self.store.save(state)

        return self.writer.submit(write)

    def watch(self, item, completed=False):
        if item.source != "youtube" or not item.id:
            return False
        new = item.id not in self.history_ids
        self.history_ids.add(item.id)
        self.skips.pop(item.id, None)
        if completed and item.id not in self.finished:
            self.finished.add(item.id)
            if self.options["personalize"]:
                self.learn(item, 1)
            return True
        return new

    def learn(self, item, weight):
        if name := channel(item):
            self.channels[name] += weight
        for word in topics(item):
            self.words[word] += weight

    def dismiss(self, item):
        if item.id not in self.dismissed and self.options["personalize"]:
            self.learn(item, -2)
        self.dismissed.add(item.id)

    def pass_over(self, items):
        if not self.options["reduce_repeats"]:
            return False
        changed = False
        for item in items:
            if item.id not in self.passed and item.id not in self.history_ids:
                self.passed.add(item.id)
                self.skips[item.id] = min(5, self.skips[item.id] + 1)
                changed = True
        if len(self.skips) > 5000:
            self.skips = Counter(dict(list(self.skips.items())[-5000:]))
        return changed

    def allows(self, item, marked=False):
        mode = self.options["history"]
        if mode and (marked or item.id in self.finished):
            return False
        if mode == 2 and item.id in self.history_ids:
            return False
        if item.id in self.dismissed or channel(item) in self.blocked:
            return False
        title = item.title.casefold()
        return not any(
            term.strip() in title
            for term in self.options["keywords"].casefold().split(",")
            if term.strip()
        )

    def rank(self, items):
        counts = Counter()

        def score(pair):
            index, item = pair
            name = channel(item)
            value = -index / 8
            if name and self.options["diversity"]:
                value -= 4 * counts[name]
                counts[name] += 1
            if self.options["reduce_repeats"]:
                value -= 3 * max(0, self.skips[item.id] - 1)
            if self.options["personalize"]:
                affinity = self.channels[name]
                overlap = sum(self.words[t] for t in topics(item))
                value += max(-5, min(5, affinity)) + max(-4, min(4, overlap))
                if self.options["discovery"] and name and not affinity and overlap > 0:
                    value += 3
            return value

        return [item for _, item in sorted(enumerate(items), key=score, reverse=True)]
