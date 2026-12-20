"""Inline fallback using YouTube's watch player in the TubeFin session."""

import json
from urllib.parse import urlencode

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from tubefin.youtube_login import youtube_session  # noqa: E402

# Keep these rules confined to the fallback WebView. In particular, do not
# block googlevideo.com, which also serves the actual movie.
AD_RULES = [
    {"trigger": {"url-filter": pattern}, "action": {"type": "block"}}
    for pattern in (
        r"^https?://([^/]+\.)?doubleclick\.net/",
        r"^https?://([^/]+\.)?googlesyndication\.com/",
        r"^https?://([^/]+\.)?googleadservices\.com/",
        r"^https?://([^/]+\.)?youtube\.com/pagead/",
        r"^https?://([^/]+\.)?youtube\.com/api/stats/ads",
        r"^https?://([^/]+\.)?youtube\.com/youtubei/v1/player/ad_break",
        r"^https?://www\.google\.com/pagead/",
    )
]

# The embed endpoint rejects some perfectly playable watch pages. Keep the
# original player in its DOM so YouTube can update its controls and layout.
PLAYER_STYLE = """
html, body { margin: 0 !important; overflow: hidden !important; background: black !important; }
body * { visibility: hidden !important; }
#movie_player, #movie_player * { visibility: revert !important; }
#movie_player { visibility: visible !important; position: fixed !important;
    inset: 0 !important; z-index: 2147483647 !important;
    width: 100vw !important; height: 100vh !important; background: black !important; }
body *:has(#movie_player) { transform: none !important; contain: none !important;
    overflow: visible !important; clip-path: none !important; }
#movie_player .html5-video-container video.html5-main-video {
    width: 100vw !important; height: 100vh !important; object-fit: contain !important;
    left: 0 !important; top: 0 !important; }
#movie_player .ytp-ad-overlay-container, #movie_player .ytp-ad-image-overlay,
#movie_player .ytp-ad-text-overlay, #movie_player .ytp-size-button,
#movie_player .ytp-miniplayer-button { display: none !important; }
"""

PLAYER_SCRIPT = """
(() => {
    // YouTube also includes in-stream ad placements in the watch page itself.
    // Filter just the initial player payload, leaving media and captions intact.
    let response;
    Object.defineProperty(window, "ytInitialPlayerResponse", {
        configurable: true,
        get: () => response,
        set(value) {
            if (value && typeof value === "object") {
                delete value.adPlacements;
                delete value.adSlots;
                delete value.playerAds;
            }
            response = value;
        }
    });
    const send = value => window.webkit.messageHandlers.tubefin.postMessage(value);
    const player = () => document.getElementById("movie_player");
    let started = false, previous = "", requested = false;
    const interacted = () => { requested = true; };
    for (const event of ["pointerdown", "keydown"])
        document.addEventListener(event, interacted, {once:true, capture:true});
    function fullscreen(event) {
        if (!event.target.closest("#movie_player")) return;
        if (event.type === "click" && !event.target.closest(".ytp-fullscreen-button")) return;
        if (event.type === "dblclick" && event.target.closest("button")) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        send("fullscreen");
    }
    document.addEventListener("click", fullscreen, true);
    document.addEventListener("dblclick", fullscreen, true);
    setInterval(() => {
        const root = player();
        if (!root) return;
        const video = root.querySelector("video");
        if (!started) {
            started = true;
            window.dispatchEvent(new Event("resize"));
            send("ready");
        }
        if (root.classList.contains("ad-showing")) {
            const skip = root.querySelector(
                ".ytp-skip-ad-button, .ytp-ad-skip-button-modern, .ytp-ad-skip-button"
            );
            if (skip && !skip.disabled && skip.getClientRects().length) skip.click();
        }
        if (!video) return;
        if (video.currentTime > 0) requested = true;
        if (!requested && video.paused && video.readyState >= 2) {
            requested = true;
            send("start");
        }
        const state = video.paused ? "paused" : "playing";
        if (previous !== state) { previous = state; send(state); }
    }, 250);
})();
"""


def watch_url(video_id, position):
    params = {"v": video_id}
    if position >= 1:
        params["t"] = f"{int(position)}s"
    return "https://www.youtube.com/watch?" + urlencode(params)


class YouTubePlayer(Gtk.Overlay):
    def __init__(self, parent, item, position):
        super().__init__(hexpand=True, vexpand=True)
        self.owner = parent
        self.url = watch_url(item.id, position)
        self.view = None
        self.timeout = 0
        self.set_child(Gtk.Box())
        self.message = Adw.StatusPage()
        self.add_overlay(self.message)
        self.progress = Gtk.ProgressBar(valign=Gtk.Align.START)
        self.add_overlay(self.progress)
        self._prepare()

    def _prepare(self, *_):
        self._stop()
        self.message.set_child(None)
        self.message.set_paintable(Adw.SpinnerPaintable())
        self.message.set_title("Opening YouTube…")
        self.message.set_description("")
        self.message.set_visible(True)
        self.progress.set_fraction(0)
        self.progress.set_visible(True)
        self.pending = GLib.timeout_add(60, self._load)

    def close(self):
        if self.pending:
            GLib.source_remove(self.pending)
            self.pending = 0
        self._stop()

    def _stop(self):
        if self.timeout:
            GLib.source_remove(self.timeout)
            self.timeout = 0
        view, self.view = self.view, None
        if view:
            view.set_is_muted(True)
            view.stop_loading()
            self.set_child(Gtk.Box())

    def _load(self):
        self.pending = 0
        try:
            gi.require_version("WebKit", "6.0")
            from gi.repository import WebKit

            session = youtube_session(self.owner, self.owner.youtube.cookie_file)
            view = WebKit.WebView(network_session=session)
            self.view = view
            view.get_settings().set_media_playback_requires_user_gesture(False)
            view.get_settings().set_enable_fullscreen(False)
            view.connect("notify::estimated-load-progress", self._progress)
            view.connect("load-failed", self._failed)
            view.connect("web-process-terminated", self._failed)
            manager = view.get_user_content_manager()
            scope = WebKit.UserContentInjectedFrames.TOP_FRAME
            urls = ["https://www.youtube.com/watch*"]
            manager.add_style_sheet(WebKit.UserStyleSheet.new(
                PLAYER_STYLE, scope, WebKit.UserStyleLevel.USER, urls, None
            ))
            manager.connect("script-message-received::tubefin", self._message, view)
            manager.register_script_message_handler("tubefin", None)
            manager.add_script(WebKit.UserScript.new(
                PLAYER_SCRIPT, scope, WebKit.UserScriptInjectionTime.START, urls, None
            ))
            self.set_child(view)
            self.timeout = GLib.timeout_add_seconds(25, self._expired)
            store = WebKit.UserContentFilterStore.new(
                str(self.owner.youtube.cookie_file.parent / "youtube-session/cache/filters")
            )
            store.save("tubefin-ads", GLib.Bytes.new(json.dumps(AD_RULES).encode()),
                       None, self._filtered, view)
        except (ImportError, ValueError, GLib.Error, OSError, TypeError, AttributeError):
            self._failed(self.view)
        return GLib.SOURCE_REMOVE

    def _filtered(self, store, result, view):
        if view is not self.view:
            return
        try:
            view.get_user_content_manager().add_filter(store.save_finish(result))
        except GLib.Error:
            self._failed(view)
            return
        view.load_uri(self.url)

    def _message(self, _manager, value, view):
        if view is not self.view:
            return
        event = value.to_string()
        if event == "ready":
            if self.timeout:
                GLib.source_remove(self.timeout)
                self.timeout = 0
            self.message.set_visible(False)
            self.progress.set_visible(False)
            if self.get_mapped():
                view.grab_focus()
        elif event == "start":
            view.evaluate_javascript(
                "document.querySelector('#movie_player video')?.play().catch(() => {}); void 0",
                -1, None, None, None, None,
            )
        elif event == "fullscreen" and self.get_mapped():
            self.owner._toggle_fullscreen()
        elif event in ("paused", "playing"):
            paused = event == "paused"
            self.owner.mini_play.set_icon_name(
                "media-playback-start-symbolic" if paused else "media-playback-pause-symbolic"
            )
            self.owner.mini_play.set_tooltip_text("Play" if paused else "Pause")

    def toggle_pause(self):
        if self.view:
            self.view.evaluate_javascript(
                """(() => { const v = document.querySelector('#movie_player video');
                if (v) v.paused ? v.play().catch(() => {}) : v.pause(); })()""",
                -1, None, None, None, None,
            )

    def _progress(self, view, _pspec):
        if view is self.view:
            self.progress.set_fraction(view.get_estimated_load_progress())

    def _expired(self):
        self.timeout = 0
        self._failed(self.view)
        return GLib.SOURCE_REMOVE

    def _failed(self, view, *_):
        if view is not self.view:
            return False
        self._stop()
        self.progress.set_visible(False)
        self.message.set_visible(True)
        self.message.set_icon_name("network-error-symbolic")
        self.message.set_title("Couldn’t load YouTube")
        actions = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        retry = Gtk.Button(label="Retry", css_classes=["pill", "suggested-action"])
        retry.connect("clicked", self._prepare)
        actions.append(retry)
        actions.append(Gtk.LinkButton(uri=self.url, label="Open in Browser"))
        self.message.set_child(actions)
        return True
