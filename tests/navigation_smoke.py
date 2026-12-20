"""Send real X11 mouse and keyboard events to an isolated TubeFin window."""

# ruff: noqa: E402
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

private = tempfile.TemporaryDirectory(prefix="tubefin-navigation-")
for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
    os.environ[key] = str(Path(private.name) / key)
    Path(os.environ[key]).mkdir()
server = subprocess.Popen(
    ["Xvfb", "-displayfd", "1", "-screen", "0", "1800x1100x24", "-nolisten", "tcp"],
    stdout=subprocess.PIPE,
    text=True,
)
display = server.stdout.readline().strip()
assert display.isdigit()
os.environ.update(DISPLAY=f":{display}", GDK_BACKEND="x11", GSK_RENDERER="cairo")

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GdkX11", "4.0")
from gi.repository import GdkX11, GLib, Gtk  # noqa: F401

from tubefin.application import TubeFinApplication
from tubefin.models import ChannelDetails, JellyfinSession, MediaItem
from tubefin.widgets import ThumbnailLoader

Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
app = TubeFinApplication(f"com.neg-zero.Tubefin.NavigationSmoke{os.getpid()}")
app.register()
delays = []


def spin(ms=65):
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, lambda: (loop.quit(), False)[1])
    loop.run()


def send(event, expected):
    window = str(w.get_surface().get_xid())
    action = ["key", event] if isinstance(event, str) else ["click", "--delay", "5", str(event)]
    start = time.monotonic()
    subprocess.run(
        [
            "xdotool", "windowfocus", "--sync", window,
            "mousemove", "--window", window, str(w.get_width() // 2), "350", *action,
        ],
        check=True,
    )
    spin()
    assert w._visible_page_name() == expected, (event, expected, w._visible_page_name())
    delays.append(time.monotonic() - start)


def check_compact_search():
    height = w.header_overlay.get_height()
    w.set_default_size(370, 660)
    spin(160)
    assert w.search_button.get_mapped() and not w.global_search.get_mapped()
    assert w.header_overlay.get_height() == height
    w.search_button.emit("clicked")
    spin()
    assert w.global_search.get_mapped() and w.global_search.get_focus_child()
    assert w.header_overlay.get_height() == height
    w.global_search.set_text("fixture")
    send("Escape", "home")
    assert w.search_button.get_mapped()
    send("ctrl+f", "home")
    assert w.global_search.get_mapped() and w.global_search.get_text() == "fixture"
    w.global_search.set_position(3)
    for width in (610, 1200, 370):
        w.set_default_size(width, 660)
        spin(160)
        assert w.header_overlay.get_height() == height
        assert w.global_search.get_mapped() and w.global_search.get_focus_child()
        assert w.global_search.get_position() == 3 and not w.global_search.get_selection_bounds()
    w._browse_cache_put("youtube:videos-search:fixture", [MediaItem("fixture", "Fixture")])
    send("Return", "browse-category")
    assert w.search_button.get_mapped()
    send("ctrl+l", "browse-category")
    assert w.global_search.get_mapped()
    w.search_back.emit("clicked")
    assert w.search_button.get_mapped()
    send(8, "home")
    w.global_search.set_text("")
    w.set_default_size(1200, 800)
    spin(160)
    assert w.global_search.get_mapped() and not w.search_button.get_mapped()
    print("SINGLE_ROW_SEARCH_PASS", "height", height, flush=True)


def check_navigation():
    w._select_page("browse")
    spin()
    w.global_search.set_text("editing")
    w.global_search.set_position(7)
    send("Left", "browse")
    assert w.global_search.get_position() == 6
    send("alt+Left", "home")
    send("alt+Right", "browse")
    send(8, "home")
    send(9, "browse")
    send(8, "home")
    w._select_page("library")
    send(9, "library")
    assert not w.navigation_forward
    assert w.navigation.get_selected_row().get_name() == "library"
    first = MediaItem("first", "First", source="local")
    second = MediaItem("second", "Second", source="local")
    w._show_details(first)
    w._show_details(second)
    w.context_back.emit("clicked")
    assert w.detail_item == first and w.details_title.get_label() == first.title
    send(9, "details")
    assert w.detail_item == second and w.details_title.get_label() == second.title
    send("alt+Left", "details")
    assert w.detail_item == first
    send(8, "library")


def check_shared_grid():
    w._select_page("browse")
    for query in ("first", "second"):
        w._browse_cache_put(f"youtube:videos-search:{query}", [MediaItem(query, query)])
        w.global_search.set_text(query)
        w.global_search.emit("activate")
    send(8, "browse-category")
    assert w.global_search.get_text() == "first"
    assert w.youtube_grid.flow.get_first_child().get_child().item.id == "first"
    send("alt+Right", "browse-category")
    assert w.global_search.get_text() == "second"
    assert w.youtube_grid.flow.get_first_child().get_child().item.id == "second"
    # A slow response or error from a previous location cannot replace this one.
    w.global_search.set_text("slow")
    w.global_search.emit("activate")
    _, loaded, failed = worker.call_args.args
    send("alt+Left", "browse-category")
    loaded([MediaItem("stale", "Stale")])
    failed(ValueError("old error"))
    assert not w.youtube_grid.status.get_visible()
    assert w.youtube_grid.flow.get_first_child().get_child().item.id == "second"

    w.jellyfin.session = JellyfinSession("https://media.example", "user", "Test", "fixture")
    folder = MediaItem("folder", "Folder", source="jellyfin", playable=False)
    w._browse_cache_put("jellyfin:user:category:shows", [folder])
    w._browse_cache_put("jellyfin:user:parent:folder", [MediaItem("episode", "Episode")])
    w._open_browse_category("shows")
    w._activate_item(folder)
    assert w.browse_location.parent_id == "folder"
    send(8, "browse-category")
    assert w.jellyfin_grid.flow.get_first_child().get_child().item.id == "folder"
    send(9, "browse-category")
    assert w.jellyfin_grid.flow.get_first_child().get_child().item.id == "episode"


def check_tuner():
    w.feed_sample = [
        MediaItem("a", "Travel", "A", source="youtube", duration_seconds=900),
        MediaItem("b", "Robotics", "B", source="youtube", duration_seconds=600),
        MediaItem("c", "Robotics", "C", source="youtube", duration_seconds=2400),
    ]
    def open_tuner():
        w.lookup_action("tune-recommendations").activate(None)
        spin(120)
        return next(win for win in Gtk.Window.list_toplevels()
                    if win.get_title() == "Tune Recommendations" and win.get_visible())

    dialog = open_tuner()
    assert dialog.get_mapped()
    theme = Gtk.IconTheme.get_for_display(dialog.get_display())
    for page in dialog.stack.get_pages():
        assert theme.has_icon(page.get_icon_name()), page.get_icon_name()
    assert dialog.split.get_show_sidebar()
    picker = dialog.controls["preferred"]
    picker.set_expanded(True)
    picker.suggested.get_first_child().emit("clicked")
    assert picker.get_text() == "robotics"
    picker.selected.get_first_child().emit("clicked")
    assert not picker.get_text()
    dialog.set_default_size(360, 640)
    spin(100)
    assert dialog.split.get_collapsed() and not dialog.split.get_show_sidebar()
    dialog.split.set_show_sidebar(True)
    spin()
    assert dialog.summary.get_mapped()
    dialog.split.set_show_sidebar(False)
    dialog.stack.set_visible_child_name("ranking")
    assert dialog.controls["personalize"].get_active()
    dialog.controls["personalize"].set_active(False)
    assert not dialog.discovery_row.get_sensitive()
    dialog.controls["personalize"].set_active(True)
    dialog.controls["prompt"].set_text("Only robotics under 30 minutes, hide watched")
    dialog.interpret.emit("clicked")
    assert dialog.controls["preferred"].get_text() == "robotics"
    assert dialog.controls["history"].get_selected() == 2
    assert "1 of 3" in dialog.summary.get_label(), dialog.summary.get_label()
    dialog.controls["min_minutes"].set_value(50)
    spin(120)
    assert not dialog.apply.get_sensitive()
    dialog.close()
    assert not w.feed_preferences.options["preferred"]
    dialog = open_tuner()
    picker = dialog.controls["preferred"]
    picker.entry.set_text("robotics")
    picker.entry.emit("activate")
    dialog.controls["youtube_weight"].set_value(0)
    spin(130)
    assert "Robotics" in dialog.preview[0].get_label()
    dialog.apply.emit("clicked")
    assert w.feed_preferences.options["preferred"] == "robotics"
    assert w.feed_preferences.options["youtube_weight"] == 0
    print("TUNER_PROMPT_FILTER_PREVIEW_CANCEL_APPLY_PASS", flush=True)


def check_channel():
    url = "https://youtube.example/@channel"
    videos = [MediaItem(str(i), f"Video {i}", source="youtube") for i in range(60)]
    w.channel_grid.on_preview = None
    w.subscriptions_grid.on_preview = None
    w.channel_url = url
    w._load_channel(1)
    first = ChannelDetails("id", "Example", url, "Hello\nWorld", 12000,
                           videos=videos[:1], continuation="2")
    w._channel_loaded(first)
    spin(160)
    assert w.channel_loading and w.channel_more_spinner.get_visible()
    assert w.channel_about.get_child().get_first_child().get_label() == "Hello World"
    assert w.channel_subscriber_count.get_label() == "12K subscribers"
    w.channel_about.emit("clicked")
    spin()
    about = next(win for win in Gtk.Window.list_toplevels()
                 if win.get_title() == "About this channel")
    assert about.get_mapped()
    about.close()
    w._channel_loaded(ChannelDetails("id", "Example", url, videos=videos[:48],
                                     continuation="3"), 2)
    spin()
    assert len(w.channel_ids) == 48 and not w.channel_loading
    assert w.current_channel.description == first.description
    adjustment = w.channel_grid.scroller.get_vadjustment()
    adjustment.set_value(adjustment.get_upper())
    spin()
    assert w.channel_loading and w.channel_page == 2
    w._channel_error(ValueError("Test failure"), 3)
    assert w.channel_grid.more.get_label() == "Try again"
    w.channel_grid.more.emit("clicked")
    assert w.channel_loading
    w._channel_loaded(ChannelDetails("id", "Example", url, videos=videos[47:]), 3)
    spin()
    assert len(w.channel_ids) == 60 and not w.channel_grid.more.get_visible()
    assert len(list(w.channel_grid.flow)) == 60
    w._set_visible_page("subscriptions")
    w._select_subscription_feed_channel("id", url, "Example")
    w._subs_channel_loaded(w.subs_feed_generation, 1, True, first)
    spin(150)
    assert w.subs_about.get_visible() and w.subs_feed_loading
    w._subs_channel_loaded(w.subs_feed_generation, 2, False,
                           ChannelDetails("id", "Example", url, videos=videos[:25]))
    assert len(w.subs_feed_items) == 25 and not w.subscriptions_grid.more.get_visible()
    w._select_subscription_feed_channel("id", url, "Example")
    assert w.subs_about.get_visible() and w.subs_channel.description == first.description
    print("CHANNEL_DETAILS_AUTOFILL_SCROLL_RETRY_AND_SUBSCRIPTIONS_PASS", flush=True)


def check_youtube_recovery():
    from tubefin.models import Availability, ResolvedStream
    from tubefin.services import ContentUnavailableError, ServiceError
    from tubefin.youtube_playback import watch_url

    item = MediaItem("NbfLDjUsPhM", "Video", source="youtube")
    assert watch_url(item.id, 38.8).endswith("v=NbfLDjUsPhM&t=38s")
    with patch("tubefin.application.run_async") as jobs:
        w._begin_playback(item)
        request = w.playback_request
        spin()
        assert w.player_status.get_mapped() and w.playback_timeout
        w._playback_error(ServiceError("stale"), request - 1)
        assert not w.web_player
        w._playback_error(ContentUnavailableError("Private", Availability.PRIVATE), request)
        assert not w.web_player and w.web_play_button.get_visible()
        assert not w.playback_timeout
        w._begin_playback(item)
        w.last_playback_position = 38.8
        w._mpv_error("loading failed")
        assert w.playback_retry_item_id == item.id
        on_ready = jobs.call_args.args[1]
        with patch.object(w.mpv_player, "load") as load:
            on_ready(ResolvedStream("https://example.test/video"))
            assert load.call_count == 1 and w.mpv_player.pending_seek == 38.8
            w._mpv_ready()
            assert not w.playback_timeout
            request = w.playback_request
            w._mpv_error("loading failed")
            assert w.web_player and w.web_player.url.endswith("&t=38s")
            assert w.playback_request != request
            assert w.player_engines.get_visible_child() == w.web_player
            assert w.fallback_badge.get_visible() and not w.mpv_player.controls.get_visible()
            assert w.web_player.get_root() == w
            w._set_visible_page("browse-category")
            assert not w.fallback_badge.get_visible()
            w._show_player()
            assert w.fallback_badge.get_visible()
            on_ready(ResolvedStream("https://example.test/late"))
            assert load.call_count == 1
            w._stop_playback()
            assert not w.web_player and not w.playback_timeout
        w._begin_playback(item)
        request = w.playback_request
        w._cancel_playback_timeout()
        with patch.object(w, "_player_is_fullscreen", return_value=True), patch.object(
            w, "_toggle_fullscreen"
        ) as toggle:
            w._slow_youtube(request)
            toggle.assert_not_called()
        assert w.web_player and w.web_player.pending
        w._begin_playback(item)
        assert not w.web_player
        assert w.player_engines.get_visible_child_name() == "native"
        assert not w.fallback_badge.get_visible() and w.mpv_player.controls.get_visible()
        w._slow_youtube(request)
        assert not w.web_player and w.playback_timeout
        w._stop_playback()
    print("YOUTUBE_RECOVERY_RETRY_SEEK_TIMEOUT_STALE_CALLBACK_PASS", flush=True)


def check_player():
    link = "https://www.youtube.com/watch?v=clip&list=PLdemo&t=2s"
    w.current_item = MediaItem("clip", "Clip", source="youtube", payload={"webpage_url": link})
    w._show_player()
    spin()
    w.mpv_player.grab_focus()
    w.mpv_player.seek_relative = Mock()
    send(3, "player")
    assert w.video_menu.get_mapped()
    menu_height = w.video_menu.get_height()
    send("Escape", "player")
    assert not w.video_menu.get_visible()
    # Xvfb uses the evdev map. Asking xdotool for F10 by name can also
    # synthesize Alt from another level of the key. Send physical F10.
    send("shift+76", "player")
    assert w.video_menu.get_mapped()
    assert w.video_menu.get_height() == menu_height
    subprocess.run(["xdotool", "key", "Down", "Down", "Return"], check=True)
    spin()
    assert w.loop_mode == "video" and w.mpv_player.loop_file
    assert w.loop_video_check.get_active() and not w.video_menu.get_visible()
    send(3, "player")
    assert w.video_menu.activate_action("video.loop", None)
    assert w.loop_mode == "off" and not w.mpv_player.loop_file
    w.mpv_player.last_position = 75.8
    copied = []
    for action, expected in (
        ("video.copy", link),
        ("video.copy-time", "https://www.youtube.com/watch?v=clip&list=PLdemo&t=75s"),
    ):
        copied.clear()
        assert w.video_menu.activate_action(action, None)
        w.get_clipboard().read_text_async(
            None, lambda clipboard, result: copied.append(clipboard.read_text_finish(result))
        )
        spin()
        assert copied == [expected], copied
    w.video_menu.popdown()
    spin()
    assert w._share_url(MediaItem("clip", "Local", source="local")) == ""
    jellyfin = MediaItem("episode", "Episode", source="jellyfin")
    assert w._share_url(jellyfin) == "https://media.example/web/#/details?id=episode"
    offline = MediaItem("clip", "Offline", source="offline", payload={"original_source": "youtube"})
    assert w._share_url(offline, at_seconds=5) == "https://www.youtube.com/watch?v=clip&t=5s"
    print("VIDEO_CONTEXT_MENU_ESCAPE_KEYBOARD_LOOP_CLIPBOARD_PASS", flush=True)
    send("Left", "player")
    send("alt+Left", "browse-category")
    assert w.mini_player.get_visible()
    assert not w.player_collapse.get_visible()
    send("alt+Right", "player")
    assert not w.mini_player.get_visible()
    send(8, "browse-category")
    send(9, "player")
    w.mpv_player.seek_relative.assert_called_once_with(-10)
    send(8, "browse-category")
    w._close_mini_player()
    send(9, "browse-category")
    assert not w.navigation_forward


def check_queue():
    def row(index):
        # A recycled row can still have its old position while GTK allocates
        # the replacement after a drop or removal.
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline:
            for item, widget in w.queue_rows.items():
                if item.get_position() == index and widget.get_mapped() and widget.get_width():
                    return widget
            spin(10)
        raise AssertionError(f"Queue row {index} did not appear")

    def bounds(widget):
        ok, rect = widget.compute_bounds(w)
        assert ok
        return rect

    def move(widget):
        rect = bounds(widget)
        tx, ty = w.get_surface_transform()
        scale = w.get_scale_factor()
        x = round((rect.get_x() + rect.get_width() / 2 + tx) * scale)
        y = round((rect.get_y() + rect.get_height() / 2 + ty) * scale)
        subprocess.run(
            ["xdotool", "mousemove", "--window", str(w.get_surface().get_xid()), str(x), str(y)],
            check=True,
        )
        spin()

    def button(event):
        subprocess.run(["xdotool", event, "1"], check=True)
        spin()

    w.queue = [MediaItem(str(i), f"Episode {i}", source="local") for i in range(5000)]
    w.queue[0].title = "A very long title with a wide range of words " * 4
    w.queue_index = 0
    w.current_item = w.queue[0]
    w._show_player()
    w.set_default_size(370, 660)
    spin(150)
    start = time.monotonic()
    w._refresh_queue()
    w.queue_button.set_active(True)
    spin(140)
    assert row(0).get_mapped() and row(0).has_css_class("current")
    assert time.monotonic() - start < 0.4
    assert len(w.queue_rows) < len(w.queue)
    panel = bounds(w.player_queue_panel)
    line = bounds(row(0))
    left = line.get_x() - panel.get_x()
    right = panel.get_x() + panel.get_width() - line.get_x() - line.get_width()
    assert abs(left - right) <= 1, (left, right)
    assert line.get_x() == bounds(w.queue_clear_button).get_x()
    assert line.get_width() == bounds(w.queue_clear_button).get_width()
    grip = row(0).get_first_child()
    assert grip.get_icon_name() == "list-drag-handle-symbolic" and grip.get_mapped()
    assert grip.get_next_sibling().get_child().get_layout().get_line_count() == 2
    with patch.object(w, "_begin_playback") as play:
        move(grip)
        button("mousedown")
        # Cross the drag threshold and each intermediate row before releasing.
        step = round(bounds(row(1)).get_height() * w.get_scale_factor() / 4)
        for _ in range(7):
            subprocess.run(["xdotool", "mousemove_relative", "--", "0", str(step)], check=True)
            spin(30)
        move(row(2).get_first_child())
        button("mouseup")
        play.assert_not_called()
        assert w.queue_index == 2 and row(2).has_css_class("current")
        assert w.queue[2] == w.current_item and not w.mpv_player.swipe_suppressed
        move(row(0).get_last_child())
        button("click")
        assert len(w.queue) == 4999 and w.queue_index == 1
        move(row(2).get_first_child().get_next_sibling())
        button("click")
        play.assert_called_once_with(w.queue[2], reveal_player=True)
        assert row(2).has_css_class("current") and not row(1).has_css_class("current")
    w.queue_clear_button.emit("clicked")
    spin()
    assert w.queue_empty.get_mapped() and not w.queue_clear_button.get_sensitive()
    print("QUEUE_GUTTERS_GRIP_DRAG_REMOVE_PLAY_CLEAR_PASS", flush=True)


try:
    with (
        patch("tubefin.application.run_async") as worker,
        patch.object(ThumbnailLoader, "load"),
    ):
        app.activate()
        w = app.window
        w.set_default_size(1200, 800)
        w.youtube_grid.on_preview = None
        spin(180)
        check_compact_search()
        check_navigation()
        check_tuner()
        check_channel()
        check_shared_grid()
        check_youtube_recovery()
        check_player()
        check_queue()
        assert max(delays) < 0.4, delays
        print("NAVIGATION_PASS", "max_input_check_ms", round(max(delays) * 1000, 1))
finally:
    if app.window:
        app.window._close_player()
        app.window.destroy()
    server.terminate()
    server.wait(timeout=5)
