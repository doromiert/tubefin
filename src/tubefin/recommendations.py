"""Local preferences and ranking for the signed-in YouTube Home feed."""

from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from tubefin.library import JsonStore
from tubefin.models import MediaItem

WEIGHTS = {
    "youtube_weight": 50,
    "topic_weight": 70,
    "creator_weight": 70,
    "learning_weight": 50,
    "discovery_weight": 50,
    "diversity_weight": 50,
    "repeat_weight": 50,
    "freshness": 0,
}
LIMITS = {
    "history": 2,
    "batch": 2,
    "min_minutes": 1440,
    "max_minutes": 1440,
    "max_days": 36500,
    **dict.fromkeys(WEIGHTS, 100),
}
DEFAULTS = {
    **WEIGHTS,
    "prompt": "",
    "preferred": "",
    "deprioritize": "",
    "creators": "",
    "only_matches": False,
    "min_minutes": 0,
    "max_minutes": 0,
    "max_days": 0,
    "history": 2,
    "personalize": True,
    "diversity": True,
    "discovery": True,
    "reduce_repeats": True,
    "keywords": "",
    "batch": 1,
    "send_feedback": True,
}


@lru_cache(maxsize=64)
def terms(text):
    return tuple(dict.fromkeys(t.strip() for t in text.casefold().split(",") if t.strip()))


def interpret_prompt(prompt: str) -> dict:
    """Extract editable rules locally. No prompt or viewing data leaves the app."""
    text = prompt.casefold().replace("’", "'")
    rules = {}

    def duration(match):
        qualifier, number, unit = match.groups()
        key = (
            "min_minutes"
            if qualifier in ("over", "longer than", "at least", "more than")
            else "max_minutes"
        )
        rules[key] = min(1440, int(number) * (60 if unit.startswith("h") else 1))
        return " "

    def age(match):
        number, unit = match.groups()
        days = {"day": 1, "week": 7, "month": 30, "year": 365}[unit]
        rules["max_days"] = min(36500, int(number or 1) * days)
        return " "

    text = re.sub(
        r"\b(?:between|from) (\d{1,4}) (?:and|to) (\d{1,4}) (minutes?|mins?|hours?|hrs?)\b",
        r"over \1 \3 under \2 \3",
        text,
    )
    text = re.sub(
        r"\b(over|under|longer than|shorter than|at least|at most|more than|less than|up to) "
        r"(\d{1,4})\s*(minutes?|mins?|m|hours?|hrs?|h)\b",
        duration,
        text,
    )
    text = re.sub(
        r"\b(?:(?:uploaded|published|posted|released) )?(?:(?:from|in|within) )?"
        r"(?:the )?(?:last|past|this) (?:(\d{1,4}) )?(day|week|month|year)s?\b",
        age,
        text,
    )
    for pattern, key, value in (
        (
            r"(?:filter out|hide|exclude|skip|no|avoid|don’t show|don't show) "
            r"(?:stuff |videos |anything )?(?:i(?:'ve)? )?(?:already )?"
            r"(?:watched|seen)(?: videos)?|(?:only )?unwatched(?: only)?",
            "history",
            2,
        ),
        (r"(?:include|allow|show) (?:already )?watched(?: videos)?", "history", 0),
        (r"(?:prefer |more )?(?:newest|recent|fresh)(?: uploads| videos)?", "freshness", 85),
        (r"(?:discover |more )?new (?:channels|creators)", "discovery_weight", 90),
        (r"only", "only_matches", True),
    ):
        text, count = re.subn(r"\b(?:" + pattern + r")\b", " ", text)
        if count:
            rules[key] = value
    buckets = {"preferred": [], "keywords": [], "deprioritize": [], "creators": []}
    target = "preferred"
    parts = re.split(
        r"\b(but not|no|avoid|exclude|without|hide|less|fewer|from|by|more|"
        r"prefer|about|including)\b",
        text,
    )
    for index, part in enumerate(parts):
        if index % 2:
            if part in ("avoid", "exclude", "no", "without", "hide", "but not"):
                target = "keywords"
            elif part in ("less", "fewer"):
                target = "deprioritize"
            elif part in ("from", "by"):
                target = "creators"
            else:
                target = "preferred"
            continue
        part = re.sub(
            r"\b(?:please|show me|give me|i want(?: to see)?|recommend|videos|"
            r"stuff|a feed|but|and also)\b",
            " ",
            part,
        )
        for phrase in re.split(r"[,;\n]|\b(?:and|or)\b", part):
            phrase = " ".join(phrase.strip(" .!?-").split())
            phrase = re.sub(r"^(?:on|of|for)\s+", "", phrase)
            if phrase:
                buckets[target].append(phrase)
    for key, values in buckets.items():
        if values:
            rules[key] = ", ".join(dict.fromkeys(values))
    if not (rules.get("preferred") or rules.get("creators")):
        rules.pop("only_matches", None)
    if "discovery_weight" in rules:
        rules.update(discovery=True, personalize=True)
    return rules


def matches(item, options):
    title = item.title.casefold()
    names = {
        item.subtitle.casefold(),
        channel(item).casefold(),
        str(item.payload.get("channel_url") or "").rstrip("/").split("/")[-1].casefold(),
    }
    names = {name.lstrip("@") for name in names if name}
    creator = any(t.lstrip("@") in names for t in terms(options["creators"]))
    return any(t in title for t in terms(options["preferred"])), creator


def age_days(item):
    published, _ = item.publication_date
    return max(0, (datetime.now(UTC).date() - published).days) if published else None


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
            if type(value) is type(default) and (
                type(value) is not int or 0 <= value <= LIMITS[key]
            ):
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
        options = self.options
        duration = item.duration_seconds
        low, high = options["min_minutes"] * 60, options["max_minutes"] * 60
        if (low or high) and (not duration or duration < low or (high and duration > high)):
            return False
        if options["max_days"]:
            age = age_days(item)
            if age is None or age > options["max_days"]:
                return False
        if options["only_matches"] and not any(matches(item, options)):
            return False
        title = item.title.casefold()
        return not any(term in title for term in terms(options["keywords"]))

    def rank(self, items):
        counts = Counter()

        def score(pair):
            index, item = pair
            name = channel(item)
            options = self.options
            value = -index / 8 * options["youtube_weight"] / 50
            topic, creator = matches(item, options)
            if topic:
                value += options["topic_weight"] / 7
            if creator:
                value += options["creator_weight"] / 7
            if any(t in item.title.casefold() for t in terms(options["deprioritize"])):
                value -= options["topic_weight"] / 7
            if options["freshness"] and (age := age_days(item)) is not None:
                value += options["freshness"] / (10 * (1 + age / 14))
            if name and self.options["diversity"]:
                value -= 4 * counts[name] * options["diversity_weight"] / 50
                counts[name] += 1
            if self.options["reduce_repeats"]:
                value -= 3 * max(0, self.skips[item.id] - 1) * options["repeat_weight"] / 50
            if self.options["personalize"]:
                affinity = self.channels[name]
                overlap = sum(self.words[t] for t in topics(item))
                value += (
                    (max(-5, min(5, affinity)) + max(-4, min(4, overlap)))
                    * options["learning_weight"]
                    / 50
                )
                if self.options["discovery"] and name and not affinity and overlap > 0:
                    value += 3 * options["discovery_weight"] / 50
            return value

        return [item for _, item in sorted(enumerate(items), key=score, reverse=True)]
