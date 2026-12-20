"""Last-resort playback through the official watch page in TubeFin's session."""

from urllib.parse import urlencode, urlsplit

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from tubefin.youtube_login import youtube_session  # noqa: E402


def watch_url(video_id, position):
    params = {"v": video_id}
    if position >= 1:
        params["t"] = f"{int(position)}s"
    return "https://www.youtube.com/watch?" + urlencode(params)


class YouTubePlayer(Adw.Window):
    def __init__(self, parent, item, position):
        super().__init__(transient_for=parent, destroy_with_parent=True, title="YouTube Player")
        self.set_default_size(1100, 740)
        self.url = watch_url(item.id, position)
        self.view = None
        self.toolbar = Adw.ToolbarView()
        self.set_content(self.toolbar)
        header = Adw.HeaderBar()
        self.heading = Adw.WindowTitle(title=item.title, subtitle="YouTube")
        header.set_title_widget(self.heading)
        self.retry = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Reload video")
        self.retry.connect("clicked", self._load)
        header.pack_start(self.retry)
        browser = Gtk.Button(icon_name="external-link-symbolic", tooltip_text="Open in browser")
        browser.connect("clicked", lambda *_: Gtk.UriLauncher.new(self.url).launch(self, None))
        header.pack_end(browser)
        self.toolbar.add_top_bar(header)
        self.progress = Gtk.ProgressBar()
        self.toolbar.add_top_bar(self.progress)
        self.message = Adw.StatusPage(title="Opening YouTube…", paintable=Adw.SpinnerPaintable())
        self.toolbar.set_content(self.message)
        self.connect("close-request", self._closed)
        # Present feedback before initializing WebKit on the first failure.
        self.pending = GLib.timeout_add(60, self._load)
        self.retry.set_sensitive(False)

    def _closed(self, *_):
        if self.pending:
            GLib.source_remove(self.pending)
            self.pending = 0
        self._stop()
        return False

    def _stop(self):
        view, self.view = self.view, None
        if view:
            view.set_is_muted(True)
            view.stop_loading()
            self.toolbar.set_content(self.message)

    def _load(self, *_):
        self.pending = 0
        self._stop()
        self.retry.set_sensitive(True)
        try:
            gi.require_version("WebKit", "6.0")
            from gi.repository import WebKit

            parent = self.get_transient_for()
            session = youtube_session(parent, parent.youtube.cookie_file)
            view = WebKit.WebView(network_session=session)
            view.get_settings().set_media_playback_requires_user_gesture(False)
            view.get_settings().set_enable_fullscreen(True)
            view.connect("load-changed", self._loaded)
            view.connect("enter-fullscreen", self._fullscreen, True)
            view.connect("leave-fullscreen", self._fullscreen, False)
            view.connect("notify::estimated-load-progress", self._progress)
            view.connect("load-failed", self._failed)
            view.connect("web-process-terminated", self._failed)
            self.view = view
            self.toolbar.set_content(view)
            self.progress.set_visible(True)
            self.progress.set_fraction(0)
            view.load_uri(self.url)
        except (ImportError, ValueError, GLib.Error, OSError, TypeError, AttributeError):
            self._failed(self.view)
        return GLib.SOURCE_REMOVE

    def _loaded(self, view, event):
        from gi.repository import WebKit

        if view is not self.view or event != WebKit.LoadEvent.FINISHED:
            return
        uri = urlsplit(view.get_uri() or "")
        if uri.hostname == "www.youtube.com" and uri.path == "/watch":
            # A user-initiated play can land on a paused web player. Ask once
            # during startup, never resume a later user pause or skip an ad.
            view.evaluate_javascript(
                """(() => {
                    let remaining = 40;
                    const timer = setInterval(() => {
                        const video = document.querySelector("video");
                        if (--remaining <= 0 || video?.currentTime > 0) clearInterval(timer);
                        else if (video?.paused && video.readyState >= 2) {
                            clearInterval(timer);
                            video.play().catch(() => {});
                        }
                    }, 250);
                    for (const event of ["pointerdown", "keydown"])
                        document.addEventListener(event, () => clearInterval(timer), {once:true});
                })()""",
                -1, None, None, None, None,
            )

    def _fullscreen(self, view, enabled):
        if view is self.view:
            self.toolbar.set_reveal_top_bars(not enabled)
            if enabled:
                self.fullscreen()
            else:
                self.unfullscreen()
        return False

    def _progress(self, view, _pspec):
        if view is self.view:
            fraction = view.get_estimated_load_progress()
            self.progress.set_fraction(fraction)
            self.progress.set_visible(fraction < 1)
            self.heading.set_subtitle(urlsplit(view.get_uri() or "").hostname or "YouTube")

    def _failed(self, view, *_):
        if view is not self.view:
            return False
        self._fullscreen(view, False)
        self._stop()
        self.progress.set_visible(False)
        self.message.set_icon_name("network-error-symbolic")
        self.message.set_title("Couldn’t load YouTube")
        self.message.set_description("Reload the video or open it in your browser.")
        self.message.set_child(Gtk.LinkButton(uri=self.url, label="Open in Browser"))
        return True
