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
    [shutil.which("Xvfb"), "-displayfd", "1", "-screen", "0", "2400x1400x24", "-nolisten", "tcp"],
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


def later(callback):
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

    GLib.timeout_add(200, run)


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
        ["xdotool", "windowsize", str(w.get_surface().get_xid()), "1700", "820"], check=True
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
