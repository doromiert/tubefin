"""Play generated clips in a private TubeFin instance on a test display."""

# ruff: noqa: E402
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

private = tempfile.TemporaryDirectory(prefix="tubefin-replay-")
root = Path(private.name)
for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
    os.environ[key] = str(root / key)
    (root / key).mkdir()
clip = root / "short.mp4"
subprocess.run(
    [
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=480x270:rate=30:duration=0.6", "-c:v", "mpeg4", str(clip),
    ],
    check=True,
)

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk

from tubefin.application import TubeFinApplication
from tubefin.models import MediaItem

Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
app = TubeFinApplication(f"com.neg-zero.Tubefin.ReplaySmoke{os.getpid()}")
app.register()
with patch("tubefin.application.run_async"):
    app.activate()
w = app.window
w.set_default_size(800, 600)
w._local_download_stream = lambda _: str(clip)
player = w.mpv_player
player.player.mute = True
errors = []
player.on_error = errors.append
items = [MediaItem(str(i), f"Clip {i}", source="local") for i in range(2)]
gaps = []


def wait_for(predicate, timeout=3):
    start = last = time.monotonic()
    loop = GLib.MainLoop()

    def tick():
        nonlocal last
        now = time.monotonic()
        gaps.append(now - last)
        last = now
        try:
            done = predicate()
        except Exception as error:
            errors.append(error)
            done = True
        if errors or done or now - start > timeout:
            loop.quit()
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    GLib.timeout_add(10, tick)
    loop.run()
    assert not errors, errors
    assert predicate(), (w.queue_index, player.last_position, player.at_end)


def playing():
    return player.last_position > 0 and not player.last_paused and not player.at_end


def check_collapse():
    wait_for(lambda: w.player_revealer.get_child_revealed())
    generation = player.load_generation
    player.video.queue_draw()  # A new frame may be pending when the user leaves.
    w._leave_player()
    collapse = w.player_collapse
    assert w.mini_player.get_visible() and not collapse.get_can_target()
    wait_for(lambda: collapse.get_mapped() and 0 < collapse.progress < 1, timeout=0.4)
    snapshot = Gtk.Snapshot()
    collapse.do_snapshot(snapshot)
    assert snapshot.to_paintable(None).get_intrinsic_width() > 0
    wait_for(lambda: not collapse.get_visible(), timeout=0.4)
    assert collapse.frame is None
    _, bar = w.mini_player.compute_bounds(w)
    _, play = w.mini_play.compute_bounds(w)
    _, close = w.mini_player.get_last_child().compute_bounds(w)
    assert play.get_x() - bar.get_x() == 9
    assert play.get_y() - bar.get_y() == 10  # Includes the 1px separator.
    assert bar.get_y() + bar.get_height() - play.get_y() - play.get_height() == 9
    assert bar.get_x() + bar.get_width() - close.get_x() - close.get_width() == 9
    w._show_player()
    wait_for(lambda: w.player_revealer.get_child_revealed())
    w._leave_player()
    assert collapse.get_visible()
    w._show_player()
    assert not collapse.get_visible() and collapse.frame is None
    wait_for(lambda: w.player_revealer.get_child_revealed())
    assert player.load_generation == generation and player.last_paused
    print("ANIMATED_COLLAPSE_REOPEN_AND_PADDING_PASS")


def resize_player(width, collapsed):
    w.set_default_size(width, 660)
    wait_for(
        lambda: w.split_view.get_collapsed() == collapsed
        and abs(w.get_width() - width) < 30,
        timeout=0.4,
    )
    row = w.player_playback_row
    ok, controls = player.controls.compute_bounds(row)
    assert ok and player.controls.get_parent() == row
    assert controls.get_y() == w.player_video_frame.get_height()
    assert controls.get_y() + controls.get_height() == row.get_height()


def check_cancelled_load():
    # Hold the first file setup while the user skips to another item.
    entered, release = threading.Event(), threading.Event()
    backend = type(player.player)
    original = backend._set_property

    def delayed(instance, name, value):
        if name == "http-header-fields" and not entered.is_set():
            entered.set()
            assert release.wait(2)
        return original(instance, name, value)

    with patch.object(backend, "_set_property", delayed):
        try:
            w._play_queued(0)
            wait_for(entered.is_set, timeout=0.4)
            cancelled = player.load_generation
            w._play_queued(1)
            assert player.load_generation != cancelled
            assert w.player_spinner.get_spinning()
        finally:
            release.set()
        wait_for(lambda: player.submitted_generation == player.load_generation and playing())
        assert w.queue_index == 1


def check_large_queue():
    w.queue = [MediaItem(str(i), f"Clip {i}", source="local") for i in range(5000)]
    w.queue_index = len(w.queue) - 1
    before = time.monotonic()
    w._refresh_queue()
    assert w.queue_model.get_n_items() == len(w.queue)
    player._set_at_end(True)
    with patch.object(w, "_begin_playback") as begin:
        player.replay_button.emit("clicked")
        begin.assert_called_once_with(w.queue[0], reveal_player=w.player_expanded)
    assert w.queue_index == 0 and not player.at_end
    assert time.monotonic() - before < 0.4


try:
    Gtk.Settings.get_default().props.gtk_enable_animations = True
    w._play_selected(items[0])
    wait_for(playing)
    player.set_paused(True)
    wait_for(lambda: player.last_paused)
    check_collapse()
    Gtk.Settings.get_default().props.gtk_enable_animations = False
    assert not player.replay_button.get_visible()
    player.toggle_pause()
    wait_for(lambda: player.at_end)
    assert player.replay_button.get_mapped()
    assert player.progress.get_value() == player.progress.duration
    assert player.replay_button.get_label() == "Replay Video"
    assert w.mini_play.get_tooltip_text() == "Replay Video"
    assert player.play_button.has_css_class("replay")
    assert w.mini_play.has_css_class("replay")
    assert not w.home_refresh.has_css_class("replay")
    if "gl" in os.environ.get("GDK_DISABLE", "").split(","):
        assert player.video.software is not None
        assert not player.video.hdr
        texture = player.video.software.texture
        assert texture is not None
        pixels, _stride = Gdk.TextureDownloader.new(texture).download_bytes()
        assert len(set(pixels.get_data()[::97])) > 20, "Expected a visible test pattern"
    player.set_fullscreen_mode(True)
    player.hide_controls()
    assert player.replay_button.get_visible() and not player.fullscreen_transport.get_visible()
    player.replay_button.emit("clicked")
    assert not player.replay_button.get_visible()
    assert not player.play_button.has_css_class("replay")
    assert not w.mini_play.has_css_class("replay")
    wait_for(playing)
    player.set_fullscreen_mode(False)
    wait_for(lambda: player.at_end)
    player.seek_absolute(0.1)
    wait_for(lambda: not player.at_end)
    assert player.last_paused and not player.replay_button.get_visible()

    w.queue = list(items)
    w._play_queued(0)
    wait_for(playing)
    old_generation = player.load_generation
    wait_for(lambda: w.queue_index == 1 and playing())
    player._sync_eof(old_generation, True)
    assert not player.at_end
    wait_for(lambda: player.at_end)
    assert w.queue == items and w.queue_index == 1
    assert player.replay_button.get_label() == "Replay Queue"
    w.set_default_size(370, 660)
    wait_for(
        lambda: w.split_view.get_collapsed() and player.replay_button.get_mapped()
        and w.player_page.get_width() <= 370,
        timeout=0.4,
    )
    assert player.controls.get_width() <= w.get_width()
    w.queue_button.set_active(True)
    wait_for(lambda: w.player_queue_panel.get_mapped())
    assert w.player_queue_panel.get_width() <= w.get_width()
    w.queue_button.set_active(False)
    w._set_visible_page("home")
    assert w.mini_play.get_tooltip_text() == "Replay Queue"
    assert w.mini_play.has_css_class("replay")
    w.mini_play.emit("clicked")
    assert w.queue_index == 0 and not w.player_expanded
    wait_for(playing)
    w._set_loop_mode("video")
    w._show_player()
    wait_for(lambda: player.video.get_mapped())
    context = player.video.context or player.video.software
    generation = player.load_generation
    assert context is not None
    for width, collapsed in [(1000, False), (370, True)]:
        resize_player(width, collapsed)
        assert context is (player.video.context or player.video.software)
        assert generation == player.load_generation
    until = time.monotonic() + 0.85
    wait_for(lambda: time.monotonic() >= until)
    assert w.queue_index == 0 and playing()
    w._set_loop_mode("queue")
    wait_for(lambda: w.queue_index == 1)
    wait_for(lambda: w.queue_index == 0 and playing())
    assert not player.replay_button.get_visible()
    w._set_loop_mode("off")
    check_cancelled_load()
    w._stop_playback()
    player._sync_eof(player.load_generation, True)
    assert not player.at_end
    check_large_queue()
    assert max(gaps) < 0.4, max(gaps)
    print("REPLAY_PASS", "max_loop_gap_ms", round(max(gaps) * 1000, 1))
finally:
    w._close_player()
    w.destroy()
