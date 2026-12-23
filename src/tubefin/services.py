from __future__ import annotations

import hashlib
import http.cookiejar
import importlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tubefin.models import (
    AudioTrack,
    Availability,
    ChannelDetails,
    Comment,
    CommentPage,
    JellyfinSession,
    MediaItem,
    MediaSection,
    ResolvedStream,
    SponsorSegment,
    StreamVariant,
    SubtitleTrack,
    VideoChapter,
    VideoDetails,
    YouTubeBrowserSession,
)


class ServiceError(RuntimeError):
    pass


class NoPlayableStreamError(ServiceError):
    """The extractor returned metadata but no working audio/video combination."""


class ContentUnavailableError(ServiceError):
    def __init__(self, message: str, availability: Availability) -> None:
        super().__init__(message)
        self.availability = availability


class ChannelAvatarCache:
    """Persistent channel-URL -> avatar-image-URL map shared across the UI.

    One store backs the channel page, subscription filters, and every video
    card, so a channel's avatar is resolved at most once and survives restarts.
    """

    def __init__(self) -> None:
        cache_root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        self.path = cache_root / "tubefin" / "channel-avatars.json"
        self._lock = threading.Lock()
        self._resolved: dict[str, str] = {}
        self._missing: set[str] = set()
        with suppress(OSError, ValueError):
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._resolved = {str(k): str(v) for k, v in data.items() if v}

    @staticmethod
    def key(channel_url: str) -> str:
        return (channel_url or "").rstrip("/")

    def get(self, channel_url: str) -> str | None:
        return self._resolved.get(self.key(channel_url))

    def known_missing(self, channel_url: str) -> bool:
        return self.key(channel_url) in self._missing

    def put(self, channel_url: str, avatar_url: str | None) -> None:
        key = self.key(channel_url)
        if not key:
            return
        with self._lock:
            if avatar_url:
                if self._resolved.get(key) == avatar_url:
                    return
                self._resolved[key] = avatar_url
                self._missing.discard(key)
                self._save_locked()
            else:
                self._missing.add(key)

    def _save_locked(self) -> None:
        with suppress(OSError):
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._resolved), encoding="utf-8")
            tmp.replace(self.path)


class YouTubeService:
    # The fast resolver must stay fast: when an in-process attempt exceeds
    # this budget, further fallbacks are skipped so the playback race is left
    # to the reliable resolver instead of a second slow contender.
    FAST_ATTEMPT_BUDGET_SECONDS = 2.0
    FAST_TOTAL_BUDGET_SECONDS = 1.5

    PERSONAL_FEEDS = {
        "home": "https://www.youtube.com/",
        "subscriptions": "https://www.youtube.com/feed/subscriptions",
        "liked": "https://www.youtube.com/playlist?list=LL",
        "history": "https://www.youtube.com/feed/history",
        "watch_later": "https://www.youtube.com/playlist?list=WL",
    }

    def __init__(self, browser: str = "", *, cookie_file: Path | None = None) -> None:
        self.executable = shutil.which("yt-dlp")
        self.cookie_file = cookie_file
        self.browser = "tubefin" if cookie_file and cookie_file.exists() else browser
        self.max_height = 1080
        self.avatar_cache = ChannelAvatarCache()
        self._avatar_locks: dict[str, threading.Lock] = {}
        self._avatar_locks_guard = threading.Lock()
        self.cookie_snapshot_directory = tempfile.TemporaryDirectory(
            prefix="tubefin-youtube-cookies-"
        )
        self.cookie_snapshot_path = (
            Path(self.cookie_snapshot_directory.name) / "cookies.txt"
        )
        self.cookie_snapshot_path.write_text(
            "# Netscape HTTP Cookie File\n", encoding="utf-8"
        )
        self.cookie_snapshot_path.chmod(0o600)
        # mpv's yt-dlp hook writes back to its cookie path on exit. Give it
        # a disposable file and refresh it only after account verification.
        self.player_cookies = self.cookie_snapshot_path.with_name("player.txt")
        self.cookie_snapshot_lock = threading.Lock()
        self.cookie_snapshot_ready = False
        self.cookie_snapshot_browser = ""
        self.cookie_snapshot_generation = 0
        self.fast_resolver_status = "not used"

    @property
    def available(self) -> bool:
        return self.executable is not None

    @staticmethod
    def video_id_from_url(value: str) -> str | None:
        value = value.strip()
        if not value:
            return None
        if "://" not in value and value.startswith(
            ("youtube.com/", "www.youtube.com/", "m.youtube.com/", "youtu.be/")
        ):
            value = f"https://{value}"
        try:
            parsed = urllib.parse.urlparse(value)
        except ValueError:
            return None
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        video_id = ""
        if host == "youtu.be":
            video_id = parsed.path.strip("/").split("/", 1)[0]
        elif host == "youtube.com" or host.endswith(".youtube.com"):
            video_id = urllib.parse.parse_qs(parsed.query).get("v", [""])[0]
            if not video_id:
                parts = parsed.path.strip("/").split("/")
                if len(parts) >= 2 and parts[0] in {"embed", "live", "shorts"}:
                    video_id = parts[1]
        return video_id if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else None

    @staticmethod
    def playlist_id_from_url(value: str) -> str | None:
        value = value.strip()
        if not value:
            return None
        if "://" not in value and value.startswith(
            ("youtube.com/", "www.youtube.com/", "m.youtube.com/", "youtu.be/")
        ):
            value = f"https://{value}"
        try:
            parsed = urllib.parse.urlparse(value)
        except ValueError:
            return None
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        if host != "youtu.be" and host != "youtube.com" and not host.endswith(
            ".youtube.com"
        ):
            return None
        playlist_id = urllib.parse.parse_qs(parsed.query).get("list", [""])[0]
        return playlist_id or None

    @classmethod
    def item_from_uri(cls, uri: str) -> MediaItem:
        uri = uri.strip()
        scheme, separator, target = uri.partition(":")
        if separator and scheme.casefold() == "tubefin":
            uri = target.lstrip("/")
            # GFile canonicalizes opaque tubefin:https:// links as /https:/.
            if uri.startswith(("https:/", "http:/")):
                nested_scheme, _, nested_path = uri.partition(":")
                uri = nested_scheme + "://" + nested_path.lstrip("/")
            if uri.startswith("watch?"):
                uri = "www.youtube.com/" + uri
            if not uri.startswith(("https://", "http://")):
                uri = "https://" + uri
        try:
            if urllib.parse.urlsplit(uri).scheme not in {"http", "https"}:
                raise ValueError
            video_id = cls.video_id_from_url(uri)
            if video_id:
                return MediaItem(
                    id=video_id,
                    title="YouTube video",
                    subtitle="YouTube",
                    source="youtube",
                    thumbnail_url=f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                    payload={"webpage_url": f"https://www.youtube.com/watch?v={video_id}"},
                )
            playlist_id = cls.playlist_id_from_url(uri)
            if playlist_id:
                return MediaItem(
                    id=playlist_id,
                    title="YouTube playlist",
                    source="youtube-playlist",
                    payload={
                        "webpage_url": "https://www.youtube.com/playlist?"
                        + urllib.parse.urlencode({"list": playlist_id})
                    },
                )
        except ValueError:
            pass
        raise ValueError("Open a YouTube video or playlist link in TubeFin")

    @classmethod
    def playable_playlist_url(cls, value: str) -> str:
        """Keep radio playlists attached to a seed video instead of /playlist."""
        playlist_id = cls.playlist_id_from_url(value)
        if not playlist_id or not playlist_id.startswith("RD"):
            return value
        video_id = cls.video_id_from_url(value)
        if not video_id:
            possible_seed = playlist_id[2:]
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", possible_seed):
                video_id = possible_seed
        if not video_id:
            return value
        return (
            "https://www.youtube.com/watch?"
            + urllib.parse.urlencode(
                {"v": video_id, "list": playlist_id, "start_radio": "1"}
            )
        )

    def _run(self, *arguments: str, authenticated: bool = True) -> dict[str, Any]:
        if not self.executable:
            raise ServiceError("yt-dlp is not installed. Run TubeFin through Nix to include it.")
        session_copy = None
        snapshot_owner = False
        browser_arguments: list[str] = []
        if not authenticated:
            pass
        elif self.cookie_file is not None:
            if self.cookie_file.exists():
                # yt-dlp saves its cookie jar even on failed requests. Concurrent
                # requests must never share the durable WebKit export.
                session_copy = self._export_browser_cookies()
                browser_arguments = ["--cookies", session_copy]
        elif self.browser:
            self.cookie_snapshot_lock.acquire()
            if self.cookie_snapshot_browser != self.browser:
                self.cookie_snapshot_ready = False
                self.cookie_snapshot_browser = self.browser
                with suppress(OSError):
                    self.cookie_snapshot_path.unlink()
            if self.cookie_snapshot_ready:
                browser_arguments = ["--cookies", str(self.cookie_snapshot_path)]
                self.cookie_snapshot_lock.release()
            else:
                snapshot_owner = True
                try:
                    self.cookie_snapshot_path.write_text(
                        "# Netscape HTTP Cookie File\n",
                        encoding="utf-8",
                    )
                    self.cookie_snapshot_path.chmod(0o600)
                except OSError:
                    snapshot_owner = False
                    self.cookie_snapshot_lock.release()
                    browser_arguments = ["--cookies-from-browser", self.browser]
                else:
                    browser_arguments = [
                        "--cookies-from-browser",
                        self.browser,
                        "--cookies",
                        str(self.cookie_snapshot_path),
                    ]
        try:
            result = subprocess.run(
                [
                    self.executable,
                    "--ignore-config",
                    "--js-runtimes",
                    "deno",
                    *browser_arguments,
                    *arguments,
                ],
                capture_output=True,
                check=False,
                text=True,
                timeout=90,
            )
        except subprocess.TimeoutExpired as error:
            raise ServiceError("YouTube took too long to respond.") from error
        finally:
            if session_copy:
                Path(session_copy).unlink(missing_ok=True)
            if snapshot_owner:
                with suppress(OSError):
                    self.cookie_snapshot_ready = (
                        self.cookie_snapshot_path.stat().st_size > 32
                    )
                    self.cookie_snapshot_path.chmod(0o600)
                    if self.cookie_snapshot_ready:
                        self.cookie_snapshot_generation += 1
                self.cookie_snapshot_lock.release()
        if result.returncode != 0:
            detail = result.stderr.strip().splitlines()
            message = detail[-1] if detail else "yt-dlp could not complete the request."
            message = message.removeprefix("ERROR: ").strip()
            folded = message.casefold()
            if "members-only" in folded or "members only" in folded:
                raise ContentUnavailableError(
                    "This video is available to channel members only.", Availability.MEMBERS_ONLY
                )
            if "age" in folded and ("restrict" in folded or "confirm" in folded):
                raise ContentUnavailableError(
                    "This age-restricted video requires an authenticated YouTube session.",
                    Availability.AGE_RESTRICTED,
                )
            if "private video" in folded or "video is private" in folded:
                raise ContentUnavailableError("This video is private.", Availability.PRIVATE)
            if any(word in folded for word in ("unavailable", "removed", "terminated")):
                raise ContentUnavailableError(
                    "This video is unavailable or has been removed.", Availability.UNAVAILABLE
                )
            raise ServiceError(message)
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise ServiceError("YouTube returned an unexpected response.") from error

    def search(self, query: str, limit: int = 18) -> list[MediaItem]:
        request = urllib.request.Request(
            "https://www.youtube.com/results?"
            + urllib.parse.urlencode({"search_query": query}),
            headers={
                "Accept-Language": "en-US,en;q=0.8",
                "User-Agent": "Mozilla/5.0 TubeFin/0.1",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                html = response.read(6 * 1024 * 1024).decode("utf-8", errors="ignore")
            match = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.DOTALL)
            initial = json.loads(match.group(1)) if match else {}
            renderers: list[dict[str, Any]] = []

            def collect(value: object) -> None:
                if len(renderers) >= limit:
                    return
                if isinstance(value, dict):
                    renderer = value.get("videoRenderer")
                    if isinstance(renderer, dict):
                        renderers.append(renderer)
                        return
                    for child in value.values():
                        collect(child)
                elif isinstance(value, list):
                    for child in value:
                        collect(child)

            collect(initial)
            items = [self._search_renderer_item(value) for value in renderers[:limit]]
            if items:
                return items
        except (OSError, ValueError, urllib.error.URLError, TimeoutError):
            pass
        data = self._run(
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            "--extractor-args",
            "youtube:player_skip=configs",
            "--playlist-end",
            str(limit),
            f"ytsearch{limit}:{query}",
        )
        return [self._item(entry) for entry in data.get("entries", []) if entry]

    def search_channels(self, query: str, limit: int = 18) -> list[MediaItem]:
        request = urllib.request.Request(
            "https://www.youtube.com/results?"
            + urllib.parse.urlencode(
                {"search_query": query, "sp": "EgIQAg=="}
            ),
            headers={
                "Accept-Language": "en-US,en;q=0.8",
                "User-Agent": "Mozilla/5.0 TubeFin/0.1",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                html = response.read(6 * 1024 * 1024).decode("utf-8", errors="ignore")
            match = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.DOTALL)
            initial = json.loads(match.group(1)) if match else {}
            renderers: list[dict[str, Any]] = []

            def collect(value: object) -> None:
                if len(renderers) >= limit:
                    return
                if isinstance(value, dict):
                    renderer = value.get("channelRenderer")
                    if isinstance(renderer, dict):
                        renderers.append(renderer)
                    for child in value.values():
                        collect(child)
                elif isinstance(value, list):
                    for child in value:
                        collect(child)

            collect(initial)
            return [self._channel_renderer_item(renderer) for renderer in renderers]
        except (OSError, ValueError, urllib.error.URLError, TimeoutError) as error:
            raise ServiceError("Could not search YouTube channels.") from error

    def search_playlists(self, query: str, limit: int = 18) -> list[MediaItem]:
        # yt-dlp's search-URL extractor resolves YouTube's playlist filter (sp)
        # into flat playlist entries, which sidesteps brittle HTML scraping.
        data = self._run(
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            "--playlist-end",
            str(limit),
            "https://www.youtube.com/results?"
            + urllib.parse.urlencode({"search_query": query, "sp": "EgIQAw=="}),
        )
        items: list[MediaItem] = []
        for entry in data.get("entries") or []:
            if not entry:
                continue
            if entry.get("_type") == "playlist" or entry.get("ie_key") == "YoutubeTab":
                items.append(self._playlist_item(entry))
        return items

    @staticmethod
    def _channel_renderer_item(renderer: dict[str, Any]) -> MediaItem:
        def text(value: object) -> str:
            if not isinstance(value, dict):
                return ""
            if value.get("simpleText"):
                return str(value["simpleText"])
            return "".join(
                str(run.get("text") or "")
                for run in value.get("runs") or []
                if isinstance(run, dict)
            )

        channel_id = str(renderer.get("channelId") or "")
        endpoint = renderer.get("navigationEndpoint") or {}
        browse = endpoint.get("browseEndpoint") or {}
        metadata = endpoint.get("commandMetadata") or {}
        channel_path = str(
            browse.get("canonicalBaseUrl")
            or metadata.get("webCommandMetadata", {}).get("url")
            or f"/channel/{channel_id}"
        )
        thumbnails = (renderer.get("thumbnail") or {}).get("thumbnails") or []
        avatar = next(
            (
                str(candidate.get("url"))
                for candidate in reversed(thumbnails)
                if isinstance(candidate, dict) and candidate.get("url")
            ),
            None,
        )
        detail = " · ".join(
            value
            for value in (
                text(renderer.get("subscriberCountText")),
                text(renderer.get("videoCountText")),
            )
            if value
        )
        channel_url = urllib.parse.urljoin("https://www.youtube.com", channel_path)
        return MediaItem(
            id=channel_id or channel_url,
            title=text(renderer.get("title")) or "YouTube channel",
            subtitle=detail or "YouTube channel",
            source="youtube-channel",
            thumbnail_url=avatar,
            playable=False,
            payload={"channel_url": channel_url, "channel_avatar_url": avatar or ""},
        )

    @staticmethod
    def _search_renderer_item(renderer: dict[str, Any]) -> MediaItem:
        def text(value: object) -> str:
            if not isinstance(value, dict):
                return ""
            if value.get("simpleText"):
                return str(value["simpleText"])
            return "".join(
                str(run.get("text") or "")
                for run in value.get("runs") or []
                if isinstance(run, dict)
            )

        video_id = str(renderer.get("videoId") or "")
        byline = (renderer.get("longBylineText") or {}).get("runs") or []
        channel_run = byline[0] if byline and isinstance(byline[0], dict) else {}
        endpoint = channel_run.get("navigationEndpoint") or {}
        browse = endpoint.get("browseEndpoint") or {}
        channel_id = str(browse.get("browseId") or "")
        channel_path = str(
            browse.get("canonicalBaseUrl")
            or (endpoint.get("commandMetadata") or {}).get("webCommandMetadata", {}).get("url")
            or ""
        )
        thumbnails = (renderer.get("thumbnail") or {}).get("thumbnails") or []
        thumbnail = next(
            (
                str(candidate.get("url"))
                for candidate in reversed(thumbnails)
                if isinstance(candidate, dict) and candidate.get("url")
            ),
            f"https://i.ytimg.com/vi/{urllib.parse.quote(video_id)}/hqdefault.jpg",
        )
        avatar_thumbnails = (
            (renderer.get("channelThumbnailSupportedRenderers") or {})
            .get("channelThumbnailWithLinkRenderer", {})
            .get("thumbnail", {})
            .get("thumbnails", [])
        )
        avatar = next(
            (
                str(candidate.get("url"))
                for candidate in reversed(avatar_thumbnails)
                if isinstance(candidate, dict) and candidate.get("url")
            ),
            "",
        )
        published = text(renderer.get("publishedTimeText"))
        timestamp = None
        if published:
            # Search supplies relative ages, like the channel and Home feeds.
            with suppress(ImportError, AttributeError, ValueError, TypeError):
                from yt_dlp.extractor.youtube import YoutubeTabIE

                timestamp = YoutubeTabIE()._parse_time_text(published, report_failure=False)
        duration_text = text(renderer.get("lengthText"))
        duration = 0
        try:
            for part in duration_text.split(":"):
                duration = duration * 60 + int(part)
        except ValueError:
            duration = 0
        return MediaItem(
            id=video_id,
            title=text(renderer.get("title")) or "Untitled",
            subtitle=str(channel_run.get("text") or "YouTube"),
            source="youtube",
            thumbnail_url=thumbnail,
            duration_seconds=duration or None,
            payload={
                "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
                "channel_id": channel_id,
                "channel_url": urllib.parse.urljoin("https://www.youtube.com", channel_path),
                **({"timestamp": timestamp} if timestamp else {}),
                "channel_avatar_url": avatar,
            },
        )

    def browser_session(self) -> YouTubeBrowserSession:
        if not self.browser:
            raise ServiceError("Choose a browser before connecting YouTube.")
        try:
            data = self._run(
                "--dump-single-json",
                "--flat-playlist",
                "--no-warnings",
                "--playlist-end",
                "1",
                self.PERSONAL_FEEDS["liked"],
            )
        except ServiceError as error:
            raise ServiceError(
                f"YouTube is not signed in through {self.browser.title()}. "
                "Sign in on the website, then try again."
            ) from error
        channel_id = str(data.get("channel_id") or "")
        display_name = str(data.get("channel") or data.get("uploader") or "").strip()
        if data.get("id") != "LL" or not channel_id or not display_name:
            raise ServiceError(
                f"YouTube is not signed in through {self.browser.title()}. "
                "Sign in on the website, then try again."
            )
        if self.cookie_file and self.cookie_file.exists():
            shutil.copyfile(self.cookie_file, self.player_cookies)
        return YouTubeBrowserSession(
            browser=self.browser,
            channel_id=channel_id,
            display_name=display_name,
            channel_url=str(data.get("channel_url") or data.get("uploader_url") or ""),
            handle=str(data.get("uploader_id") or ""),
        )

    def wait_for_browser_session(
        self, *, timeout: float = 120, interval: float = 2
    ) -> YouTubeBrowserSession:
        deadline = time.monotonic() + timeout
        last_error: ServiceError | None = None
        while time.monotonic() < deadline:
            try:
                return self.browser_session()
            except ServiceError as error:
                last_error = error
                time.sleep(min(interval, max(0, deadline - time.monotonic())))
        raise last_error or ServiceError("YouTube sign-in was not detected.")

    def recommendation_feed(self) -> RecommendationFeed:
        return RecommendationFeed(self)

    def personal_feed(self, feed: str, limit: int = 24) -> list[MediaItem]:
        return self.personal_feed_page(feed, 1, limit)

    def subscriptions(self, limit: int = 1000) -> list[MediaItem]:
        data = self._run(
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            "--playlist-end",
            str(max(1, limit)),
            "https://www.youtube.com/feed/channels",
        )
        channels: list[MediaItem] = []
        for entry in data.get("entries") or []:
            if not entry:
                continue
            channel_id = str(
                entry.get("channel_id")
                or entry.get("uploader_id")
                or entry.get("id")
                or ""
            )
            channel_url = str(
                entry.get("channel_url")
                or entry.get("uploader_url")
                or entry.get("webpage_url")
                or entry.get("url")
                or ""
            )
            if not channel_url.startswith(("http://", "https://")) and channel_id:
                channel_url = f"https://www.youtube.com/channel/{channel_id}"
            if not channel_id or not channel_url:
                continue
            thumbnails = entry.get("thumbnails") or []
            thumbnail = next(
                (
                    candidate.get("url")
                    for candidate in reversed(thumbnails)
                    if candidate.get("url")
                ),
                entry.get("thumbnail"),
            )
            if isinstance(thumbnail, str) and thumbnail.startswith("//"):
                thumbnail = f"https:{thumbnail}"
            title = str(
                entry.get("channel")
                or entry.get("uploader")
                or entry.get("title")
                or "YouTube channel"
            )
            channels.append(
                MediaItem(
                    channel_id,
                    title,
                    subtitle="YouTube subscription",
                    source="youtube-channel",
                    thumbnail_url=str(thumbnail) if thumbnail else None,
                    playable=False,
                    payload={
                        "channel_url": channel_url,
                        "channel_avatar_url": str(thumbnail or ""),
                    },
                )
            )
        return channels

    def personal_feed_page(
        self, feed: str, start: int = 1, limit: int = 24
    ) -> list[MediaItem]:
        try:
            url = self.PERSONAL_FEEDS[feed]
        except KeyError as error:
            raise ValueError(f"Unknown YouTube feed: {feed}") from error
        arguments = ["--dump-single-json", "--no-warnings"]
        if feed == "history":
            # Resolving history entries is slower, but supplies channel names,
            # channel URLs, and avatars that flat history entries omit.
            arguments += ["--skip-download"]
        else:
            arguments += ["--flat-playlist", "--extractor-args", "youtubetab:approximate_date"]
        arguments += [
            "--playlist-start",
            str(max(1, start)),
            "--playlist-end",
            str(max(1, start) + max(1, limit) - 1),
            url,
        ]
        data = self._run(*arguments)
        return [
            self._item(entry)
            for entry in data.get("entries") or []
            if entry and not self._is_mix_entry(entry)
        ]

    @classmethod
    def _is_mix_entry(cls, entry: dict[str, Any]) -> bool:
        """Detect YouTube auto-generated Mix/radio playlists that fail to play."""
        if entry.get("_type") == "playlist":
            return True
        entry_id = str(entry.get("id", ""))
        if entry_id.startswith("RD"):
            return True
        for value in (entry.get("url"), entry.get("webpage_url")):
            playlist_id = cls.playlist_id_from_url(str(value or ""))
            if playlist_id and playlist_id.startswith("RD"):
                return True
        return False

    def download_options(
        self, item: MediaItem
    ) -> tuple[list[str], bool, list[AudioTrack]]:
        video_url = item.payload.get("webpage_url") or f"https://www.youtube.com/watch?v={item.id}"
        data = self._run(
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            "--skip-download",
            str(video_url),
        )
        heights = {
            int(candidate.get("height") or 0)
            for candidate in data.get("formats") or []
            if candidate.get("vcodec") not in {None, "none"}
            and int(candidate.get("height") or 0) > 0
        }
        qualities = [f"{height}p" for height in sorted(heights, reverse=True)]
        return qualities, bool(data.get("subtitles")), self._audio_tracks(data)

    def mark_watched(self, item: MediaItem) -> None:
        video_url = item.payload.get("webpage_url") or f"https://www.youtube.com/watch?v={item.id}"
        self._run(
            "--dump-single-json",
            "--simulate",
            "--mark-watched",
            "--no-warnings",
            str(video_url),
        )

    def dismiss_recommendation(self, token: str, config: dict[str, Any]) -> None:
        if not self.browser:
            raise ServiceError("Connect a browser session before sending recommendation feedback.")
        cookie_path = self._export_browser_cookies()
        try:
            jar = http.cookiejar.MozillaCookieJar(cookie_path)
            jar.load(ignore_discard=True, ignore_expires=True)
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
            api_key = config.get("INNERTUBE_API_KEY")
            context = config.get("INNERTUBE_CONTEXT")
            if not api_key or not isinstance(context, dict):
                raise ServiceError("YouTube did not expose a feedback endpoint.")
            timestamp = int(time.time())
            sapisid = next(
                (
                    cookie.value
                    for cookie in jar
                    if cookie.name in {"SAPISID", "__Secure-3PAPISID"}
                    and cookie.domain.lstrip(".") in {"youtube.com", "www.youtube.com"}
                ),
                "",
            )
            if not sapisid:
                raise ServiceError("The browser session is missing YouTube sign-in cookies.")
            origin = "https://www.youtube.com"
            digest = hashlib.sha1(
                f"{timestamp} {sapisid} {origin}".encode(), usedforsecurity=False
            ).hexdigest()
            client = context.get("client") if isinstance(context.get("client"), dict) else {}
            payload = json.dumps(
                {"context": context, "feedbackTokens": [token]}, separators=(",", ":")
            ).encode()
            request = urllib.request.Request(
                f"https://www.youtube.com/youtubei/v1/feedback?key={urllib.parse.quote(str(api_key))}",
                data=payload,
                method="POST",
                headers={
                    "Authorization": f"SAPISIDHASH {timestamp}_{digest}",
                    "Content-Type": "application/json",
                    "Origin": origin,
                    "X-Origin": origin,
                    "X-Youtube-Client-Name": str(
                        config.get("INNERTUBE_CONTEXT_CLIENT_NAME") or "1"
                    ),
                    "X-Youtube-Client-Version": str(client.get("clientVersion") or ""),
                    "User-Agent": "Mozilla/5.0 TubeFin/0.1",
                },
            )
            with opener.open(request, timeout=30) as response:
                if response.status >= 300:
                    raise ServiceError(f"YouTube rejected feedback (HTTP {response.status}).")
                result = json.loads(response.read(1024 * 1024))
                if result.get("error") or any(
                    action.get("isProcessed") is False
                    for action in result.get("feedbackResponses", [])
                ):
                    raise ServiceError("YouTube declined this feedback.")
        except urllib.error.HTTPError as error:
            raise ServiceError(
                f"YouTube rejected recommendation feedback (HTTP {error.code})."
            ) from error
        except (OSError, ValueError, urllib.error.URLError, TimeoutError) as error:
            raise ServiceError("Could not send recommendation feedback to YouTube.") from error
        finally:
            with suppress(FileNotFoundError):
                os.unlink(cookie_path)

    def browser_create_comment(
        self, item: MediaItem, text_value: str, author: str = "You"
    ) -> Comment:
        try:
            with self._browser_comment_connection(item) as connection:
                opener, api_key, context, headers, html = connection
                create_params = self._create_comment_params(html)
                if not create_params:
                    comments = self._browser_comments_response(
                        opener, api_key, context, headers, html, item.id
                    )
                    create_params = self._find_nested_string(
                        comments, "createCommentParams"
                    )
                if not create_params:
                    raise ServiceError(
                        "YouTube did not offer a comment box for this video."
                    )
                result = self._browser_innertube_request(
                    opener,
                    api_key,
                    "comment/create_comment",
                    headers,
                    {
                        "context": context,
                        "createCommentParams": create_params,
                        "commentText": text_value,
                    },
                )
            comment_id = self._find_nested_string(result, "commentId")
            delete_endpoint = self._find_labeled_mapping(
                result,
                ("delete", "remove"),
                "performCommentActionEndpoint",
            )
            return Comment(
                comment_id,
                author or "You",
                text_value,
                is_own=True,
                delete_action=str(
                    (delete_endpoint.get("action") if delete_endpoint else "")
                    or ""
                ),
            )
        except urllib.error.HTTPError as error:
            try:
                detail = json.load(error)
                message = detail.get("error", {}).get("message")
            except (ValueError, AttributeError):
                message = f"HTTP {error.code}"
            raise ServiceError(f"YouTube rejected the comment: {message}.") from error
        except (OSError, ValueError, urllib.error.URLError, TimeoutError) as error:
            raise ServiceError("Could not post the comment to YouTube.") from error

    def browser_reply_to_comment(
        self,
        item: MediaItem,
        parent_comment_id: str,
        text_value: str,
        author: str = "You",
    ) -> Comment:
        try:
            with self._browser_comment_connection(item) as connection:
                opener, api_key, context, headers, html = connection
                comments = self._browser_comments_response(
                    opener, api_key, context, headers, html, item.id
                )
                renderer = self._find_comment_renderer(
                    comments, parent_comment_id
                )
                if not renderer:
                    raise ServiceError(
                        "YouTube did not return that comment's reply action."
                    )
                create_params = self._find_nested_string(
                    renderer, "createReplyParams"
                ) or self._find_nested_string(renderer, "createCommentParams")
                if not create_params:
                    raise ServiceError("Replies are unavailable for this comment.")
                result = self._browser_innertube_request(
                    opener,
                    api_key,
                    "comment/create_comment",
                    headers,
                    {
                        "context": context,
                        "createCommentParams": create_params,
                        "commentText": text_value,
                    },
                )
            comment_id = self._find_nested_string(result, "commentId")
            delete_endpoint = self._find_labeled_mapping(
                result,
                ("delete", "remove"),
                "performCommentActionEndpoint",
            )
            return Comment(
                comment_id,
                author or "You",
                text_value,
                parent_id=parent_comment_id,
                is_own=True,
                delete_action=str(
                    (delete_endpoint.get("action") if delete_endpoint else "")
                    or ""
                ),
            )
        except urllib.error.HTTPError as error:
            raise ServiceError(
                f"YouTube rejected the reply (HTTP {error.code})."
            ) from error
        except (OSError, ValueError, urllib.error.URLError, TimeoutError) as error:
            raise ServiceError("Could not post the reply to YouTube.") from error

    def browser_like_comment(
        self,
        item: MediaItem,
        comment_id: str,
        parent_comment_id: str = "",
    ) -> None:
        try:
            with self._browser_comment_connection(item) as connection:
                opener, api_key, context, headers, html = connection
                comments = self._browser_comments_response(
                    opener, api_key, context, headers, html, item.id
                )
                renderer = self._find_comment_renderer(comments, comment_id)
                if not renderer and parent_comment_id:
                    parent_renderer = self._find_comment_renderer(
                        comments, parent_comment_id
                    )
                    continuation = (
                        self._find_nested_string(parent_renderer, "token")
                        if parent_renderer
                        else ""
                    )
                    if continuation:
                        replies = self._browser_innertube_request(
                            opener,
                            api_key,
                            "next",
                            headers,
                            {
                                "context": context,
                                "continuation": continuation,
                                "videoId": item.id,
                            },
                        )
                        renderer = self._find_comment_renderer(
                            replies, comment_id
                        )
                if not renderer:
                    raise ServiceError(
                        "YouTube did not return that comment's like action."
                    )
                like_endpoint = self._find_nested_mapping(
                    renderer, "likeEndpoint"
                )
                if like_endpoint:
                    self._browser_innertube_request(
                        opener,
                        api_key,
                        "like/like",
                        headers,
                        {"context": context, **like_endpoint},
                    )
                    return
                perform = self._find_labeled_mapping(
                    renderer,
                    ("like",),
                    "performCommentActionEndpoint",
                )
                action = perform.get("action") if perform else None
                if not isinstance(action, str) or not action:
                    raise ServiceError("Liking is unavailable for this comment.")
                self._browser_innertube_request(
                    opener,
                    api_key,
                    "comment/perform_comment_action",
                    headers,
                    {"context": context, "actions": [action]},
                )
        except urllib.error.HTTPError as error:
            raise ServiceError(
                f"YouTube rejected the like (HTTP {error.code})."
            ) from error
        except (OSError, ValueError, urllib.error.URLError, TimeoutError) as error:
            raise ServiceError("Could not like the comment on YouTube.") from error

    def browser_delete_comment(
        self,
        item: MediaItem,
        comment_id: str,
        delete_action: str = "",
        parent_comment_id: str = "",
    ) -> None:
        try:
            with self._browser_comment_connection(item) as connection:
                opener, api_key, context, headers, html = connection
                action: object = delete_action
                if not action:
                    comments = self._browser_comments_response(
                        opener, api_key, context, headers, html, item.id
                    )
                    renderer = self._find_comment_renderer(comments, comment_id)
                    if not renderer and parent_comment_id:
                        parent_renderer = self._find_comment_renderer(
                            comments, parent_comment_id
                        )
                        continuation = (
                            self._find_nested_string(parent_renderer, "token")
                            if parent_renderer
                            else ""
                        )
                        if continuation:
                            replies = self._browser_innertube_request(
                                opener,
                                api_key,
                                "next",
                                headers,
                                {
                                    "context": context,
                                    "continuation": continuation,
                                    "videoId": item.id,
                                },
                            )
                            renderer = self._find_comment_renderer(
                                replies, comment_id
                            )
                    if not renderer:
                        raise ServiceError(
                            "YouTube did not return that comment's delete action."
                        )
                    perform = self._find_labeled_mapping(
                        renderer,
                        ("delete", "remove"),
                        "performCommentActionEndpoint",
                    )
                    action = perform.get("action") if perform else None
                if not isinstance(action, str) or not action:
                    raise ServiceError("This comment cannot be deleted.")
                self._browser_innertube_request(
                    opener,
                    api_key,
                    "comment/perform_comment_action",
                    headers,
                    {"context": context, "actions": [action]},
                )
        except urllib.error.HTTPError as error:
            raise ServiceError(
                f"YouTube rejected the deletion (HTTP {error.code})."
            ) from error
        except (OSError, ValueError, urllib.error.URLError, TimeoutError) as error:
            raise ServiceError("Could not delete the comment on YouTube.") from error

    @contextmanager
    def _browser_comment_connection(
        self, item: MediaItem
    ) -> Iterator[
        tuple[
            urllib.request.OpenerDirector,
            object,
            dict[str, Any],
            dict[str, str],
            str,
        ]
    ]:
        if not self.browser:
            raise ServiceError("Connect a browser session before using comments.")
        cookie_path = self._export_browser_cookies()
        try:
            jar = http.cookiejar.MozillaCookieJar(cookie_path)
            jar.load(ignore_discard=True, ignore_expires=True)
            opener = urllib.request.build_opener(
                urllib.request.HTTPCookieProcessor(jar)
            )
            video_url = str(
                item.payload.get("webpage_url")
                or f"https://www.youtube.com/watch?v={item.id}"
            )
            request = urllib.request.Request(
                video_url,
                headers={
                    "Accept-Language": "en-US,en;q=0.8",
                    "User-Agent": "Mozilla/5.0 TubeFin/1.3",
                },
            )
            with opener.open(request, timeout=30) as response:
                html = response.read(12 * 1024 * 1024).decode(
                    "utf-8", errors="ignore"
                )
            config = self._youtube_page_config(html)
            api_key = config.get("INNERTUBE_API_KEY")
            context = config.get("INNERTUBE_CONTEXT")
            if not api_key or not isinstance(context, dict):
                raise ServiceError("YouTube did not expose its comment endpoint.")
            headers = self._browser_innertube_headers(config, jar)
            yield opener, api_key, context, headers, html
        finally:
            with suppress(FileNotFoundError):
                os.unlink(cookie_path)

    def _browser_comments_response(
        self,
        opener: urllib.request.OpenerDirector,
        api_key: object,
        context: dict[str, Any],
        headers: dict[str, str],
        html: str,
        video_id: str,
    ) -> dict[str, Any]:
        continuation = self._comment_continuation(html)
        if not continuation:
            raise ServiceError("YouTube did not expose its comments.")
        return self._browser_innertube_request(
            opener,
            api_key,
            "next",
            headers,
            {
                "context": context,
                "continuation": continuation,
                "videoId": video_id,
            },
        )

    @staticmethod
    def _browser_innertube_headers(
        config: dict[str, Any], jar: http.cookiejar.MozillaCookieJar
    ) -> dict[str, str]:
        sapisid = next(
            (
                cookie.value
                for cookie in jar
                if cookie.name in {"SAPISID", "__Secure-3PAPISID"}
            ),
            "",
        )
        if not sapisid:
            raise ServiceError("The browser session is missing YouTube sign-in cookies.")
        timestamp = int(time.time())
        origin = "https://www.youtube.com"
        digest = hashlib.sha1(
            f"{timestamp} {sapisid} {origin}".encode(), usedforsecurity=False
        ).hexdigest()
        context = config.get("INNERTUBE_CONTEXT")
        client = context.get("client") if isinstance(context, dict) else {}
        if not isinstance(client, dict):
            client = {}
        return {
            "Authorization": f"SAPISIDHASH {timestamp}_{digest}",
            "Content-Type": "application/json",
            "Origin": origin,
            "X-Origin": origin,
            "X-Goog-AuthUser": "0",
            "X-Youtube-Bootstrap-Logged-In": "true",
            "X-Youtube-Client-Name": str(
                config.get("INNERTUBE_CONTEXT_CLIENT_NAME") or "1"
            ),
            "X-Youtube-Client-Version": str(client.get("clientVersion") or ""),
            "User-Agent": "Mozilla/5.0 TubeFin/1.3",
        }

    @staticmethod
    def _browser_innertube_request(
        opener: urllib.request.OpenerDirector,
        api_key: object,
        endpoint: str,
        headers: dict[str, str],
        body: dict[str, Any],
    ) -> dict[str, Any]:
        request = urllib.request.Request(
            (
                f"https://www.youtube.com/youtubei/v1/{endpoint}"
                f"?key={urllib.parse.quote(str(api_key))}&prettyPrint=false"
            ),
            data=json.dumps(body, separators=(",", ":")).encode(),
            method="POST",
            headers=headers,
        )
        with opener.open(request, timeout=30) as response:
            payload = response.read()
            return json.loads(payload) if payload else {}

    @staticmethod
    def _find_nested_string(value: object, key: str) -> str:
        if isinstance(value, dict):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
            for child in value.values():
                found = YouTubeService._find_nested_string(child, key)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = YouTubeService._find_nested_string(child, key)
                if found:
                    return found
        return ""

    @staticmethod
    def _find_nested_mapping(
        value: object, key: str
    ) -> dict[str, Any] | None:
        if isinstance(value, dict):
            candidate = value.get(key)
            if isinstance(candidate, dict):
                return candidate
            for child in value.values():
                found = YouTubeService._find_nested_mapping(child, key)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = YouTubeService._find_nested_mapping(child, key)
                if found is not None:
                    return found
        return None

    @classmethod
    def _find_comment_renderer(
        cls, value: object, comment_id: str
    ) -> dict[str, Any] | None:
        if isinstance(value, dict):
            for key in ("commentRenderer", "commentViewModel"):
                renderer = value.get(key)
                if isinstance(renderer, dict) and (
                    str(renderer.get("commentId") or "") == comment_id
                    or cls._find_nested_string(renderer, "commentId")
                    == comment_id
                ):
                    return renderer
            for child in value.values():
                found = cls._find_comment_renderer(child, comment_id)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = cls._find_comment_renderer(child, comment_id)
                if found is not None:
                    return found
        return None

    @classmethod
    def _find_labeled_mapping(
        cls,
        value: object,
        labels: tuple[str, ...],
        endpoint_key: str,
    ) -> dict[str, Any] | None:
        if isinstance(value, dict):
            for child in value.values():
                found = cls._find_labeled_mapping(
                    child, labels, endpoint_key
                )
                if found is not None:
                    return found
            endpoint = value.get(endpoint_key)
            if not isinstance(endpoint, dict):
                for wrapper_key in (
                    "serviceEndpoint",
                    "navigationEndpoint",
                    "innertubeCommand",
                ):
                    wrapper = value.get(wrapper_key)
                    if isinstance(wrapper, dict) and isinstance(
                        wrapper.get(endpoint_key), dict
                    ):
                        endpoint = wrapper[endpoint_key]
                        break
            if isinstance(endpoint, dict):
                serialized = json.dumps(value, ensure_ascii=False).casefold()
                if any(label.casefold() in serialized for label in labels):
                    return endpoint
        elif isinstance(value, list):
            for child in value:
                found = cls._find_labeled_mapping(
                    child, labels, endpoint_key
                )
                if found is not None:
                    return found
        return None

    @staticmethod
    def _create_comment_params(html: str) -> str:
        match = re.search(
            r'"createCommentParams":"((?:\\.|[^"\\])*)"', html
        )
        if not match:
            return ""
        try:
            return str(json.loads(f'"{match.group(1)}"'))
        except json.JSONDecodeError:
            return ""

    @classmethod
    def _comment_continuation(cls, html: str) -> str:
        match = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.DOTALL)
        if not match:
            return ""
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            return ""

        def walk(value: object) -> str:
            if isinstance(value, dict):
                section = value.get("itemSectionRenderer")
                if isinstance(section, dict) and (
                    section.get("sectionIdentifier") == "comment-item-section"
                    or section.get("targetId") == "comments-section"
                ):
                    return cls._find_nested_string(section, "token")
                for child in value.values():
                    found = walk(child)
                    if found:
                        return found
            elif isinstance(value, list):
                for child in value:
                    found = walk(child)
                    if found:
                        return found
            return ""

        return walk(data)

    def _export_browser_cookies(self) -> str:
        if self.cookie_file is not None:
            if not self.cookie_file.exists():
                raise ServiceError("Sign in to YouTube in TubeFin first.")
            with tempfile.NamedTemporaryFile(delete=False) as snapshot:
                snapshot.write(self.cookie_file.read_bytes())
                return snapshot.name
        if not self.executable:
            raise ServiceError("yt-dlp is not installed.")
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as cookie_file:
            cookie_file.write("# Netscape HTTP Cookie File\n")
            cookie_path = cookie_file.name
        result = subprocess.run(
            [
                self.executable,
                "--cookies-from-browser",
                self.browser,
                "--cookies",
                cookie_path,
                "--simulate",
                "--skip-download",
                "--playlist-end",
                "1",
                self.PERSONAL_FEEDS["home"],
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=90,
        )
        if result.returncode:
            with suppress(FileNotFoundError):
                os.unlink(cookie_path)
            detail = result.stderr.strip().splitlines()
            raise ServiceError(detail[-1] if detail else "Could not read browser cookies.")
        return cookie_path

    @staticmethod
    def _youtube_page_config(html: str) -> dict[str, Any]:
        config: dict[str, Any] = {}
        for match in re.finditer(r"ytcfg\.set\((\{.*?\})\);", html, re.DOTALL):
            try:
                value = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                config.update(value)
        return config

    @staticmethod
    def _recommendation_feedback_token(data: dict, video_id: str) -> str:
        def walk(value: object) -> str:
            if isinstance(value, dict):
                title = value.get("title")
                label = title.get("content") if isinstance(title, dict) else ""
                if label == "Not interested":
                    endpoint = value
                    for key in ("rendererContext", "commandContext", "onTap",
                                "innertubeCommand", "feedbackEndpoint"):
                        endpoint = endpoint.get(key) if isinstance(endpoint, dict) else None
                    if isinstance(endpoint, dict) and endpoint.get("contentId") == video_id:
                        return str(endpoint.get("feedbackToken") or "")
                for child in value.values():
                    found = walk(child)
                    if found:
                        return found
            elif isinstance(value, list):
                for child in value:
                    found = walk(child)
                    if found:
                        return found
            return ""

        return walk(data)

    def remember_channel_avatar(self, channel_url: str, avatar_url: str | None) -> None:
        """Seed the shared avatar cache from data we already have (feeds, subs)."""
        if channel_url and avatar_url:
            self.avatar_cache.put(channel_url, avatar_url)

    def _avatar_lock(self, key: str) -> threading.Lock:
        with self._avatar_locks_guard:
            lock = self._avatar_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._avatar_locks[key] = lock
            return lock

    def channel_avatar(self, channel_url: str) -> str | None:
        cached = self.avatar_cache.get(channel_url)
        if cached:
            return cached
        if self.avatar_cache.known_missing(channel_url):
            return None
        # Serialize concurrent resolves for the same channel so a feed full of
        # its videos triggers a single page fetch instead of one per card.
        with self._avatar_lock(ChannelAvatarCache.key(channel_url)):
            cached = self.avatar_cache.get(channel_url)
            if cached:
                return cached
            if self.avatar_cache.known_missing(channel_url):
                return None
            request = urllib.request.Request(
                channel_url,
                headers={
                    "User-Agent": "Mozilla/5.0 TubeFin/0.1",
                    "Accept-Language": "en",
                },
            )
            avatar = None
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    page = response.read(4 * 1024 * 1024).decode(
                        "utf-8", errors="ignore"
                    )
                match = re.search(
                    r'"avatar":\{"thumbnails":\[\{"url":"([^"]+)', page
                )
                if match:
                    avatar = json.loads(f'"{match.group(1)}"')
            except (OSError, ValueError, urllib.error.URLError, TimeoutError):
                pass
            self.avatar_cache.put(channel_url, avatar)
            return avatar

    def resolve_fast(self, item: MediaItem) -> ResolvedStream:
        """Resolve one progressive stream while avoiding nonessential manifests."""
        return self._resolve_youtube_stream(item, fast=True)

    @staticmethod
    def _youtube_stream_headers(
        candidate: dict[str, Any],
        fallback: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        return {
            str(name): str(value)
            for name, value in (
                candidate.get("http_headers")
                or (fallback or {}).get("http_headers")
                or {}
            ).items()
            if value is not None
        }

    @staticmethod
    def _youtube_stream_responds(url: str, headers: dict[str, str]) -> bool:
        """Verify a signed media URL without downloading more than one byte."""
        request_headers = dict(headers)
        request_headers["Range"] = "bytes=0-0"
        request_headers["Accept-Encoding"] = "identity"
        request = urllib.request.Request(url, headers=request_headers)
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.getcode() in {200, 206} and bool(response.read(1))
        except (
            OSError,
            TimeoutError,
            ValueError,
            urllib.error.HTTPError,
            urllib.error.URLError,
        ):
            return False

    def _extract_fast(
        self,
        video_url: str,
        format_selector: str,
        *,
        player_client: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Run one throwaway in-process extraction; sessions save nothing."""
        yt_dlp = importlib.import_module("yt_dlp")
        youtube_arguments: dict[str, list[str]] = {
            "skip": ["hls", "dash", "translated_subs"],
            "player_skip": ["initial_data"],
        }
        if player_client:
            youtube_arguments["player_client"] = player_client
        options: dict[str, Any] = {
            "extractor_args": {"youtube": youtube_arguments},
            "format": format_selector,
            "getcomments": False,
            "noplaylist": True,
            "no_warnings": True,
            "quiet": True,
            "skip_download": True,
            "socket_timeout": 10,
        }
        session_copy = None
        if self.cookie_file is not None and self.cookie_file.exists():
            session_copy = self._export_browser_cookies()
            options["cookiefile"] = session_copy
        elif self.browser and self.cookie_snapshot_ready:
            options["cookiefile"] = str(self.cookie_snapshot_path)
        try:
            with yt_dlp.YoutubeDL(options) as resolver:
                data = resolver.extract_info(video_url, download=False)
        finally:
            if session_copy:
                Path(session_copy).unlink(missing_ok=True)
        return data if isinstance(data, dict) else None

    def _resolve_fast_in_process(
        self,
        video_url: str,
        format_selector: str,
    ) -> dict[str, Any] | None:
        authenticated = bool(self.browser) and self.cookie_snapshot_ready
        # Default clients first for the best muxed quality; the android VR
        # client is the fastest extractor and works without authentication,
        # so it rescues sessions YouTube flags as bots or blocks cookieless.
        attempts: list[tuple[str, list[str] | None]] = [
            ("in-process session", None),
            ("cookieless android_vr client", ["android_vr"]),
        ]
        started = time.monotonic()
        last_error: Exception | None = None
        for label, player_client in attempts:
            try:
                data = self._extract_fast(
                    video_url,
                    format_selector,
                    player_client=player_client,
                )
            except Exception as error:
                last_error = error
            else:
                if data is not None:
                    self.fast_resolver_status = (
                        f"{label} · cookies"
                        if authenticated
                        else f"{label} · no cookies"
                    )
                    return data
                last_error = ServiceError("The extractor returned no metadata.")
            # A first attempt that already burned its budget signals a slow or
            # throttled session; stacking another client onto it turns the
            # "fast" resolver into a second slow one and ruins the race.
            if time.monotonic() - started > self.FAST_ATTEMPT_BUDGET_SECONDS:
                break
        self.fast_resolver_status = (
            f"failed ({str(last_error)[:120]}) · CLI fallback"
            if last_error is not None
            else "unexpected response · CLI fallback"
        )
        return None

    def resume_position(self, item: MediaItem) -> float:
        if not self.browser:
            return 0.0
        cookie_path = self._export_browser_cookies()
        try:
            jar = http.cookiejar.MozillaCookieJar(cookie_path)
            jar.load(ignore_discard=True, ignore_expires=False)
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
            request = urllib.request.Request(
                f"https://www.youtube.com/watch?v={urllib.parse.quote(item.id)}",
                headers={"User-Agent": "Mozilla/5.0 TubeFin", "Accept-Language": "en-US,en;q=0.8"},
            )
            with opener.open(request, timeout=6) as response:
                html = response.read(12 * 1024 * 1024).decode("utf-8", errors="ignore")
            return self._resume_from_watch_page(html, item.id)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(cookie_path)

    @staticmethod
    def _resume_from_watch_page(html: str, video_id: str) -> float:
        import math
        match = re.search(r"(?:var\s+)?ytInitialPlayerResponse\s*=\s*", html)
        if not match:
            return 0.0
        try:
            player, _end = json.JSONDecoder().raw_decode(html, match.end())
            details = player.get("videoDetails") or {}
            if details.get("videoId") != video_id:
                return 0.0
            start = ((player.get("playerConfig") or {}).get("playbackStartConfig") or {})
            value = start.get("startSeconds")
            if value is None:
                milliseconds = (start.get("startPosition") or {}).get("streamTimeMillis") or 0
                value = float(milliseconds) / 1000
            position = float(value)
            duration = float(details.get("lengthSeconds") or 0)
            if not math.isfinite(position) or position <= 0 or duration and position >= duration:
                return 0.0
            return position
        except (ValueError, TypeError, AttributeError):
            return 0.0

    def resolve(self, item: MediaItem) -> ResolvedStream:
        if not self.browser:
            return self._resolve_youtube_stream(item, fast=False)
        with ThreadPoolExecutor(max_workers=1) as pool:
            resume = pool.submit(self.resume_position, item)
            stream = self._resolve_youtube_stream(item, fast=False)
            # A failed account-history request must not prevent video playback.
            with suppress(OSError, ServiceError, ValueError):
                stream.resume_position = resume.result()
        return stream

    def _playback_data(self, arguments: list[str], video_url: str) -> dict[str, Any]:
        if self.cookie_file is None or not self.cookie_file.exists():
            return self._run(*arguments, video_url)
        # Account clients can expose broken adaptive audio while public clients
        # expose working 4K/HDR. Keep account metadata and both sets of formats.
        with ThreadPoolExecutor(max_workers=2) as pool:
            account = pool.submit(self._run, *arguments, video_url)
            public = pool.submit(self._run, *arguments, video_url, authenticated=False)
            account_error = None
            try:
                data = account.result()
            except ServiceError as error:
                account_error = error
                data = None
            try:
                public_data = public.result()
            except ServiceError:
                if data is None:
                    raise account_error from None
                return data
        if data is None:
            return public_data
        public_formats = [dict(value, _tubefin_public=True)
                          for value in public_data.get("formats") or []]
        data = dict(data)
        data["formats"] = [*public_formats, *(data.get("formats") or [])]
        return data

    def _resolve_youtube_stream(
        self, item: MediaItem, *, fast: bool
    ) -> ResolvedStream:
        video_url = item.payload.get("webpage_url") or f"https://www.youtube.com/watch?v={item.id}"
        arguments = [
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            "--no-write-comments",
            "--format",
            f"bestvideo[height<={self.max_height}]+bestaudio/best[height<={self.max_height}]/bestvideo+bestaudio/best",
        ]
        format_selector = arguments[-1]
        if fast:
            arguments.extend(
                (
                    "--extractor-args",
                    "youtube:skip=hls,dash,translated_subs",
                )
            )
        fast_started = time.monotonic()
        data = (
            self._resolve_fast_in_process(str(video_url), format_selector)
            if fast
            else None
        )
        if data is None:
            if fast and (
                time.monotonic() - fast_started > self.FAST_TOTAL_BUDGET_SECONDS
            ):
                # The in-process attempts already spent the fast budget; the
                # reliable resolver covers this case without doubling the work.
                raise ServiceError(
                    "Fast YouTube stream exceeded its time budget"
                    f" ({self.fast_resolver_status})."
                )
            data = self._playback_data(arguments, str(video_url))
        formats = list(data.get("formats") or [])
        explicit_original_languages = {
            str(candidate.get("language") or "").casefold()
            for candidate in formats
            if "original" in str(candidate.get("format_note") or "").casefold()
            and candidate.get("language")
        }
        fallback_original_language = str(data.get("language") or "").casefold()

        def original_audio_rank(candidate: dict[str, Any]) -> int:
            note = str(candidate.get("format_note") or "").casefold()
            language = str(candidate.get("language") or "").casefold()
            if "original" in note:
                return 3
            if explicit_original_languages and language in explicit_original_languages:
                return 2
            if not explicit_original_languages and fallback_original_language and (
                language == fallback_original_language
                or language.startswith(f"{fallback_original_language}-")
            ):
                return 2
            # Muxed legacy formats often omit language because their audio is the
            # video's original track. Prefer them over an explicitly dubbed mux.
            return 1 if language in {"", "und"} else 0

        audio_formats = [
            candidate for candidate in formats
            if candidate.get("url") and candidate.get("vcodec") == "none"
            and candidate.get("acodec") not in {None, "none"}
        ]
        audio_formats.sort(key=lambda candidate: (
            original_audio_rank(candidate),
            float(candidate.get("language_preference") or 0),
            float(candidate.get("abr") or candidate.get("tbr") or 0),
        ), reverse=True)
        # Probe in preference order, with bounded parallelism. A failed
        # default audio track must not stall every muxed fallback behind it.
        rejected = set()

        def first_working(candidates):
            for offset in range(0, len(candidates), 4):
                batch = candidates[offset:offset + 4]
                with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                    valid = list(pool.map(lambda value: self._youtube_stream_responds(
                        str(value["url"]), self._youtube_stream_headers(value, data)
                    ), batch))
                winner = None
                for candidate, works in zip(batch, valid, strict=True):
                    if not works:
                        rejected.add(candidate["url"])
                    elif winner is None:
                        winner = candidate
                if winner is not None:
                    return winner
            return None

        audio = first_working(audio_formats)
        video_formats = [
            candidate for candidate in formats
            if candidate.get("url") and candidate.get("vcodec") not in {None, "none"}
            and (candidate.get("acodec") not in {None, "none"} or audio is not None)
        ]
        # Extraction can return only a selected format (including live streams).
        if data.get("url") and not any(value["url"] == data["url"] for value in video_formats):
            video_formats.append(data)

        def rank(candidate: dict[str, Any]) -> tuple:
            # YouTube HLS can offer a muxed playlist per language at each
            # resolution. Only video-only formats use the separate audio.
            video_only = candidate.get("acodec") in {None, "none"}
            soundtrack = audio if video_only and audio else candidate
            audio_rank = original_audio_rank(soundtrack)
            return (
                audio_rank >= 2,
                int(candidate.get("height") or 0),
                audio_rank,
                str(candidate.get("dynamic_range") or "SDR") not in {"SDR", ""},
                float(candidate.get("fps") or 0),
                bool(candidate.get("_tubefin_public")),
                video_only,
                float(candidate.get("tbr") or 0),
            )

        video_formats.sort(key=rank, reverse=True)
        eligible = [value for value in video_formats
                    if int(value.get("height") or 0) <= self.max_height]
        if not eligible and video_formats:
            smallest = min(int(value.get("height") or 0) for value in video_formats)
            eligible = [value for value in video_formats
                        if int(value.get("height") or 0) == smallest]
        chosen_stream = first_working(eligible)
        if chosen_stream is None:
            raise NoPlayableStreamError(
                "YouTube returned no playable video stream. Try refreshing the video."
            )
        stream_url = str(chosen_stream["url"])
        headers = self._youtube_stream_headers(chosen_stream, data)

        def external_audio(candidate: dict[str, Any]) -> str:
            return str(audio["url"]) if audio and candidate.get("acodec") in {None, "none"} else ""

        def quality_label(candidate: dict[str, Any]) -> str:
            height = int(candidate.get("height") or 0)
            fps = float(candidate.get("fps") or 0)
            dynamic = str(candidate.get("dynamic_range") or "SDR")
            return (f"{height}p" + (f"{fps:g}" if fps > 30 else "")
                    + (" HDR" if dynamic not in {"SDR", ""} else "")) if height else "Live"

        variants: list[StreamVariant] = []
        seen_qualities: set[str] = set()
        for candidate in video_formats:
            if candidate["url"] in rejected:
                continue
            if not candidate.get("height") and not data.get("is_live"):
                continue
            label = quality_label(candidate)
            if label in seen_qualities:
                continue
            seen_qualities.add(label)
            variants.append(StreamVariant(
                label, str(candidate["url"]), self._youtube_stream_headers(candidate, data),
                external_audio(candidate),
            ))

        subtitles: list[SubtitleTrack] = []
        authored = data.get("subtitles") or {}
        automatic = data.get("automatic_captions") or {}
        for language, tracks in {**automatic, **authored}.items():
            candidates = [track for track in tracks or [] if track.get("url")]
            if not candidates:
                continue
            if language not in authored:
                # YouTube advertises a large matrix of generated translations,
                # many of which are unavailable when requested. Keep only the
                # source-language automatic track; translated names contain
                # "from <language>" in yt-dlp metadata.
                source_candidates = [
                    candidate
                    for candidate in candidates
                    if " from " not in str(candidate.get("name", "")).casefold()
                ]
                if not source_candidates:
                    continue
                candidates = source_candidates
            track = next(
                (candidate for candidate in candidates if candidate.get("ext") == "vtt"),
                candidates[-1],
            )
            automatic_track = language not in authored
            name = track.get("name") or language
            label = f"{name} (auto)" if automatic_track else str(name)
            subtitles.append(SubtitleTrack(label, str(language), str(track["url"])))
        subtitles.sort(key=lambda track: ("auto" in track.label, track.label.casefold()))

        audio_tracks = [
            track for track in self._audio_tracks(data) if not track.original
        ]
        return ResolvedStream(
            str(stream_url),
            headers,
            variants if not fast else [],
            subtitles if not fast else [],
            audio_tracks if not fast else [],
            description=str(data.get("description") or "") if not fast else "",
            published_date=(
                str(data.get("upload_date") or data.get("release_date") or "")
                if not fast
                else ""
            ),
            chapters=self._chapters(data) if not fast else [],
            default_label=f"Auto · {quality_label(chosen_stream)}",
            audio_url=external_audio(chosen_stream),
        )

    @staticmethod
    def _chapters(data: dict[str, Any]) -> list[VideoChapter]:
        values = [value for value in data.get("chapters") or [] if isinstance(value, dict)]
        duration = float(data.get("duration") or 0)
        chapters: list[VideoChapter] = []
        for index, value in enumerate(values):
            try:
                start = max(0.0, float(value.get("start_time") or 0))
                following = values[index + 1] if index + 1 < len(values) else {}
                end = float(
                    value.get("end_time")
                    or following.get("start_time")
                    or duration
                )
            except (TypeError, ValueError):
                continue
            if end <= start:
                continue
            chapters.append(
                VideoChapter(
                    str(value.get("title") or f"Section {index + 1}"),
                    start,
                    end,
                )
            )
        return chapters

    @staticmethod
    def _audio_tracks(data: dict[str, Any]) -> list[AudioTrack]:
        names = {
            "ar": "Arabic",
            "cs": "Czech",
            "da": "Danish",
            "de": "German",
            "en": "English",
            "es": "Spanish",
            "fi": "Finnish",
            "fr": "French",
            "hi": "Hindi",
            "id": "Indonesian",
            "it": "Italian",
            "ja": "Japanese",
            "ko": "Korean",
            "nl": "Dutch",
            "no": "Norwegian",
            "pl": "Polish",
            "pt": "Portuguese",
            "ru": "Russian",
            "sk": "Slovak",
            "sv": "Swedish",
            "tr": "Turkish",
            "uk": "Ukrainian",
            "zh": "Chinese",
        }
        explicit_original_languages = {
            str(candidate.get("language") or "").casefold()
            for candidate in data.get("formats") or []
            if candidate.get("language")
            and "original" in str(candidate.get("format_note") or "").casefold()
        }
        original_language = str(data.get("language") or "").casefold()
        best: dict[str, dict[str, Any]] = {}
        for candidate in data.get("formats") or []:
            if (
                candidate.get("vcodec") != "none"
                or candidate.get("acodec") in {None, "none"}
                or not candidate.get("url")
            ):
                continue
            language = str(candidate.get("language") or "und").casefold()
            note = str(candidate.get("format_note") or "")
            rank = (
                "drc" not in note.casefold(),
                float(candidate.get("language_preference") or 0),
                float(candidate.get("abr") or candidate.get("tbr") or 0),
            )
            current = best.get(language)
            if current is None or rank > current["rank"]:
                best[language] = {"format": candidate, "rank": rank}
        tracks: list[AudioTrack] = []
        for language, value in best.items():
            candidate = value["format"]
            note = str(candidate.get("format_note") or "")
            base_language = language.split("-", 1)[0]
            display = names.get(base_language, language.upper() if language != "und" else "Audio")
            original = "original" in note.casefold() or (
                not explicit_original_languages
                and bool(original_language)
                and (
                    language == original_language
                    or language.startswith(f"{original_language}-")
                )
            )
            label = f"{display} · {'Original' if original else 'Dub'}"
            headers = {
                str(name): str(header)
                for name, header in (candidate.get("http_headers") or {}).items()
                if header is not None
            }
            tracks.append(
                AudioTrack(
                    label=label,
                    language=language,
                    url=str(candidate["url"]),
                    headers=headers,
                    format_id=str(candidate.get("format_id") or ""),
                    original=original,
                )
            )
        tracks.sort(key=lambda track: (not track.original, track.label.casefold()))
        return tracks

    def details(self, item: MediaItem) -> VideoDetails:
        video_url = item.payload.get("webpage_url") or f"https://www.youtube.com/watch?v={item.id}"
        try:
            data = self._run(
                "--dump-single-json",
                "--no-playlist",
                "--no-warnings",
                "--skip-download",
                str(video_url),
            )
        except ContentUnavailableError as error:
            return VideoDetails(
                item,
                availability=error.availability,
                availability_message=str(error),
            )
        detailed_item = self._item(data)
        detailed_item.payload.update(item.payload)
        detailed_item.payload.update(
            {
                "channel_id": data.get("channel_id"),
                "channel_url": data.get("channel_url") or data.get("uploader_url"),
            }
        )
        availability = self._availability(data)
        return VideoDetails(
            item=detailed_item,
            description=str(data.get("description") or ""),
            upload_date=str(data.get("upload_date") or ""),
            view_count=self._integer(data.get("view_count")),
            like_count=self._integer(data.get("like_count")),
            tags=[str(tag) for tag in data.get("tags") or []],
            availability=availability,
            availability_message=self._availability_message(availability),
        )

    CHANNEL_TABS = {"videos", "playlists", "releases", "posts"}

    def channel(
        self,
        channel_url: str,
        *,
        page: int = 1,
        page_size: int = 24,
        tab: str = "videos",
    ) -> ChannelDetails:
        tab = tab if tab in self.CHANNEL_TABS else "videos"
        as_playlists = tab in {"playlists", "releases"}
        page = max(1, page)
        start = (page - 1) * page_size + 1
        data = self._run(
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            "--extractor-args",
            "youtubetab:approximate_date",
            "--playlist-start",
            str(start),
            "--playlist-end",
            str(start + page_size),
            channel_url.rstrip("/") + "/" + tab,
        )
        entries = [entry for entry in data.get("entries") or [] if entry]
        channel_id = str(
            data.get("channel_id") or data.get("uploader_id") or data.get("id") or ""
        )
        channel_title = str(
            data.get("channel") or data.get("uploader") or data.get("title") or "Channel"
        )
        thumbnails = data.get("thumbnails") or []
        extracted_avatar = next(
            (
                str(candidate.get("url"))
                for candidate in reversed(thumbnails)
                if isinstance(candidate, dict) and candidate.get("url")
            ),
            None,
        )
        avatar = (
            self.avatar_cache.get(channel_url)
            or extracted_avatar
            or self.channel_avatar(channel_url)
        )
        self.remember_channel_avatar(channel_url, avatar)
        videos: list[MediaItem] = []
        for entry in entries[:page_size]:
            item = self._playlist_item(entry) if as_playlists else self._item(entry)
            payload = dict(item.payload)
            payload["channel_id"] = payload.get("channel_id") or channel_id
            payload["channel_url"] = payload.get("channel_url") or channel_url
            payload["channel_avatar_url"] = (
                payload.get("channel_avatar_url") or avatar or ""
            )
            if not as_playlists and (
                not item.subtitle or item.subtitle.casefold() == "youtube"
            ):
                item.subtitle = channel_title
            item.payload = payload
            videos.append(item)
        has_more = len(entries) > page_size
        return ChannelDetails(
            id=channel_id,
            title=channel_title,
            url=channel_url,
            description=str(data.get("description") or ""),
            subscriber_count=self._integer(data.get("channel_follower_count")),
            avatar_url=avatar,
            videos=videos,
            continuation=str(page + 1) if has_more else None,
        )

    def channel_latest(self, channel_url: str) -> MediaItem | None:
        data = self._run(
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            "--extractor-args",
            "youtubetab:approximate_date",
            "--playlist-end",
            "1",
            channel_url.rstrip("/") + "/videos",
        )
        entry = next((value for value in data.get("entries") or [] if value), None)
        return self._item(entry) if entry else None

    def comments(
        self, item: MediaItem, *, cursor: str | None = None, page_size: int = 20
    ) -> CommentPage:
        # yt-dlp exposes nested replies in one extraction. Cursor pagination is
        # deliberately local and stable so a UI never has to load hundreds of
        # widgets at once.
        offset = max(0, int(cursor or 0))
        limit = offset + max(1, min(page_size, 100))
        reply_limit = max(100, limit * 5)
        video_url = item.payload.get("webpage_url") or f"https://www.youtube.com/watch?v={item.id}"
        data = self._run(
            "--dump-single-json",
            "--skip-download",
            "--write-comments",
            "--extractor-args",
            (
                f"youtube:max_comments=all,{limit},{reply_limit},50,all;"
                "comment_sort=top;player_skip=configs"
            ),
            "--no-warnings",
            str(video_url),
        )
        values = [self._comment(value) for value in data.get("comments") or []]
        roots: list[Comment] = []
        indexed = {comment.id: comment for comment in values}
        for comment in values:
            if comment.parent_id and comment.parent_id in indexed:
                indexed[comment.parent_id].replies.append(comment)
            elif not comment.parent_id or comment.parent_id in {"root", "0"}:
                roots.append(comment)
        page = roots[offset:limit]
        return CommentPage(page, str(limit) if len(roots) >= limit else None)

    def playlist(
        self, url: str, *, page: int = 1, page_size: int = 50
    ) -> tuple[str, list[MediaItem], str | None]:
        url = self.playable_playlist_url(url)
        start = (max(1, page) - 1) * page_size + 1
        data = self._run(
            "--dump-single-json",
            "--flat-playlist",
            "--yes-playlist",
            "--no-warnings",
            "--playlist-start",
            str(start),
            "--playlist-end",
            str(start + page_size),
            url,
        )
        entries = [entry for entry in data.get("entries") or [] if entry]
        return (
            str(data.get("title") or "YouTube playlist"),
            [self._item(entry) for entry in entries[:page_size]],
            str(page + 1) if len(entries) > page_size else None,
        )

    @staticmethod
    def _comment(data: dict[str, Any]) -> Comment:
        return Comment(
            id=str(data.get("id") or ""),
            author=str(data.get("author") or "Unknown user"),
            text=str(data.get("text") or ""),
            timestamp=YouTubeService._integer(data.get("timestamp")),
            like_count=YouTubeService._integer(data.get("like_count")) or 0,
            parent_id=str(data["parent"]) if data.get("parent") is not None else None,
            author_id=str(data.get("author_id") or ""),
        )

    @staticmethod
    def _availability(data: dict[str, Any]) -> Availability:
        value = str(data.get("availability") or "public").replace("-", "_")
        aliases = {
            "needs_auth": Availability.AGE_RESTRICTED,
            "subscriber_only": Availability.MEMBERS_ONLY,
            "premium_only": Availability.MEMBERS_ONLY,
        }
        if value in aliases:
            return aliases[value]
        try:
            return Availability(value)
        except ValueError:
            return Availability.PUBLIC

    @staticmethod
    def _availability_message(availability: Availability) -> str:
        return {
            Availability.PUBLIC: "",
            Availability.UNAVAILABLE: "This video is unavailable or has been removed.",
            Availability.AGE_RESTRICTED: "This video is age-restricted and requires sign-in.",
            Availability.MEMBERS_ONLY: "This video is available to channel members only.",
            Availability.PRIVATE: "This video is private.",
        }[availability]

    @staticmethod
    def _integer(value: object) -> int | None:
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def api_playlists(self, access_token: str, mine: bool = True) -> list[dict[str, Any]]:
        data = self._api(
            "playlists",
            access_token,
            {"part": "snippet,contentDetails", "mine": str(mine).lower(), "maxResults": 50},
        )
        return list(data.get("items") or [])

    def api_create_playlist(
        self, access_token: str, title: str, privacy: str = "private"
    ) -> dict[str, Any]:
        return self._api(
            "playlists",
            access_token,
            {"part": "snippet,status"},
            method="POST",
            body={"snippet": {"title": title}, "status": {"privacyStatus": privacy}},
        )

    def api_update_playlist(
        self, access_token: str, playlist_id: str, title: str
    ) -> dict[str, Any]:
        return self._api(
            "playlists",
            access_token,
            {"part": "snippet"},
            method="PUT",
            body={"id": playlist_id, "snippet": {"title": title}},
        )

    def api_delete_playlist(self, access_token: str, playlist_id: str) -> None:
        self._api("playlists", access_token, {"id": playlist_id}, method="DELETE")

    def api_add_playlist_item(
        self, access_token: str, playlist_id: str, video_id: str
    ) -> dict[str, Any]:
        return self._api(
            "playlistItems",
            access_token,
            {"part": "snippet"},
            method="POST",
            body={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        )

    def api_create_comment(
        self,
        access_token: str,
        video_id: str,
        channel_id: str,
        text: str,
    ) -> Comment:
        if not channel_id:
            video = self._api(
                "videos",
                access_token,
                {"part": "snippet", "id": video_id, "maxResults": 1},
            )
            first = next(iter(video.get("items") or []), {})
            if isinstance(first, dict):
                channel_id = str(
                    (first.get("snippet") or {}).get("channelId") or ""
                )
        if not channel_id:
            raise ServiceError("YouTube did not return the channel for this video.")
        snippet: dict[str, Any] = {
            "channelId": channel_id,
            "videoId": video_id,
            "topLevelComment": {"snippet": {"textOriginal": text}},
        }
        result = self._api(
            "commentThreads",
            access_token,
            {"part": "snippet"},
            method="POST",
            body={"snippet": snippet},
        )
        top_level = (result.get("snippet") or {}).get("topLevelComment") or {}
        value = top_level.get("snippet") or {}
        return Comment(
            id=str(top_level.get("id") or result.get("id") or ""),
            author=str(value.get("authorDisplayName") or "You"),
            text=str(value.get("textOriginal") or value.get("textDisplay") or text),
            like_count=int(value.get("likeCount") or 0),
            is_own=True,
        )

    def api_reply_to_comment(
        self, access_token: str, parent_comment_id: str, text: str
    ) -> Comment:
        result = self._api(
            "comments",
            access_token,
            {"part": "snippet"},
            method="POST",
            body={
                "snippet": {
                    "parentId": parent_comment_id,
                    "textOriginal": text,
                }
            },
        )
        value = result.get("snippet") or {}
        author_channel = value.get("authorChannelId") or {}
        return Comment(
            id=str(result.get("id") or ""),
            author=str(value.get("authorDisplayName") or "You"),
            text=str(value.get("textOriginal") or value.get("textDisplay") or text),
            parent_id=parent_comment_id,
            author_id=str(
                author_channel.get("value")
                if isinstance(author_channel, dict)
                else ""
            ),
            is_own=True,
        )

    def api_delete_comment(self, access_token: str, comment_id: str) -> None:
        self._api(
            "comments",
            access_token,
            {"id": comment_id},
            method="DELETE",
        )

    def api_feed(
        self, access_token: str, feed: str, page_token: str | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        if feed == "subscriptions":
            endpoint = "subscriptions"
            query: dict[str, object] = {
                "part": "snippet",
                "mine": "true",
                "order": "alphabetical",
                "maxResults": 50,
            }
        elif feed == "liked":
            endpoint = "videos"
            query = {"part": "snippet,contentDetails", "myRating": "like", "maxResults": 50}
        else:
            endpoint = "activities"
            query = {"part": "snippet,contentDetails", "mine": "true", "maxResults": 50}
        if page_token:
            query["pageToken"] = page_token
        data = self._api(endpoint, access_token, query)
        return list(data.get("items") or []), data.get("nextPageToken")

    def api_search(
        self, access_token: str, query: str, *, channels: bool = False, limit: int = 18
    ) -> list[MediaItem]:
        data = self._api(
            "search",
            access_token,
            {
                "part": "snippet",
                "q": query,
                "type": "channel" if channels else "video",
                "maxResults": max(1, min(limit, 50)),
            },
        )
        items: list[MediaItem] = []
        for value in data.get("items") or []:
            identity = value.get("id") or {}
            snippet = value.get("snippet") or {}
            thumbnails = list((snippet.get("thumbnails") or {}).values())
            thumbnail = next(
                (
                    candidate.get("url")
                    for candidate in reversed(thumbnails)
                    if candidate.get("url")
                ),
                None,
            )
            if channels:
                channel_id = str(identity.get("channelId") or snippet.get("channelId") or "")
                if not channel_id:
                    continue
                items.append(
                    MediaItem(
                        id=channel_id,
                        title=str(snippet.get("title") or "YouTube channel"),
                        subtitle="YouTube channel",
                        source="youtube-channel",
                        thumbnail_url=str(thumbnail) if thumbnail else None,
                        playable=False,
                        payload={
                            "channel_url": f"https://www.youtube.com/channel/{channel_id}",
                            "channel_avatar_url": str(thumbnail or ""),
                        },
                    )
                )
                continue
            video_id = str(identity.get("videoId") or "")
            if not video_id:
                continue
            items.append(
                self._item(
                    {
                        "id": video_id,
                        "title": snippet.get("title"),
                        "upload_date": snippet.get("publishedAt"),
                        "channel": snippet.get("channelTitle"),
                        "channel_id": snippet.get("channelId"),
                        "channel_url": (
                            f"https://www.youtube.com/channel/{snippet.get('channelId')}"
                            if snippet.get("channelId")
                            else ""
                        ),
                        "thumbnails": thumbnails,
                    }
                )
            )
        return items

    @staticmethod
    def _api(
        endpoint: str,
        access_token: str,
        query: dict[str, object],
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"https://www.googleapis.com/youtube/v3/{endpoint}?{urllib.parse.urlencode(query)}"
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                if response.status == 204:
                    return {}
                return json.load(response)
        except urllib.error.HTTPError as error:
            try:
                detail = json.load(error)
                message = detail.get("error", {}).get("message")
            except (ValueError, AttributeError):
                message = f"HTTP {error.code}"
            raise ServiceError(f"YouTube account request failed: {message}.") from error
        except (OSError, ValueError, urllib.error.URLError, TimeoutError) as error:
            raise ServiceError("Could not reach the YouTube account API.") from error

    @staticmethod
    def _item(entry: dict[str, Any]) -> MediaItem:
        thumbnails = entry.get("thumbnails") or []
        video_id = str(entry.get("id", ""))
        thumbnail = (
            f"https://i.ytimg.com/vi/{urllib.parse.quote(video_id)}/hqdefault.jpg"
            if video_id
            else next(
                (
                    candidate.get("url")
                    for candidate in reversed(thumbnails)
                    if candidate.get("url")
                ),
                entry.get("thumbnail"),
            )
        )
        channel = entry.get("channel") or entry.get("uploader") or "YouTube"
        webpage_url = entry.get("webpage_url") or entry.get("url") or ""
        if not str(webpage_url).startswith(("http://", "https://")):
            webpage_url = f"https://www.youtube.com/watch?v={entry.get('id', '')}"
        return MediaItem(
            id=video_id,
            title=entry.get("title") or "Untitled video",
            subtitle=channel,
            source="youtube",
            kind="video",
            thumbnail_url=thumbnail,
            duration_seconds=entry.get("duration"),
            payload={
                "webpage_url": webpage_url,
                "channel_id": entry.get("channel_id"),
                "channel_url": entry.get("channel_url") or entry.get("uploader_url"),
                **{
                    key: entry[key]
                    for key in ("upload_date", "release_date", "timestamp", "release_timestamp")
                    if entry.get(key)
                },
            },
        )

    @staticmethod
    def _playlist_item(entry: dict[str, Any]) -> MediaItem:
        playlist_id = str(entry.get("id", ""))
        webpage_url = entry.get("webpage_url") or entry.get("url") or ""
        if not str(webpage_url).startswith(("http://", "https://")):
            webpage_url = f"https://www.youtube.com/playlist?list={playlist_id}"
        thumbnails = entry.get("thumbnails") or []
        thumbnail = next(
            (
                candidate.get("url")
                for candidate in reversed(thumbnails)
                if candidate.get("url")
            ),
            entry.get("thumbnail"),
        )
        count = entry.get("playlist_count") or entry.get("video_count")
        return MediaItem(
            id=playlist_id,
            title=entry.get("title") or "Playlist",
            subtitle=f"{count} videos" if count else "Playlist",
            source="youtube-playlist",
            kind="playlist",
            thumbnail_url=str(thumbnail) if thumbnail else None,
            playable=False,
            payload={
                "webpage_url": webpage_url,
                "channel_id": entry.get("channel_id"),
                "channel_url": entry.get("channel_url") or entry.get("uploader_url"),
            },
        )


class SponsorBlockService:
    """Privacy-preserving, read-only SponsorBlock segment lookup."""

    API = "https://sponsor.ajay.app/api/skipSegments"

    def segments(
        self,
        video_id: str,
        categories: tuple[str, ...] = ("sponsor",),
    ) -> list[SponsorSegment]:
        prefix = hashlib.sha256(video_id.encode()).hexdigest()[:4]
        query = urllib.parse.urlencode(
            {
                "categories": json.dumps(categories),
                "actionTypes": json.dumps(["skip"]),
            }
        )
        request = urllib.request.Request(
            f"{self.API}/{prefix}?{query}",
            headers={"Accept": "application/json", "User-Agent": "TubeFin/0.1"},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                values = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return []
            raise ServiceError(f"SponsorBlock request failed with HTTP {error.code}.") from error
        except (OSError, ValueError, urllib.error.URLError, TimeoutError) as error:
            raise ServiceError("Could not reach SponsorBlock.") from error
        matching = next(
            (value for value in values if str(value.get("videoID") or "") == video_id),
            {},
        )
        segments: list[SponsorSegment] = []
        for value in matching.get("segments") or []:
            bounds = value.get("segment") or []
            if len(bounds) != 2 or value.get("actionType", "skip") != "skip":
                continue
            try:
                start, end = float(bounds[0]), float(bounds[1])
            except (TypeError, ValueError):
                continue
            if 0 <= start < end:
                segments.append(
                    SponsorSegment(start, end, str(value.get("category") or "sponsor"))
                )
        return sorted(segments, key=lambda segment: segment.start)


class JellyfinService:
    CLIENT_HEADER = (
        'MediaBrowser Client="TubeFin", Device="Linux Desktop", '
        'DeviceId="tubefin-desktop", Version="1.4.0"'
    )

    def __init__(self, session: JellyfinSession | None = None) -> None:
        self.session = session

    @staticmethod
    def normalize_server(server: str) -> str:
        server = server.strip().rstrip("/")
        if "://" not in server:
            server = f"http://{server}"
        return server

    def authenticate(self, server: str, username: str, password: str) -> JellyfinSession:
        server = self.normalize_server(server)
        data = self._request(
            server,
            "/Users/AuthenticateByName",
            method="POST",
            body={"Username": username, "Pw": password},
            authenticated=False,
        )
        return self._session_from_auth(server, data)

    def initiate_quick_connect(self, server: str) -> tuple[str, str, str]:
        server = self.normalize_server(server)
        enabled = self._request(
            server,
            "/QuickConnect/Enabled",
            authenticated=False,
        )
        if not enabled:
            raise ServiceError("Quick Connect is disabled on this Jellyfin server.")
        result = self._request(
            server,
            "/QuickConnect/Initiate",
            method="POST",
            body={},
            authenticated=False,
        )
        secret = str(result.get("Secret") or "")
        code = str(result.get("Code") or "")
        if not secret or not code:
            raise ServiceError("Jellyfin did not return a Quick Connect code.")
        return server, secret, code

    def complete_quick_connect(
        self,
        server: str,
        secret: str,
        *,
        timeout: int = 180,
    ) -> JellyfinSession:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self._request(
                server,
                "/QuickConnect/Connect",
                query={"Secret": secret},
                authenticated=False,
            )
            if state.get("Authenticated"):
                data = self._request(
                    server,
                    "/Users/AuthenticateWithQuickConnect",
                    method="POST",
                    body={"Secret": secret},
                    authenticated=False,
                )
                return self._session_from_auth(server, data)
            time.sleep(2)
        raise ServiceError("Jellyfin Quick Connect timed out. Request a new code and try again.")

    def authorize_quick_connect(self, code: str) -> None:
        self._request_current(
            "/QuickConnect/Authorize",
            query={"code": code},
            method="POST",
        )

    def _session_from_auth(self, server: str, data: Any) -> JellyfinSession:
        try:
            session = JellyfinSession(
                server_url=server,
                user_id=data["User"]["Id"],
                username=data["User"]["Name"],
                access_token=data["AccessToken"],
            )
        except (KeyError, TypeError) as error:
            raise ServiceError("The server did not return a valid Jellyfin session.") from error
        self.session = session
        return session

    def get_home(self) -> list[MediaSection]:
        self._require_session()
        resume = self._request_current(
            "/Users/{user_id}/Items/Resume",
            query={"Limit": 12, "MediaTypes": "Video", "Recursive": "true"},
        )
        latest = self._request_current(
            "/Users/{user_id}/Items/Latest",
            query={
                "Limit": 12,
                "GroupItems": "true",
                "EnableImages": "true",
                "IncludeItemTypes": "Movie,Episode,Video,MusicVideo",
                "MediaTypes": "Video",
            },
        )
        return [
            MediaSection("Continue watching", self._items(resume.get("Items", []))),
            MediaSection("Recently added", self._items(latest)),
        ]

    def get_libraries(self) -> list[MediaItem]:
        data = self._request_current("/Users/{user_id}/Views")
        return self._items(data.get("Items", []), playable=False)

    def get_items(self, parent_id: str, search: str = "") -> list[MediaItem]:
        query: dict[str, str | int] = {
            "Recursive": "false",
            "SortBy": "SortName",
            "SortOrder": "Ascending",
            "Fields": "Overview,PrimaryImageAspectRatio,MediaSources",
            "ImageTypeLimit": 1,
            "Limit": 100,
        }
        if parent_id:
            query["ParentId"] = parent_id
        if search:
            query.update({"SearchTerm": search, "Recursive": "true"})
        data = self._request_current("/Users/{user_id}/Items", query=query)
        return self._items(data.get("Items", []))

    def browse(self, category: str) -> list[MediaItem]:
        if category == "channels":
            data = self._request_current(
                "/Channels", query={"UserId": self._require_session().user_id}
            )
            return self._items(data.get("Items", []), playable=False)
        item_type = "Movie" if category == "movies" else "Series"
        data = self._request_current(
            "/Users/{user_id}/Items",
            query={
                "Recursive": "true",
                "IncludeItemTypes": item_type,
                "SortBy": "SortName",
                "SortOrder": "Ascending",
                "Fields": "Overview,PrimaryImageAspectRatio,MediaSources",
                "ImageTypeLimit": 1,
                "Limit": 100,
            },
        )
        return self._items(data.get("Items", []))

    def refresh_item_artwork(self, item: MediaItem) -> MediaItem:
        if item.source != "jellyfin" or not item.payload:
            return item
        refreshed = self._item(item.payload, playable=item.playable)
        return MediaItem(
            id=item.id,
            title=item.title,
            subtitle=item.subtitle,
            source=item.source,
            kind=item.kind,
            thumbnail_url=refreshed.thumbnail_url,
            duration_seconds=item.duration_seconds,
            playable=item.playable,
            payload=item.payload,
        )

    def stream_url(self, item: MediaItem) -> str:
        session = self._require_session()
        media_path = "Audio" if item.kind == "Audio" else "Videos"
        return self._url(
            session.server_url,
            f"/{media_path}/{urllib.parse.quote(item.id)}/stream",
            {"Static": "true", "api_key": session.access_token},
        )

    def resolve(self, item: MediaItem) -> ResolvedStream:
        """Resolve Jellyfin media without exposing the access token in a player URI."""
        session = self._require_session()
        media_path = "Audio" if item.kind == "Audio" else "Videos"
        try:
            playback = self._request_current(
                f"/Items/{urllib.parse.quote(item.id)}/PlaybackInfo",
                query={"UserId": session.user_id},
            )
        except ServiceError:
            # Direct play remains useful on older/restricted servers even when
            # PlaybackInfo is unavailable; item payloads may still carry tracks.
            playback = {}
        sources = playback.get("MediaSources") or item.payload.get("MediaSources") or []
        source = sources[0] if sources else {}
        source_id = str(source.get("Id") or "")
        url = self._url(
            session.server_url,
            f"/{media_path}/{urllib.parse.quote(item.id)}/stream",
            {
                "Static": "true",
                **({"MediaSourceId": source_id} if source_id else {}),
            },
        )
        subtitles: list[SubtitleTrack] = []
        for stream in source.get("MediaStreams") or []:
            if stream.get("Type") != "Subtitle":
                continue
            index = stream.get("Index")
            delivery_url = stream.get("DeliveryUrl")
            codec = str(stream.get("Codec") or "vtt")
            if delivery_url:
                subtitle_url = f"{session.server_url.rstrip('/')}{delivery_url}"
            else:
                if index is None or not source_id:
                    continue
                subtitle_url = self._url(
                    session.server_url,
                    (
                        f"/Videos/{urllib.parse.quote(item.id)}/"
                        f"{urllib.parse.quote(source_id)}/Subtitles/{index}/Stream.{codec}"
                    ),
                )
            label = str(
                stream.get("DisplayTitle")
                or stream.get("Title")
                or stream.get("Language")
                or f"Subtitle {stream.get('Index', '')}"
            )
            subtitles.append(
                SubtitleTrack(label, str(stream.get("Language") or "und"), subtitle_url)
            )
        return ResolvedStream(
            url,
            {
                "Authorization": self.CLIENT_HEADER,
                "X-Emby-Token": session.access_token,
            },
            subtitles=subtitles,
            description=str(item.payload.get("Overview") or ""),
            published_date=str(
                item.payload.get("PremiereDate")
                or item.payload.get("ProductionYear")
                or ""
            ),
        )

    def report_playback(
        self,
        item: MediaItem,
        position: float,
        paused: bool,
        *,
        event: str = "progress",
    ) -> None:
        paths = {
            "start": "/Sessions/Playing",
            "progress": "/Sessions/Playing/Progress",
            "stop": "/Sessions/Playing/Stopped",
        }
        try:
            path = paths[event]
        except KeyError as error:
            raise ValueError(f"Unknown playback event: {event}") from error
        self._request_current(
            path,
            method="POST",
            body={
                "ItemId": item.id,
                "PositionTicks": max(0, int(position * 10_000_000)),
                "IsPaused": paused,
                "CanSeek": True,
                "PlayMethod": "DirectPlay",
            },
        )

    def mark_watched(self, item: MediaItem) -> None:
        self._request_current(
            f"/Users/{{user_id}}/PlayedItems/{urllib.parse.quote(item.id)}",
            method="POST",
        )

    def get_item(self, item_id: str) -> MediaItem:
        """Return one library item using the active Jellyfin account."""
        data = self._request_current(
            f"/Users/{{user_id}}/Items/{urllib.parse.quote(item_id)}"
        )
        if not isinstance(data, dict) or not data.get("Id"):
            raise ServiceError("Jellyfin did not return the requested item.")
        return self._item(data)

    def get_series_view(
        self, series_id: str
    ) -> tuple[MediaItem, list[MediaSection], MediaItem | None]:
        """Return series metadata, ordered season groups, and the resume episode."""
        session = self._require_session()
        series = self.get_item(series_id)
        seasons_data = self._request_current(
            f"/Shows/{urllib.parse.quote(series_id)}/Seasons",
            query={
                "UserId": session.user_id,
                "Fields": "Overview,PrimaryImageAspectRatio,MediaSources",
                "EnableImages": "true",
                "EnableUserData": "true",
            },
        )
        seasons = self._items(seasons_data.get("Items", []), playable=False)
        seasons.sort(
            key=lambda value: (
                int(value.payload.get("IndexNumber") or 0) <= 0,
                int(value.payload.get("IndexNumber") or 0),
            )
        )
        sections: list[MediaSection] = []
        all_episodes: list[MediaItem] = []
        for season in seasons:
            episode_data = self._request_current(
                f"/Shows/{urllib.parse.quote(series_id)}/Episodes",
                query={
                    "UserId": session.user_id,
                    "SeasonId": season.id,
                    "Fields": "Overview,PrimaryImageAspectRatio,MediaSources",
                    "EnableImages": "true",
                    "EnableUserData": "true",
                    "SortBy": "SortName",
                    "SortOrder": "Ascending",
                },
            )
            episodes: list[MediaItem] = []
            for episode in self._items(episode_data.get("Items", [])):
                episodes.append(
                    MediaItem(
                        id=episode.id,
                        title=episode.title,
                        subtitle=episode.subtitle,
                        source=episode.source,
                        kind=episode.kind,
                        thumbnail_url=episode.thumbnail_url,
                        duration_seconds=episode.duration_seconds,
                        playable=episode.playable,
                        payload={
                            **episode.payload,
                            "series_metadata": series.payload,
                            "series_title": series.title,
                            "season_metadata": season.payload,
                            "season_title": season.title,
                        },
                    )
                )
            episodes.sort(
                key=lambda value: (
                    int(value.payload.get("ParentIndexNumber") or 0),
                    int(value.payload.get("IndexNumber") or 0),
                )
            )
            if episodes:
                sections.append(MediaSection(season.title, episodes))
                all_episodes.extend(episodes)

        played = [
            episode
            for episode in all_episodes
            if (episode.payload.get("UserData") or {}).get("LastPlayedDate")
            or (episode.payload.get("UserData") or {}).get("PlaybackPositionTicks")
        ]
        resume = max(
            played,
            key=lambda episode: str(
                (episode.payload.get("UserData") or {}).get("LastPlayedDate") or ""
            ),
            default=(all_episodes[0] if all_episodes else None),
        )
        return series, sections, resume

    def download_source(
        self, item: MediaItem
    ) -> tuple[str, dict[str, str], dict[str, str]]:
        """Resolve authenticated media and artwork URLs without persisting tokens."""
        resolved = self.resolve(item)
        session = self._require_session()
        image_tags = item.payload.get("ImageTags") or {}
        image_type = "Thumb" if image_tags.get("Thumb") else "Primary"
        image_tag = str(image_tags.get(image_type) or "")
        artworks: dict[str, str] = {}
        if image_tag:
            artworks["item"] = self._url(
                session.server_url,
                f"/Items/{urllib.parse.quote(item.id)}/Images/{image_type}",
                {"tag": image_tag, "maxWidth": 1280, "quality": 90, "format": "jpg"},
            )
        series_metadata = item.payload.get("series_metadata") or {}
        series_id = str(series_metadata.get("Id") or "")
        series_tags = series_metadata.get("ImageTags") or {}
        series_tag = str(series_tags.get("Primary") or "")
        if series_id and series_tag:
            artworks["series"] = self._url(
                session.server_url,
                f"/Items/{urllib.parse.quote(series_id)}/Images/Primary",
                {"tag": series_tag, "maxWidth": 1280, "quality": 90, "format": "jpg"},
            )
        return resolved.url, resolved.headers, artworks

    def syncplay_groups(self) -> list[dict[str, Any]]:
        data = self._request_current("/SyncPlay/List")
        if not isinstance(data, list):
            return []
        return [value for value in data if isinstance(value, dict)]

    def syncplay_group(self, group_id: str) -> dict[str, Any]:
        data = self._request_current(
            f"/SyncPlay/{urllib.parse.quote(group_id)}"
        )
        return data if isinstance(data, dict) else {}

    def syncplay_create(self, name: str) -> dict[str, Any]:
        data = self._request_current(
            "/SyncPlay/New",
            method="POST",
            body={"GroupName": name.strip() or "TubeFin watch party"},
        )
        return data if isinstance(data, dict) else {}

    def syncplay_join(self, group_id: str) -> None:
        self._request_current(
            "/SyncPlay/Join",
            method="POST",
            body={"GroupId": group_id},
        )

    def syncplay_leave(self) -> None:
        self._request_current("/SyncPlay/Leave", method="POST")

    def syncplay_set_queue(
        self,
        item_ids: list[str],
        playing_index: int,
        position: float,
    ) -> None:
        self._request_current(
            "/SyncPlay/SetNewQueue",
            method="POST",
            body={
                "PlayingQueue": item_ids,
                "PlayingItemPosition": playing_index,
                "StartPositionTicks": max(0, int(position * 10_000_000)),
            },
        )

    def syncplay_pause(self) -> None:
        self._request_current("/SyncPlay/Pause", method="POST")

    def syncplay_unpause(self) -> None:
        self._request_current("/SyncPlay/Unpause", method="POST")

    def syncplay_seek(self, position: float) -> None:
        self._request_current(
            "/SyncPlay/Seek",
            method="POST",
            body={"PositionTicks": max(0, int(position * 10_000_000))},
        )

    def syncplay_ready(
        self,
        playlist_item_id: str,
        position: float,
        paused: bool,
    ) -> None:
        self._request_current(
            "/SyncPlay/Ready",
            method="POST",
            body={
                "When": datetime.now(UTC).isoformat(),
                "PositionTicks": max(0, int(position * 10_000_000)),
                "IsPlaying": not paused,
                "PlaylistItemId": playlist_item_id,
            },
        )

    def _items(
        self,
        entries: Iterable[dict[str, Any]],
        playable: bool | None = None,
    ) -> list[MediaItem]:
        return [
            self._item(entry, playable)
            for entry in entries
            if not self._is_music(entry)
        ]

    @staticmethod
    def _is_music(entry: dict[str, Any]) -> bool:
        """Exclude audio-only Jellyfin entities throughout the video client."""
        return str(entry.get("Type") or "").casefold() in {
            "audio",
            "audiobook",
            "musicalbum",
            "musicartist",
        } or str(entry.get("MediaType") or "").casefold() == "audio" or str(
            entry.get("CollectionType") or ""
        ).casefold() in {"music", "audiobooks"}

    def _item(self, entry: dict[str, Any], playable: bool | None = None) -> MediaItem:
        session = self._require_session()
        item_id = str(entry.get("Id", ""))
        item_type = entry.get("Type", "Video")
        non_playable = {
            "BoxSet",
            "CollectionFolder",
            "Folder",
            "Genre",
            "MusicGenre",
            "Series",
            "Season",
            "MusicAlbum",
            "MusicArtist",
            "Person",
            "PhotoAlbum",
            "Playlist",
            "Studio",
            "UserView",
        }
        image_tags = entry.get("ImageTags") or {}
        image_type = "Thumb" if image_tags.get("Thumb") else "Primary"
        image_tag = image_tags.get(image_type)
        thumbnail = None
        if image_tag:
            thumbnail = self._url(
                session.server_url,
                f"/Items/{urllib.parse.quote(item_id)}/Images/{image_type}",
                {
                    "tag": image_tag,
                    "maxWidth": 640,
                    "quality": 88,
                    "format": "jpg",
                    "api_key": session.access_token,
                },
            )
        ticks = entry.get("RunTimeTicks") or 0
        subtitle = entry.get("SeriesName") or entry.get("ProductionYear") or item_type
        return MediaItem(
            id=item_id,
            title=entry.get("Name") or "Untitled",
            subtitle=str(subtitle),
            source="jellyfin",
            kind=item_type,
            thumbnail_url=thumbnail,
            duration_seconds=int(ticks / 10_000_000) if ticks else None,
            playable=(item_type not in non_playable) if playable is None else playable,
            payload=entry,
        )

    def _request_current(
        self,
        path: str,
        query: dict[str, str | int] | None = None,
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
    ) -> Any:
        session = self._require_session()
        return self._request(
            session.server_url,
            path.format(user_id=urllib.parse.quote(session.user_id)),
            query=query,
            method=method,
            body=body,
        )

    def _request(
        self,
        server: str,
        path: str,
        *,
        method: str = "GET",
        query: dict[str, str | int] | None = None,
        body: dict[str, Any] | None = None,
        authenticated: bool = True,
    ) -> Any:
        url = self._url(server, path, query)
        headers = {"Accept": "application/json", "Authorization": self.CLIENT_HEADER}
        if authenticated:
            session = self._require_session()
            headers["X-Emby-Token"] = session.access_token
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = response.read()
                return json.loads(data) if data else {}
        except urllib.error.HTTPError as error:
            if error.code == 401:
                message = "The username or password is incorrect."
            else:
                message = f"Jellyfin returned HTTP {error.code}."
            raise ServiceError(message) from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise ServiceError(f"Could not reach Jellyfin at {server}.") from error
        except json.JSONDecodeError as error:
            raise ServiceError("Jellyfin returned an unexpected response.") from error

    @staticmethod
    def _url(server: str, path: str, query: dict[str, Any] | None = None) -> str:
        url = f"{server.rstrip('/')}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        return url

    def _require_session(self) -> JellyfinSession:
        if not self.session:
            raise ServiceError("Connect to a Jellyfin server first.")
        return self.session


class SeerrService:
    """Small Seerr API client with API-key and Jellyfin Quick Connect auth."""

    def __init__(
        self,
        base_url: str = "",
        api_key: str = "",
        cookie_path: str | Path | None = None,
    ) -> None:
        self.base_url = self._normalize(base_url)
        self.api_key = api_key.strip()
        self.cookie_path = Path(cookie_path) if cookie_path else None
        self.cookies: http.cookiejar.CookieJar
        if self.cookie_path:
            self.cookies = http.cookiejar.MozillaCookieJar(str(self.cookie_path))
            with suppress(OSError, http.cookiejar.LoadError):
                self.cookies.load(ignore_discard=True, ignore_expires=False)
        else:
            self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )

    @property
    def has_session(self) -> bool:
        return any(not cookie.is_expired() for cookie in self.cookies)

    def clear_session(self) -> None:
        self.cookies.clear()
        if self.cookie_path:
            with suppress(FileNotFoundError):
                self.cookie_path.unlink()

    def _save_session(self) -> None:
        if not self.cookie_path or not isinstance(
            self.cookies, http.cookiejar.FileCookieJar
        ):
            return
        try:
            self.cookie_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.cookies.save(ignore_discard=True, ignore_expires=True)
            self.cookie_path.chmod(0o600)
        except OSError:
            pass

    @staticmethod
    def _normalize(value: str) -> str:
        return value.strip().rstrip("/").removesuffix("/api/v1")

    def configure(self, base_url: str, api_key: str) -> None:
        self.base_url = self._normalize(base_url)
        self.api_key = api_key.strip()

    def discover(self, jellyfin_url: str, configured_url: str = "") -> str:
        candidates: list[str] = []
        if configured_url:
            candidates.append(self._normalize(configured_url))
        try:
            parsed = urllib.parse.urlparse(jellyfin_url)
            if parsed.hostname:
                host = parsed.hostname
                if ":" in host:
                    host = f"[{host}]"
                jellyfin_scheme = parsed.scheme or "http"
                # Seerr commonly listens over plain HTTP on 5055 even when
                # Jellyfin itself sits behind an HTTPS reverse proxy.
                for scheme in dict.fromkeys(("http", jellyfin_scheme, "https")):
                    candidates.append(f"{scheme}://{host}:5055")

                hostname = parsed.hostname
                labels = hostname.split(".")
                if len(labels) > 2 and labels[0].casefold() in {
                    "jellyfin",
                    "media",
                    "jf",
                }:
                    parent = ".".join(labels[1:])
                    for prefix in ("seerr", "jellyseerr", "requests", "overseerr"):
                        candidates.append(f"{jellyfin_scheme}://{prefix}.{parent}")

                origin = f"{jellyfin_scheme}://{host}"
                if parsed.port:
                    origin += f":{parsed.port}"
                for path in ("seerr", "jellyseerr", "requests", "overseerr"):
                    candidates.append(f"{origin}/{path}")
        except ValueError:
            pass
        for candidate in dict.fromkeys(candidates):
            try:
                self.base_url = candidate
                self.status()
                return candidate
            except (ServiceError, ValueError):
                continue
        self.base_url = self._normalize(configured_url)
        return ""

    def status(self) -> dict[str, Any]:
        return self._request("/status", authenticated=False)

    def search(self, query: str, page: int = 1) -> list[dict[str, Any]]:
        result = self._request(
            "/search", query={"query": query, "page": page}
        )
        return list(result.get("results") or []) if isinstance(result, dict) else []

    def request_media(self, media_type: str, media_id: int) -> dict[str, Any]:
        body: dict[str, Any] = {"mediaType": media_type, "mediaId": media_id}
        if media_type == "tv":
            body["seasons"] = "all"
        result = self._request("/request", method="POST", body=body)
        return result if isinstance(result, dict) else {}

    def jellyfin_login(self, username: str, password: str) -> dict[str, Any]:
        result = self._request(
            "/auth/jellyfin",
            method="POST",
            body={"username": username, "password": password},
            authenticated=False,
        )
        return result if isinstance(result, dict) else {}

    def quick_connect_initiate(self) -> dict[str, Any]:
        result = self._request(
            "/auth/jellyfin/quickconnect/initiate",
            method="POST",
            authenticated=False,
        )
        return result if isinstance(result, dict) else {}

    def quick_connect_check(self, secret: str) -> bool:
        result = self._request(
            "/auth/jellyfin/quickconnect/check",
            query={"secret": secret},
            authenticated=False,
        )
        return bool(result.get("authenticated")) if isinstance(result, dict) else False

    def quick_connect_authenticate(self, secret: str) -> dict[str, Any]:
        result = self._request(
            "/auth/jellyfin/quickconnect/authenticate",
            method="POST",
            body={"secret": secret},
            authenticated=False,
        )
        return result if isinstance(result, dict) else {}

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        authenticated: bool = True,
    ) -> Any:
        if not self.base_url:
            raise ServiceError("Seerr is not configured.")
        url = f"{self.base_url}/api/v1{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Accept": "application/json", "User-Agent": "TubeFin/1.3"}
        if authenticated and self.api_key:
            headers["X-Api-Key"] = self.api_key
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, payload, headers, method=method)
        try:
            with self.opener.open(request, timeout=12) as response:
                data = response.read()
            self._save_session()
            return json.loads(data) if data else {}
        except urllib.error.HTTPError as error:
            if error.code in {401, 403}:
                message = "Sign in to Seerr or add its API key in Settings."
            else:
                message = f"Seerr returned HTTP {error.code}."
            raise ServiceError(message) from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise ServiceError(f"Could not reach Seerr at {self.base_url}.") from error
        except json.JSONDecodeError as error:
            raise ServiceError("Seerr returned an unexpected response.") from error


class RecommendationFeed:
    """One lazy extraction keeps YouTube's continuation chain stable across pages."""

    def __init__(self, service: YouTubeService) -> None:
        self.service = service
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.entries = self._entries()
        self.exhausted = False
        self.feedback: dict[str, tuple[str, dict]] = {}

    def _capture_feedback(self, client) -> None:
        # yt-dlp strips card menus when flattening videos. Observe the raw cards
        # on this feed's private extractor, including its continuation responses.
        extractor = client.get_info_extractor("YoutubeTab")
        entries = getattr(extractor, "_entries", None)
        extract = getattr(extractor, "_extract_lockup_view_model", None)
        if not callable(entries) or not callable(extract):
            return
        config = {}

        def tab_entries(*args, **kwargs):
            settings = args[2] if len(args) > 2 else kwargs.get("ytcfg")
            if isinstance(settings, dict):
                for key in ("INNERTUBE_API_KEY", "INNERTUBE_CONTEXT",
                            "INNERTUBE_CONTEXT_CLIENT_NAME"):
                    config[key] = settings.get(key)
            return entries(*args, **kwargs)

        def video(renderer, *args, **kwargs):
            item = extract(renderer, *args, **kwargs)
            if isinstance(item, dict) and item.get("id") and config.get("INNERTUBE_API_KEY"):
                token = self.service._recommendation_feedback_token(renderer, item["id"])
                if token:
                    self.feedback[item["id"]] = (token, config.copy())
            return item

        extractor._entries = tab_entries
        extractor._extract_lockup_view_model = video

    def _entries(self) -> Iterator[MediaItem]:
        cookie_path = self.service._export_browser_cookies()
        try:
            from yt_dlp import YoutubeDL
            with YoutubeDL({
                "cookiefile": cookie_path, "extract_flat": True,
                # The feed carries relative ages. Ask yt-dlp to parse those
                # without resolving a separate watch page for every video.
                "extractor_args": {"youtubetab": {"approximate_date": ["true"]}},
                "lazy_playlist": True, "quiet": True, "no_warnings": True,
                "socket_timeout": 10, "retries": 1, "extractor_retries": 1,
            }) as client:
                self._capture_feedback(client)
                data = client.extract_info(self.service.PERSONAL_FEEDS["home"],
                                           download=False, process=False)
                for _ in range(5):
                    if data.get("_type") not in {"url", "url_transparent"}:
                        break
                    if self.cancelled.is_set():
                        return
                    data = client.extract_info(data["url"], download=False, process=False,
                                               ie_key=data.get("ie_key"))
                if data.get("_type") in {"url", "url_transparent"}:
                    raise ServiceError("YouTube returned too many feed redirects.")
                for entry in data.get("entries") or ():
                    if self.cancelled.is_set():
                        return
                    if entry and not self.service._is_mix_entry(entry):
                        yield self.service._item(entry)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(cookie_path)

    def read_page(self, limit: int = 36) -> tuple[list[MediaItem], bool]:
        with self.lock:
            result = []
            try:
                while len(result) < limit and not self.cancelled.is_set():
                    try:
                        result.append(next(self.entries))
                    except StopIteration:
                        self.exhausted = True
                        break
                return result, self.exhausted
            finally:
                if self.cancelled.is_set():
                    self.entries.close()

    def cancel(self) -> None:
        self.cancelled.set()
        def close() -> None:
            with self.lock:
                self.entries.close()
        threading.Thread(target=close, daemon=True, name="recommendations-close").start()
