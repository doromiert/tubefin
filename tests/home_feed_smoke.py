"""Native GTK feed window, reload cancellation, scroll gesture and scaling checks."""

# ruff: noqa: E402
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

private = tempfile.TemporaryDirectory(prefix="tubefin-home-")
for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
    os.environ[key] = str(Path(private.name) / key)
    Path(os.environ[key]).mkdir()
server = subprocess.Popen(
    [shutil.which("Xvfb"), "-displayfd", "1", "-screen", "0", "4800x2800x24", "-nolisten", "tcp"],
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
    text=True,
)
os.environ.update(
    DISPLAY=":" + server.stdout.readline().strip(), GDK_BACKEND="x11", GSK_RENDERER="cairo"
)
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GdkX11", "4.0")
from gi.repository import GdkX11, GLib, Gtk  # noqa: F401

from tubefin.application import MAX_EMPTY_RECOMMENDATION_PAGES, TubeFinApplication
from tubefin.models import MediaItem, YouTubeBrowserSession
from tubefin.widgets import ThumbnailLoader

Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
app = TubeFinApplication(f"com.neg-zero.Tubefin.FeedSmoke{os.getpid()}")
errors = []
items = [
    MediaItem(
        str(i), f"Video {i}", source="youtube", duration_seconds=3691,
        payload={"upload_date": "20250308"} if i % 2 == 0 else {"timestamp": 1704067200},
    )
    for i in range(5000)
]
toasts = []
gaps = []
last = time.monotonic()


def heartbeat():
    global last
    now = time.monotonic()
    gaps.append(now - last)
    last = now
    return GLib.SOURCE_CONTINUE


def later(callback, delay=200):
    def run():
        try:
            print("STEP", callback.__name__, flush=True)
            callback()
        except BaseException as error:
            import traceback

            traceback.print_exc()
            errors.append(error)
            app.quit()
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(delay, run)


def setup(*_):
    global w
    w = app.window
    w.toast_overlay.add_toast = toasts.append
    # Only Recommended enabled and Jellyfin connected used to leave a false
    # empty state on screen while the cookie check ran or when it failed.
    hidden = w.hidden_home_sections
    w.hidden_home_sections = set(w.home_section_order) - {"recommendations"}
    with (
        patch.object(w.jellyfin, "session", Mock()),
        patch.object(w.youtube, "browser", "tubefin"),
        patch("tubefin.application.run_async") as dispatch,
    ):
        w.youtube_browser_checking = True
        w._load_home_sections()
        assert not w.home_empty.get_visible() and w.recommendation_spinner.get_spinning()
        w._youtube_browser_failed(ValueError("expired"), notify=False)
        assert not w.home_empty.get_visible() and w.home_sign_in.get_visible()
        assert w.home_footer.get_visible_child_name() == "retry"
        w.recommendation_retry.emit("clicked")
        assert w.recommendation_spinner.get_spinning()
        assert dispatch.call_args.args[0] == w.youtube.browser_session
        dispatch.call_args.args[2](ValueError("expired"))
        w._refresh_home()
        assert w.youtube_browser_checking and w.recommendation_spinner.get_spinning()
        with patch.object(w, "_sync_online_subscriptions"), patch.object(w, "_sync_online_history"):
            dispatch.call_args.args[1](YouTubeBrowserSession("tubefin", "fixture", "Test"))
        assert w.recommendation_loading and not w.home_sign_in.get_visible()
    w.hidden_home_sections = hidden
    w.youtube_browser_session = YouTubeBrowserSession("tubefin", "fixture", "Test")
    w.home_signed_out.set_visible(False)
    w.youtube.channel_avatar = lambda _: None
    w._sync_online_subscriptions = lambda: None
    w._sync_online_history = lambda: None
    w.youtube.dismiss_recommendation = Mock()

    def feed(*pages):
        source = Mock()
        source.read_page.side_effect = pages
        return source

    # Exact page boundary, a fully overlapping page, a partial last page,
    # then a broken request. Exercise real async dispatch and GTK scrolling.
    w.youtube.recommendation_feed = Mock(side_effect=[
        feed((items[:36], False), ([], True)),
        feed((items[:36], False), (items[36:70], True)),
        feed(OSError("temporary interruption")),
        feed((items[70:104], True)),
        feed(OSError("offline")),
        feed(OSError("offline")),
        feed((items[104:138], True)),
    ])
    with patch.object(w.channel_grid, "on_preview", None):
        w.channel_grid.set_items(items[:1])
        w.channel_grid.append_items(items[1:2])
        for index in range(2):
            card = w.channel_grid.flow.get_child_at_index(index).get_child()
            def labels(widget):
                if isinstance(widget, Gtk.Label):
                    yield widget.get_label()
                for child in widget:
                    yield from labels(child)
            assert items[index].publication_label in labels(card)
        w.channel_grid.set_items([])
    w._load_home_sections()
    later(first_page)


def scroll_to_end(callback):
    global saved_shelf, saved_position
    saved_shelf = w.recommendation_shelf
    a = w.home_scroller.get_vadjustment()
    a.set_value(a.get_upper())
    saved_position = a.get_value()
    assert saved_position > 0
    later(callback)


def first_page():
    assert len(w.recommendation_items) == 36
    assert w.youtube.recommendation_feed.call_count == 1
    w._dismiss_recommendation(w.recommendation_items[0])
    w.locally_marked_watched.add(("youtube", "36"))
    scroll_to_end(renewed_page)


def check_append(end):
    assert w.recommendation_shelf is saved_shelf
    assert w.home_scroller.get_vadjustment().get_value() == saved_position
    assert [item.id for item in saved_shelf.items] == [str(i) for i in range(1, end) if i != 36]


def renewed_page():
    check_append(70)
    assert w.youtube.recommendation_feed.call_count == 2
    scroll_to_end(recovered_page)


def recovered_page():
    check_append(104)
    assert w.youtube.recommendation_feed.call_count == 4
    scroll_to_end(retry_page)


def retry_page():
    check_append(104)
    assert w.youtube.recommendation_feed.call_count == 6
    assert w.recommendation_retry.get_mapped()
    w.recommendation_retry.emit("clicked")
    assert w.recommendation_spinner.get_spinning()
    later(retried_page)


def retried_page():
    check_append(138)
    assert w.youtube.recommendation_feed.call_count == 7
    assert w.home_footer.get_visible_child_name() == "idle"
    print("HOME_CHAIN_RENEWAL_DEDUPLICATION_AND_RETRY_PASS", flush=True)
    w.locally_marked_watched.remove(("youtube", "36"))
    w.home_scroller.get_vadjustment().set_value(0)
    assert not w.feed_preferences.allows(items[0])
    w.feed_preferences.dismissed.clear()
    w.feed_preferences.skips.clear()
    w._load_home_sections(ready_page=(items, True))
    later(scrolled)


def check_badges(card):
    badges = {}

    def find_badges(widget):
        if isinstance(widget, Gtk.Label) and widget.has_css_class("thumbnail-badge"):
            ok, bounds = widget.compute_bounds(card)
            assert ok
            if widget.get_label() == card.item.publication_label:
                assert widget.get_label()[0].isdigit()
                estimated = "timestamp" in card.item.payload
                assert widget.get_tooltip_text() == (
                    "Estimated publication date" if estimated else "Release date"
                )
            badges[widget.get_label()] = bounds
        child = widget.get_first_child()
        while child:
            find_badges(child)
            child = child.get_next_sibling()

    find_badges(card)
    published = badges[card.item.publication_label]
    duration = badges["1:01:31"]
    assert published.get_x() + published.get_width() < duration.get_x()
    assert published.get_y() == duration.get_y()


def check_window():
    shelf = w.recommendation_shelf
    start, end = shelf.window_range
    limit = (math.ceil(3 * w.home_scroller.get_height() / shelf.row_height) + 2) * shelf.columns
    assert len(shelf.cards()) <= limit, (len(shelf.cards()), limit)
    assert [x.item.id for x in shelf.cards()] == [x.id for x in shelf.items[start:end]]
    for card in shelf.cards()[:2]:
        check_badges(card)
    a = w.home_scroller.get_vadjustment()
    print(
        "LIVE_WINDOW",
        start,
        end,
        len(shelf.cards()),
        "ADJ",
        a.get_value(),
        a.get_upper(),
        a.get_page_size(),
        "SIZE",
        w.home_scroller.get_width(),
        w.home_scroller.get_height(),
        "ITEMS",
        len(shelf.items),
        "BOTTOM",
        shelf.bottom_space.get_size_request(),
        "REVEAL",
        shelf.revealer.get_child_revealed(),
        "MEASURE",
        shelf.measure(Gtk.Orientation.VERTICAL, shelf.get_width()),
        flush=True,
    )


def scrolled():
    check_window()
    w.home_scroller.get_vadjustment().set_value(10000)
    later(dismiss_deep_card)


def dismiss_deep_card():
    shelf = w.recommendation_shelf
    adjustment = w.home_scroller.get_vadjustment()
    position = adjustment.get_value()
    first = shelf.visible_range[0]
    target = shelf.items[first + shelf.columns]
    card = next(card for card in shelf.cards() if card.item.id == target.id)

    def descendants(widget):
        yield widget
        for child in widget:
            yield from descendants(child)

    w.recommendation_feedback[target.id] = ("original-card", {"context": "test"})
    menu = next(c for c in descendants(card) if isinstance(c, Gtk.MenuButton))
    menu.grab_focus()
    menu.popup()

    def dismiss():
        label = next(c for c in descendants(menu.get_popover())
                     if isinstance(c, Gtk.Label) and c.get_label() == "Not interested")
        button = label.get_ancestor(Gtk.Button)
        button.grab_focus()
        button.emit("clicked")
        later(verify)

    def verify():
        w.youtube.dismiss_recommendation.assert_called_once_with(
            "original-card", {"context": "test"}
        )
        assert target.id not in w.recommendation_feedback
        assert target.id not in {v.id for v in shelf.items}
        assert abs(adjustment.get_value() - position) < 1, (position, adjustment.get_value())
        check_window()
        print("DEEP_DISMISS_POSITION_PASS", flush=True)
        cancel_reload()

    later(dismiss, 60)


def cancel_reload():
    global saved_shelf, saved_position
    check_window()
    assert w.recommendation_shelf.window_range[0] > 0
    saved_shelf = w.recommendation_shelf
    saved_position = w.home_scroller.get_vadjustment().get_value()
    # Hold completion so Cancel can race a late successful response deterministically.
    pending = []
    fake = Mock()
    w.youtube.recommendation_feed = lambda: fake
    with patch("tubefin.application.run_async", side_effect=lambda op, ok, err: pending.append(ok)):
        app.lookup_action("reload").activate(None)
    assert w.home_pull_refreshing
    assert toasts[-1].get_button_label() == "Cancel"
    toasts[-1].emit("button-clicked")
    fake.cancel.assert_called_once()
    pending[0](([MediaItem("new", "Replacement", source="youtube")], True))
    assert not w.home_pull_refreshing
    assert w.recommendation_shelf is saved_shelf
    assert w.home_scroller.get_vadjustment().get_value() == saved_position
    w.set_default_size(3150, 1000)
    later(wide_feed)


def wide_feed():
    check_window()
    shelf = w.recommendation_shelf
    assert shelf.columns >= (8 if w.get_scale_factor() == 1 else 6), shelf.columns
    assert shelf.window_range[0] > 0
    assert shelf.flow.get_min_children_per_line() == 1
    assert w.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 360
    w.set_default_size(1264, 820)
    later(tiled_feed)


def tiled_feed():
    global header_height
    check_window()
    assert w.get_width() <= 1264, w.get_width()
    assert not w.split_view.get_collapsed()
    assert w.global_search.get_mapped() and not w.search_button.get_mapped()
    header_height = w.header_overlay.get_height()
    assert 1 < w.recommendation_shelf.columns < 5
    assert w.recommendation_shelf.window_range[0] > 0
    w.set_default_size(370, 660)
    later(narrow_feed)


def narrow_feed():
    check_window()
    assert w.get_width() <= 370, w.get_width()
    assert w.split_view.get_collapsed() and not w.split_view.get_show_sidebar()
    assert w.content_page.get_width() <= w.get_width()
    assert w.recommendation_shelf.columns == 1
    assert w.recommendation_shelf.window_range[0] > 0
    assert w.search_button.get_mapped() and not w.global_search.get_mapped()
    assert w.header_overlay.get_height() == header_height
    assert w.menu_button.get_menu_model() == w.compact_menu
    assert not w.watch_together_button.get_visible()
    for action, button in (
        ("jellyfin-sync-room", w.watch_jellyfin_button),
        ("sync-room", w.watch_youtube_button),
    ):
        assert w.lookup_action(action).get_enabled() == button.get_sensitive()
    w.subscriptions_syncing = True
    w._update_account_sync_status()
    assert w.header.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= w.get_width()
    w.subscriptions_syncing = False
    w._update_account_sync_status()
    assert w.sidebar_button.get_mapped()
    w.sidebar_button.emit("clicked")
    assert w.split_view.get_show_sidebar()
    w.navigation.emit("row-activated", w.navigation.get_row_at_index(0))
    assert not w.split_view.get_show_sidebar()
    print("SCROLLED_WIDE_TILED_NARROW_PASS", flush=True)
    w.home_scroller.get_vadjustment().set_value(0)
    subprocess.run(
        [
            "xdotool",
            "windowsize",
            str(w.get_surface().get_xid()),
            str(1700 * w.get_scale_factor()),
            str(820 * w.get_scale_factor()),
        ],
        check=True,
    )
    later(resized)


def resized():
    check_window()
    assert not w.split_view.get_collapsed()
    assert w.navigation.get_selected_row().get_name() == "home"
    assert w._visible_page_name() == "home"
    assert w.header.get_title_widget() == w.global_search_clamp
    assert w.menu_button.get_menu_model() != w.compact_menu
    assert w.watch_together_button.get_visible()
    assert w.recommendation_shelf.columns >= 4
    guard_and_scaling()


def guard_and_scaling():
    check_window()
    assert w.recommendation_shelf.cards()[0].item.id == "0"
    adjustment = w.home_scroller.get_vadjustment()
    trigger = Mock()
    with patch.object(w, "_trigger_home_pull_refresh", trigger):
        adjustment.set_value(50)
        with patch("tubefin.application.time.monotonic", return_value=100):
            w._home_overscroll(None, 0, -100)
        adjustment.set_value(0)
        for now in (100.01, 100.05, 100.1, 100.2):
            with patch("tubefin.application.time.monotonic", return_value=now):
                w._home_overscroll(None, 0, -100)
        trigger.assert_not_called()
        for now in (100.6, 100.65, 100.7):
            with patch("tubefin.application.time.monotonic", return_value=now):
                w._home_overscroll(None, 0, -100)
        trigger.assert_called_once()
        trigger.reset_mock()
        adjustment.set_value(50)
        w._home_scroll_begin(None)
        adjustment.set_value(0)
        with patch("tubefin.application.time.monotonic", return_value=200):
            w._home_overscroll(None, 0, -100)
        trigger.assert_not_called()
        w._home_scroll_end(None)
        w._home_scroll_begin(None)
        for _ in range(3):
            w._home_overscroll(None, 0, -100)
        trigger.assert_called_once()
        w._home_scroll_end(None)
    print("GUARD_OK", flush=True)
    w.mpv_player.scaling.set_selected(1)
    later(check_nearest)


def check_nearest():
    assert all(w.mpv_player.player[name] == "nearest" for name in ("scale", "cscale", "dscale"))
    assert w.mpv_player.player["sws-scaler"] == "point"
    assert w.mpv_player.video.nearest
    assert w.config.load_player_settings()["scaling_mode"] == "nearest"
    w.mpv_player.scaling.set_selected(0)
    later(check_default)


def check_default():
    assert not w.mpv_player.video.nearest
    assert all(
        w.mpv_player.player[name] == value for name, value in w.mpv_player.default_scalers.items()
    )
    assert app.get_accels_for_action("app.reload") == ["<Control>r"]
    assert max(gaps[1:]) < 0.4, max(gaps[1:])
    old_generation = w.recommendation_generation
    serial = w.home_reload_serial
    replacement = MediaItem("replacement", "Replacement", source="youtube")
    repeated = Mock()
    repeated.read_page.return_value = ([replacement], True)
    w.youtube.recommendation_feed = Mock(return_value=repeated)
    w._home_reload_ready(serial, Mock(), ([replacement], True))
    w._recommendations_loaded(old_generation, [MediaItem("stale", "Stale")], True)
    assert [item.id for item in w.recommendation_items] == ["replacement"]
    later(check_home_sections)


def show_layout_fixture():
    w.recommendation_shelf.update_window(w.home_scroller)
    w.recommendation_shelf.remove_item("replacement")
    assert not w.recommendation_shelf.cards()
    print("CANCEL_LATE_RESPONSE_TOP_GUARD_SCALING_PASS", round(max(gaps[1:]) * 1000, 1), flush=True)
    w.current_item = MediaItem("layout-fixture", "Overlay layout", source="local")
    w.player_title.set_label("Overlay layout")
    w.player_description.set_text("Layout fixture details.\n" * 80)
    w.player_status_box.set_visible(False)
    w._show_player()
    later(layout_ready)


def check_home_sections():
    shelf = w.recommendation_shelf
    assert w.youtube.recommendation_feed.call_count == MAX_EMPTY_RECOMMENDATION_PAGES
    assert w.recommendation_retry.get_mapped()
    assert [item.id for item in shelf.items] == ["replacement"]
    print("HOME_REPEATED_FEED_BOUNDED_PASS", flush=True)
    assert not shelf.heading.get_visible()
    w._append_home_section("Continue Watching · Local history", items[:1], "local_history")
    history = w.home_section_widgets["local_history"]
    assert shelf.heading.get_visible() and history.heading.get_visible()
    shelf.heading.get_first_child().emit("clicked")
    assert not shelf.revealer.get_reveal_child()
    history.heading.get_last_child().emit("clicked")
    assert not history.get_visible()
    assert w.config.load_hidden_home_sections() == {"local_history"}
    assert not shelf.heading.get_visible() and shelf.revealer.get_reveal_child()
    assert toasts[-1].get_button_label() == "Undo"
    toasts[-1].emit("button-clicked")
    assert history.get_visible() and shelf.heading.get_visible()
    assert not shelf.revealer.get_reveal_child()
    shelf.heading.get_first_child().emit("clicked")
    w.lookup_action("customize-home").activate(None)
    for row in w.home_order_rows:
        row.set_active(False)
    assert w.home_empty.get_visible() and not w.home_sections.get_visible()
    assert w.config.load_hidden_home_sections() == set(w.home_section_order)
    with patch.object(w.youtube, "recommendation_feed") as feed:
        with patch("tubefin.application.run_async"):
            w._refresh_home()
            w._cancel_home_reload()
        feed.assert_not_called()
    w.settings_window.close()
    w.home_empty.get_child().emit("clicked")
    row = w.home_order_rows[w.home_section_order.index("recommendations")]
    assert not row.get_active()
    row.set_active(True)
    w.settings_window.close()
    assert not w.home_empty.get_visible() and shelf.get_visible()
    assert not shelf.heading.get_visible() and shelf.revealer.get_reveal_child()
    # A late result for a hidden section must not bring its heading back.
    w._append_home_section("Continue Watching · Local history", items[:2], "local_history")
    assert not w.home_section_widgets["local_history"].get_visible()
    assert not shelf.heading.get_visible()
    with patch.object(w, "_refresh_home") as reload_home:
        w.open_settings()
        def find_widget(widget, title):
            if getattr(widget, "get_title", lambda: None)() == title:
                return widget
            for child in widget:
                if found := find_widget(child, title):
                    return found
        field = find_widget(w.settings_window, "Hide title phrases, separated by commas")
        field.set_text("spoilers, gossip")
        w.settings_window.close()
        reload_home.assert_called_once()
        assert w.feed_preferences.options["keywords"] == "spoilers, gossip"
    w.youtube_sync_settings["history_enabled"] = True
    w._online_history_loaded(shelf.items.copy())
    assert not shelf.items and not w.recommendation_items
    print("HOME_HIDE_UNDO_RESTORE_AND_SINGLE_SECTION_PASS", flush=True)
    later(show_layout_fixture)


def rectangle(widget, target=None):
    ok, bounds = widget.compute_bounds(target or w.player_page_overlay)
    assert ok
    return tuple(
        round(x) for x in (bounds.get_x(), bounds.get_y(), bounds.get_width(), bounds.get_height())
    )


def layout_ready():
    global layout_before
    p = w.mpv_player
    # Sample the finished viewport-dependent layout even on a busy display.
    height = w._normal_video_height_limit()
    if height is None or w.player_video_frame.get_height() != height:
        later(layout_ready, delay=20)
        return
    assert p.controls.get_parent() == w.player_playback_row
    assert p.controls.get_visible()
    bar = rectangle(p.controls)
    row = rectangle(w.player_playback_row)
    frame = rectangle(w.player_video_frame)
    video = rectangle(p.playback_overlay)
    assert bar[1] == frame[1] + frame[3] >= video[1] + video[3], (bar, frame, video)
    assert row[3] == frame[3] + bar[3], (row, frame, bar)
    assert rectangle(w.player_details)[1] == bar[1] + bar[3]
    assert bar[0] == row[0] and bar[2] == row[2], (bar, row)
    assert row[2] > rectangle(p.video)[2], "Fixture must exercise pillarboxing"
    assert w.player_playback_row.has_css_class("player-stage")
    image_path = f"/tmp/tubefin-fullwidth-{w.get_scale_factor()}.png"
    subprocess.run(["import", "-window", str(w.get_surface().get_xid()), image_path], check=True)
    x, y, width, height = rectangle(w.player_playback_row, w)
    scale = w.get_scale_factor()
    sample = f"%[pixel:p{{{(x + 16) * scale},{(y + height // 2) * scale}}}]"
    pixel = subprocess.check_output(
        ["magick", image_path, "-format", sample, "info:"], text=True,
    ).strip()
    assert pixel in ("srgb(0,0,0)", "srgba(0,0,0,1)", "gray(0)"), pixel
    layout_before = (rectangle(p.video), rectangle(w.player_details), bar)
    p.controls.set_visible(False)
    later(layout_hidden)


def layout_hidden():
    p = w.mpv_player
    assert rectangle(p.video) == layout_before[0]
    assert rectangle(w.player_details)[1] == layout_before[2][1]
    p.reveal_controls()
    p.hide_controls()
    assert p.controls.get_visible(), "Windowed controls must always remain visible"
    later(layout_shown)


def layout_shown():
    global visibility_changes
    p = w.mpv_player
    assert (rectangle(p.video), rectangle(w.player_details), rectangle(p.controls)) == layout_before
    visibility_changes = []
    p.controls.connect(
        "notify::visible", lambda *_: visibility_changes.append(p.controls.get_visible())
    )
    x, y, width, height = rectangle(p.playback_overlay, w)
    subprocess.run(
        [
            "xdotool",
            "mousemove",
            "--window",
            str(w.get_surface().get_xid()),
            str((x + width // 2) * w.get_scale_factor()),
            str((y + height - 1) * w.get_scale_factor()),
        ],
        check=True,
    )
    later(boundary_stable, delay=600)


def boundary_stable():
    assert not visibility_changes, visibility_changes
    assert (rectangle(w.mpv_player.video), rectangle(w.player_details)) == layout_before[:2]
    w.player_comments_panel.set_visible(True)
    for i in range(20):
        label = Gtk.Label(
            label=f"Example comment {i}. " + "Wrapped comment words. " * 20,
            wrap=True,
            max_width_chars=1,
            xalign=0,
        )
        w.comments_box.append(label)
    w._update_player_sidebar_layout()
    later(begin_sidebar_drag)


def begin_sidebar_drag():
    global drag_origin, drag_width, drag_steps, last_drag_width
    handle = w.player_comments_panel.get_last_child()
    assert handle.has_css_class("player-sidebar-resize-handle")
    assert handle.get_first_child().get_mapped()
    x, y, width, height = rectangle(handle, w)
    drag_origin = (x + width // 2, y + min(100, height // 2))
    drag_width = w.player_sidebar_width
    last_drag_width = drag_width
    drag_steps = iter([24, 48, 72, 96, 120, 144, 168, 192, 168, 144, 120, 96, 72, 48, 24, 0])
    subprocess.run(
        [
            "xdotool",
            "mousemove",
            "--window",
            str(w.get_surface().get_xid()),
            str(drag_origin[0] * w.get_scale_factor()),
            str(drag_origin[1] * w.get_scale_factor()),
            "mousedown",
            "1",
        ],
        check=True,
    )
    later(move_sidebar, delay=50)


def move_sidebar():
    global drag_delta
    drag_delta = next(drag_steps, None)
    if drag_delta is None:
        subprocess.run(["xdotool", "mouseup", "1"], check=True)
        print("WINDOWED_CONTROLS_BELOW_VIDEO_AND_SIDEBAR_DRAG_PASS", flush=True)
        later(begin_sticky_check)
        return
    subprocess.run(
        [
            "xdotool",
            "mousemove",
            "--window",
            str(w.get_surface().get_xid()),
            str((drag_origin[0] - drag_delta) * w.get_scale_factor()),
            str(drag_origin[1] * w.get_scale_factor()),
        ],
        check=True,
    )
    later(sidebar_sample, delay=50)


def sidebar_sample():
    expected = drag_width + drag_delta
    assert abs(w.player_sidebar_width - expected) <= 2, (w.player_sidebar_width, expected)
    assert abs(w.player_comments_panel.get_width() - expected) <= 2, (
        w.player_comments_panel.get_width(),
        expected,
    )
    assert w.mpv_player.controls.get_parent() == w.player_playback_row
    assert w.mpv_player.controls.get_visible()
    frame = rectangle(w.player_video_frame)
    assert rectangle(w.mpv_player.controls)[1] == frame[1] + frame[3]
    move_sidebar()


def begin_sticky_check():
    global scroll_before
    adjustment = w.player_scroller.get_vadjustment()
    scroll_before = (
        w.mpv_player.video.get_height(),
        adjustment.get_upper(),
        adjustment.get_page_size(),
    )
    adjustment.set_value(w.player_video_frame.get_height() - 1)
    assert w.mpv_player.controls.get_parent() == w.player_playback_row
    adjustment.set_value(w.player_video_frame.get_height())
    later(sticky_overlays)


def sticky_overlays():
    p = w.mpv_player
    adjustment = w.player_scroller.get_vadjustment()
    assert p.controls.get_parent() == w.player_controls_host
    assert p.controls.get_visible()
    assert rectangle(p.controls)[1] == 0
    assert rectangle(w.player_details)[1] == rectangle(p.controls)[3]
    assert (
        p.video.get_height(),
        adjustment.get_upper(),
        adjustment.get_page_size(),
    ) == scroll_before
    adjustment.set_value(0)
    later(sticky_returns)


def sticky_returns():
    assert w.mpv_player.controls.get_parent() == w.player_playback_row
    assert w.mpv_player.controls.get_visible()
    bar = rectangle(w.mpv_player.controls)
    row = rectangle(w.player_playback_row)
    assert bar[0] == row[0] and bar[2] == row[2], (bar, row)
    w.mpv_player.set_fullscreen_mode(True)
    w._set_player_controls_sticky(False)
    assert w.mpv_player.controls.get_parent() == w.mpv_player.playback_overlay
    w.mpv_player.set_fullscreen_mode(False)
    w._player_scroll_changed(w.player_scroller.get_vadjustment())
    assert w.mpv_player.controls.get_parent() == w.player_playback_row
    print("FULL_WIDTH_BLACK_SURROUND_AND_FULLSCREEN_PARENT_PASS", flush=True)
    print("WINDOWED_STICKY_CONTROLS_WITHOUT_SCROLL_JUMP_PASS", flush=True)
    surface = w.get_surface()
    scale = w.get_scale_factor()
    subprocess.run(
        [
            "xdotool", "windowsize", str(surface.get_xid()),
            str(surface.get_width() * scale), str(480 * scale),
        ],
        check=True,
    )
    later(lambda: shorter_player(row[2]))


def shorter_player(previous_width):
    frame = rectangle(w.player_video_frame)
    bar = rectangle(w.mpv_player.controls)
    assert frame[2] == previous_width, (frame, previous_width)
    assert frame[3] == w._normal_video_height_limit() < layout_before[2][1]
    assert frame[1] + frame[3] == bar[1]
    assert bar[1] + bar[3] <= w.player_scroller.get_height()
    print("HEIGHT_ONLY_RESIZE_CONTROLS_VISIBLE_PASS", flush=True)
    app.quit()


app.connect("activate", lambda *_: later(setup))
try:
    with patch.object(ThumbnailLoader, "load", lambda *_: None):
        GLib.timeout_add(10, heartbeat)
        GLib.timeout_add_seconds(
            15, lambda: (errors.append(AssertionError("timeout")), app.quit(), False)[-1]
        )
        app.run([])
    if errors:
        raise errors[0]
finally:
    print("FINAL_ERRORS", repr(errors), flush=True)
    if app.window:
        app.window.mpv_player.shutdown()
        app.window.destroy()
    server.terminate()
    server.wait(timeout=5)
