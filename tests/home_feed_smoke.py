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
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GdkX11, GLib, Gtk  # noqa: F401
from tubefin.application import TubeFinApplication
from tubefin.models import MediaItem
from tubefin.widgets import ThumbnailLoader

Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
app = TubeFinApplication(f"com.neg-zero.Tubefin.FeedSmoke{os.getpid()}")
errors = []
items = [MediaItem(str(i), f"Video {i}", source="youtube") for i in range(5000)]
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
    w.youtube_browser_session = True
    w.youtube.channel_avatar = lambda _: None
    w._sync_online_subscriptions = lambda: None
    w._sync_online_history = lambda: None
    w._recommendations_loaded(w.recommendation_generation, items, True)
    later(scrolled)


def check_window():
    shelf = w.recommendation_shelf
    start, end = shelf.window_range
    limit = (math.ceil(3 * w.home_scroller.get_height() / shelf.row_height) + 2) * shelf.columns
    assert len(shelf.cards()) <= limit, (len(shelf.cards()), limit)
    assert [x.item.id for x in shelf.cards()] == [x.id for x in shelf.items[start:end]]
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
    later(cancel_reload)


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
    assert w.config.load_player_settings()["scaling_mode"] == "nearest"
    w.mpv_player.scaling.set_selected(0)
    later(check_default)


def check_default():
    assert all(
        w.mpv_player.player[name] == value for name, value in w.mpv_player.default_scalers.items()
    )
    assert app.get_accels_for_action("app.reload") == ["<Control>r"]
    assert max(gaps[1:]) < 0.4, max(gaps[1:])
    old_generation = w.recommendation_generation
    serial = w.home_reload_serial
    replacement = MediaItem("replacement", "Replacement", source="youtube")
    w._home_reload_ready(serial, Mock(), ([replacement], True))
    w._recommendations_loaded(old_generation, [MediaItem("stale", "Stale")], True)
    assert [item.id for item in w.recommendation_items] == ["replacement"]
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


def rectangle(widget, target=None):
    ok, bounds = widget.compute_bounds(target or w.player_page_overlay)
    assert ok
    return tuple(
        round(x) for x in (bounds.get_x(), bounds.get_y(), bounds.get_width(), bounds.get_height())
    )


def layout_ready():
    global layout_before
    p = w.mpv_player
    assert p.controls.get_parent() == w.player_playback_row, "App moved controls into document flow"
    assert p.controls.get_visible()
    bar = rectangle(p.controls)
    row = rectangle(w.player_playback_row)
    assert bar[0] == row[0] and bar[2] == row[2], (bar, row)
    assert row[2] > rectangle(p.video)[2], "Fixture must exercise pillarboxing"
    assert w.player_playback_row.has_css_class("player-stage")
    image_path = f"/tmp/tubefin-fullwidth-{w.get_scale_factor()}.png"
    subprocess.run(["import", "-window", str(w.get_surface().get_xid()), image_path], check=True)
    x, y, width, height = rectangle(w.player_playback_row, w)
    pixel = subprocess.check_output(
        ["magick", image_path, "-format",
         f"%[pixel:p{{{(x + 16) * w.get_scale_factor()},{(y + height // 2) * w.get_scale_factor()}}}]",
         "info:"], text=True,
    ).strip()
    assert pixel in ("srgb(0,0,0)", "srgba(0,0,0,1)", "gray(0)"), pixel
    layout_before = (rectangle(p.video), rectangle(w.player_details))
    p.controls.set_visible(False)
    later(layout_hidden)


def layout_hidden():
    p = w.mpv_player
    assert (rectangle(p.video), rectangle(w.player_details)) == layout_before
    p.reveal_controls()
    p.hide_controls()
    assert p.controls.get_visible(), "Windowed controls must always remain visible"
    later(layout_shown)


def layout_shown():
    global visibility_changes
    p = w.mpv_player
    assert (rectangle(p.video), rectangle(w.player_details)) == layout_before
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
    assert (rectangle(w.mpv_player.video), rectangle(w.player_details)) == layout_before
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
    handle = w.player_comments_panel.get_first_child()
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
        print("TRUE_OVERLAY_STABLE_VIDEO_BOUNDARY_AND_SIDEBAR_DRAG_PASS", flush=True)
        begin_sticky_check()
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
    move_sidebar()


def begin_sticky_check():
    global scroll_before
    adjustment = w.player_scroller.get_vadjustment()
    scroll_before = (
        w.mpv_player.video.get_height(),
        adjustment.get_upper(),
        adjustment.get_page_size(),
    )
    adjustment.set_value(w.player_playback_row.get_height() + 10)
    later(sticky_overlays)


def sticky_overlays():
    p = w.mpv_player
    adjustment = w.player_scroller.get_vadjustment()
    assert p.controls.get_parent() == w.player_controls_host
    assert p.controls.get_visible()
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
    print("WINDOWED_STICKY_CONTROLS_WITHOUT_LAYOUT_RESERVATION_PASS", flush=True)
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
    Gdk.Display.get_default().close()
    server.terminate()
    server.wait(timeout=5)
