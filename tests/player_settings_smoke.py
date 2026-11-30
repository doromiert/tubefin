"""Check full-app pointer/keyboard dismissal on private X11 or nested Wayland.

Run in the development shell with Xvfb and xdotool on PATH. Set
TUBEFIN_TEST_WAYLAND=1 with weston on PATH for a private compositor;
TUBEFIN_TEST_SCALE=2 exercises its HiDPI output.
"""

# ruff: noqa: E402, F401
import atexit
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

test_scale = int(os.environ.get("TUBEFIN_TEST_SCALE", "1"))
private = tempfile.TemporaryDirectory(prefix="tubefin-settings-")
for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
    os.environ[key] = str(Path(private.name) / key)
    Path(os.environ[key]).mkdir()
server = subprocess.Popen(
    [
        shutil.which("Xvfb"),
        "-displayfd",
        "1",
        "-screen",
        "0",
        f"{1280 * test_scale}x{900 * test_scale}x24",
        "-nolisten",
        "tcp",
    ],
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
    text=True,
)
os.environ.update(
    DISPLAY=":" + server.stdout.readline().strip(), GDK_BACKEND="x11", GSK_RENDERER="cairo"
)
atexit.register(lambda: server.poll() is None and server.terminate())
compositor = None
wayland = os.environ.get("TUBEFIN_TEST_WAYLAND") == "1"
if wayland:
    runtime = Path(private.name) / "runtime"
    runtime.mkdir(mode=0o700)
    os.environ["XDG_RUNTIME_DIR"] = str(runtime)
    compositor = subprocess.Popen(
        [
            "weston",
            "--backend=x11",
            "--shell=kiosk-shell.so",
            "--socket=tubefin-test",
            "--width=1280",
            "--height=900",
            f"--scale={test_scale}",
            "--idle-time=0",
            "--no-config",
            "--log=/tmp/tubefin-weston-test.log",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    atexit.register(lambda: compositor.poll() is None and compositor.terminate())
    for _ in range(100):
        if (runtime / "tubefin-test").exists():
            break
        assert compositor.poll() is None, compositor.stderr.read().decode()
        time.sleep(0.05)
    assert (runtime / "tubefin-test").exists(), "Nested Wayland compositor did not start"
    os.environ.update(GDK_BACKEND="wayland", WAYLAND_DISPLAY="tubefin-test")

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkX11", "4.0")
from gi.repository import Gdk, GdkX11, GLib, Gtk

Gtk.init()
provider = Gtk.CssProvider()
provider.load_from_path(str(Path(__file__).resolve().parents[1] / "src/tubefin/style.css"))
Gtk.StyleContext.add_provider_for_display(
    Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
)
from unittest.mock import patch
from tubefin.application import TubeFinApplication
from tubefin.models import MediaItem
from tubefin.widgets import ThumbnailLoader

app = TubeFinApplication(f"com.neg-zero.Tubefin.SettingsSmoke{os.getpid()}")
app.register()
with patch.object(ThumbnailLoader, "load", lambda *_: None):
    app.activate()
window = app.window
window.set_default_size(1100, 850)
window.current_item = MediaItem("settings-fixture", "Settings regression", source="local")
window.player_status_box.set_visible(False)
window._show_player()
player = window.mpv_player
stage = player.get_parent()
extra_control = Gtk.Button(label="Player overlay", halign=Gtk.Align.START, valign=Gtk.Align.START)
stage.add_overlay(extra_control)
outside_player = window.player_title
outside_player.set_label("Outside player")
window.present()
loop = GLib.MainLoop()
errors = []
reopen_count = 0
original_reopen = player._reopen_settings


def checked_reopen(picker):
    global reopen_count
    assert not player.settings_popover.get_mapped(), "Parent must unmap before it is reopened"
    reopen_count += 1
    return original_reopen(picker)


player._reopen_settings = checked_reopen


def step(callback, delay=250):
    def run():
        try:
            callback()
        except BaseException as error:
            errors.append(error)
            loop.quit()
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(delay, run)


def descendants(widget):
    child = widget.get_first_child()
    while child:
        yield child
        yield from descendants(child)
        child = child.get_next_sibling()


def command(*args):
    if args[0] == "mousemove":
        args = list(args)
        args[3] = int(args[3]) * window.get_scale_factor()
        args[4] = int(args[4]) * window.get_scale_factor()
    subprocess.run(["xdotool", *map(str, args)], check=True)


def surface_coordinates(native):
    if not wayland:
        return native.get_surface().get_xid(), 0, 0
    surface = native.get_surface()
    x = y = 0
    while isinstance(surface, Gdk.Popup):
        x += surface.get_position_x()
        y += surface.get_position_y()
        surface = surface.get_parent()
    return window_xid(), x, y


def window_xid():
    if wayland:
        return subprocess.check_output(
            ["xdotool", "search", "--class", "weston"],
            text=True,
        ).splitlines()[-1]
    return window.get_surface().get_xid()


def click(widget, native):
    ok, bounds = widget.compute_bounds(native)
    assert ok
    xid, x, y = surface_coordinates(native)
    command(
        "mousemove",
        "--window",
        xid,
        int(x + bounds.get_x() + bounds.get_width() / 2),
        int(y + bounds.get_y() + bounds.get_height() / 2),
        "click",
        1,
    )


def opened():
    box = player.settings_popover.get_child()
    rectangles = []
    for control in (
        player.quality,
        player.speed_control,
        player.subtitle_offset_control,
        player.volume_control,
    ):
        ok, rect = control.compute_bounds(box)
        assert ok
        rectangles.append((round(rect.get_x()), round(rect.get_width())))
    assert len(set(rectangles)) == 1, rectangles
    print("ALIGNED", rectangles, flush=True)
    if os.environ.get("TUBEFIN_SETTINGS_SCREENSHOT"):
        subprocess.run(
            [
                "magick",
                "import",
                "-window",
                str(window_xid() if wayland else player.settings_popover.get_surface().get_xid()),
                os.environ["TUBEFIN_SETTINGS_SCREENSHOT"],
            ],
            check=True,
        )
    click(player.quality, player.settings_popover)
    step(picker_open)


def picker_open():
    global picker
    picker = next(x for x in descendants(player.quality) if isinstance(x, Gtk.Popover))
    assert picker.get_visible()
    label = player.option_rows["Quality"].get_first_child()
    click(label, player.settings_popover)
    step(clicked_parent)


def clicked_parent():
    assert not picker.get_visible(), "Picker did not dismiss"
    assert player.settings_popover.get_visible(), "Click dismissed settings panel"
    click(player.quality, player.settings_popover)
    step(escape)


def escape():
    assert picker.get_visible()
    command("key", "Escape")
    step(escaped)


def escaped():
    assert not picker.get_visible()
    assert player.settings_popover.get_visible(), "Escape dismissed settings panel"
    command("mousemove", "--window", window_xid(), 20, 20, "click", 1)
    step(dismissed)


def dismissed():
    assert not player.settings_popover.get_visible(), "Outside click did not dismiss settings"
    click(player.settings_button, window)
    step(select_quality)


def select_quality():
    assert player.settings_popover.get_visible()
    click(player.quality, player.settings_popover)
    step(choose_quality)


def choose_quality():
    assert picker.get_visible()
    view = next(child for child in descendants(picker) if isinstance(child, Gtk.ListView))
    row = view.get_first_child().get_next_sibling()
    click(row, picker)
    step(selected_quality)


def selected_quality():
    assert player.quality.get_selected() == 1
    assert not picker.get_visible()
    assert player.settings_popover.get_visible()
    command("mousemove", "--window", window_xid(), 20, 20, "click", 1)
    step(selection_outside_closed)


def selection_outside_closed():
    assert not player.settings_popover.get_visible(), "Quality selection trapped outside clicks"
    click(player.settings_button, window)
    step(select_quality_again)


def select_quality_again():
    click(player.quality, player.settings_popover)
    step(choose_again)


def choose_again():
    view = next(child for child in descendants(picker) if isinstance(child, Gtk.ListView))
    click(view.get_first_child().get_next_sibling().get_next_sibling(), picker)
    step(close_with_gear)


def close_with_gear():
    assert player.quality.get_selected() == 2
    assert player.settings_popover.get_visible()
    click(player.settings_button, window)
    step(gear_closed)


def gear_closed():
    assert not player.settings_popover.get_visible(), "Quality selection trapped settings button"
    print("POINTER_ESCAPE_QUALITY_OUTSIDE_AND_GEAR_PASS", flush=True)
    assert reopen_count >= 4, reopen_count
    stress_open()


stress_count = 0


def stress_open():
    click(player.settings_button, window)
    step(stress_picker, delay=30)


def stress_picker():
    click(player.quality, player.settings_popover)
    step(stress_dismiss, delay=30)


def stress_dismiss():
    click(player.option_rows["Quality"].get_first_child(), player.settings_popover)
    step(stress_parent, delay=30)


def stress_parent():
    assert not picker.get_visible()
    assert player.settings_popover.get_visible()
    command("mousemove", "--window", window_xid(), 20, 20, "click", 1)
    step(stress_closed, delay=30)


def stress_closed():
    global stress_count
    assert not player.settings_popover.get_visible()
    stress_count += 1
    if stress_count < 20:
        stress_open()
        return
    print("NESTED_DISMISS_20_CYCLES_UNMAP_BEFORE_REOPEN_PASS", flush=True)
    player.set_fullscreen_mode(True)
    window._set_player_controls_sticky(False)
    move_to(extra_control)
    step(on_overlay)


def move_to(widget):
    ok, bounds = widget.compute_bounds(window)
    assert ok
    command(
        "mousemove",
        "--window",
        window_xid(),
        int(bounds.get_x() + bounds.get_width() / 2),
        int(bounds.get_y() + bounds.get_height() / 2),
    )


def on_overlay():
    assert player.controls.get_visible(), "Overlay button counted as leaving player"
    assert player.hide_controls_source
    step(idle_expired, delay=4500)


def idle_expired():
    assert not player.controls.get_visible(), "Inside-player idle timeout did not hide controls"
    move_to(player.video)
    step(reentered)


def reentered():
    assert player.controls.get_visible()
    move_to(outside_player)
    step(left_player, delay=50)


def left_player():
    assert not player.controls.get_visible(), "Leaving player waited for timeout"
    assert not player.hide_controls_source
    player.reveal_controls()
    assert not player.controls.get_visible(), "Background reveal showed controls outside player"
    move_to(extra_control)
    step(back_inside)


def back_inside():
    assert player.controls.get_visible()
    click(player.settings_button, window)
    step(menu_open)


def menu_open():
    assert player.settings_popover.get_visible()
    move_to(outside_player)
    step(menu_outside)


def menu_outside():
    assert player.settings_popover.get_visible(), "Pointer leave dismissed an interactive menu"
    assert player.controls.get_visible()
    command("key", "Escape")
    step(menu_closed_outside, delay=50)


def menu_closed_outside():
    assert not player.settings_popover.get_visible()
    assert not player.controls.get_visible()
    assert not player.hide_controls_source
    print("POINTER_LEAVE_IMMEDIATE_INSIDE_TIMEOUT_AND_MENU_PASS", flush=True)
    player.set_fullscreen_mode(False)
    window._player_scroll_changed(window.player_scroller.get_vadjustment())
    player.hide_controls()
    assert player.controls.get_visible(), "Windowed progress bar must stay visible"
    assert not player.hide_controls_source
    print("WINDOWED_CONTROLS_ALWAYS_VISIBLE_PASS", flush=True)
    loop.quit()


def setup():
    player.syncing_options = True
    player.quality.set_model(Gtk.StringList.new(["Auto · 1080p60", "1080p60", "720p60", "480p"]))
    player.captions.set_model(Gtk.StringList.new(["Captions off", "English"]))
    player.audio.set_model(Gtk.StringList.new(["Original"]))
    for row in player.option_rows.values():
        row.set_visible(True)
    player._normalize_option_widths()
    click(player.settings_button, window)
    step(opened)


try:
    step(setup)
    GLib.timeout_add_seconds(
        40, lambda: (errors.append(AssertionError("UI test timed out")), loop.quit(), False)[-1]
    )
    loop.run()
    if errors:
        raise errors[0]
finally:
    player.shutdown()
    window.destroy()
    if compositor:
        compositor.terminate()
        compositor.wait(timeout=5)
    server.terminate()
    server.wait(timeout=5)
