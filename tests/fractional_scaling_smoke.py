"""Verify actual 1080p pixels on a private 4K Wayland output.

Run in the development shell with sway and grim on PATH, under dbus-run-session.
Set GDK_DISABLE=gl,vulkan and GSK_RENDERER=cairo to exercise software playback.
"""

# ruff: noqa: E402
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


def checkerboard(path):
    # Lossless 1-pixel checkerboard with neutral chroma, repeated for playback.
    row = bytes([16, 235]) * 960
    frame = (row + row[::-1]) * 540 + bytes([128]) * (1920 * 540)
    with path.open("wb") as stream:
        stream.write(b"YUV4MPEG2 W1920 H1080 F3:1 Ip A1:1 C420jpeg\n")
        for _ in range(8):
            stream.write(b"FRAME\n")
            stream.write(frame)


private = tempfile.TemporaryDirectory(prefix="tubefin-scaling-")
root = Path(private.name)
for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "XDG_RUNTIME_DIR"):
    (root / key).mkdir(mode=0o700)
    os.environ[key] = str(root / key)
for key in ("DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "SWAYSOCK", "I3SOCK", "GDK_SCALE"):
    os.environ.pop(key, None)
os.environ.update(
    WLR_BACKENDS="headless", WLR_RENDERER="pixman", WLR_HEADLESS_OUTPUTS="1",
    WLR_LIBINPUT_NO_DEVICES="1", GDK_BACKEND="wayland", GTK_A11Y="none",
)
os.environ.setdefault("GSK_RENDERER", "gl")
config = root / "sway.conf"
config.write_text("xwayland disable\noutput HEADLESS-1 mode 3840x2160 scale 1.5\n")
clip = root / "checkerboard.y4m"
checkerboard(clip)
runtime = root / "XDG_RUNTIME_DIR"
server = subprocess.Popen(["sway", "--unsupported-gpu", "-c", str(config)])
try:
    for _ in range(150):
        assert server.poll() is None, "Private compositor exited"
        display = next((p for p in runtime.glob("wayland-*") if p.is_socket()), None)
        ipc = next(runtime.glob("sway-ipc*.sock"), None)
        if display and ipc:
            break
        time.sleep(0.02)
    assert display and ipc
    os.environ["WAYLAND_DISPLAY"] = str(display)
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk

    from tubefin.application import TubeFinApplication
    from tubefin.models import MediaItem
    from tubefin.widgets import ThumbnailLoader

    def spin(ms):
        loop = GLib.MainLoop()
        GLib.timeout_add(ms, lambda: (loop.quit(), False)[1])
        loop.run()

    def samples():
        # Capture only the nested compositor, never the user's desktop.
        assert display.parent == runtime and display.is_socket()
        path = root / "screen.ppm"
        with subprocess.Popen(["grim", "-o", "HEADLESS-1", "-t", "ppm", str(path)]) as grab:
            while grab.poll() is None:
                spin(15)
            assert grab.returncode == 0
        with path.open("rb") as stream:
            assert stream.readline().strip() == b"P6"
            assert stream.readline().split() == [b"3840", b"2160"]
            assert stream.readline().strip() == b"255"
            pixels = stream.read()
        # Read both axes away from the fullscreen controls.
        offset = (3840 * 360 + 360) * 3
        return [pixels[offset:offset + 512 * step:step] for step in (3, 3840 * 3)]

    def check_blocks():
        for line in samples():
            assert len(line) == 512
            # Allow for dithering, but reject smoothing or uneven repeats.
            assert all(v < 10 or v > 245 for v in line), list(line[:20])
            assert all((v > 127) == ((line[0] > 127) ^ bool(i & 2)) for i, v in enumerate(line))

    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    app = TubeFinApplication(f"com.neg-zero.Tubefin.PixelSmoke{os.getpid()}")
    app.register()
    with patch("tubefin.application.run_async"), patch.object(ThumbnailLoader, "load"):
        app.activate()
        window = app.window
        player = window.mpv_player
        try:
            window._local_download_stream = lambda _: str(clip)
            player.player.mute = True
            window._play_selected(MediaItem("clip", "Checkerboard", source="local"))
            spin(180)
            window._toggle_fullscreen()
            deadline = time.monotonic() + 6
            while not window.is_fullscreen() or player.last_position <= 0:
                assert time.monotonic() < deadline, "Playback did not start"
                spin(25)
            player.set_paused(True)
            player.hide_controls()
            software = "gl" in os.environ.get("GDK_DISABLE", "").split(",")
            assert (player.video.software is not None) == software
            for enabled in (True, False, True):
                player.scaling.set_selected(int(enabled))
                spin(250)
                if enabled:
                    check_blocks()
                else:
                    assert all(any(10 < v < 245 for v in line) for line in samples())
            for scale in (5 / 3, 1.25, 2, 1.5):
                subprocess.run(
                    ["swaymsg", "-q", "-s", str(ipc), "output", "HEADLESS-1", "scale", str(scale)],
                    check=True,
                )
                spin(350)
                assert abs(window.get_surface().get_scale() - scale) < 0.001
                check_blocks()
            print("FRACTIONAL_SCALING_PASS", "software" if software else "OpenGL")
        finally:
            window._close_player()
            window.destroy()
finally:
    server.terminate()
    server.wait(timeout=5)
    private.cleanup()
