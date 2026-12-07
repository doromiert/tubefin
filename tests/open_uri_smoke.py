"""Exercise xdg-open cold launch and forwarding on private HOME, D-Bus and X11."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

if "--service" in sys.argv:
    from tubefin.application import TubeFinApplication

    def record(item):
        with open(os.environ["TUBEFIN_URI_LOG"], "a") as output:
            output.write(json.dumps({"pid": os.getpid(), "id": item.id}) + "\n")

    class Application(TubeFinApplication):
        def do_startup(self):
            super().do_startup()
            self.hold()

        def do_activate(self):
            self.window = SimpleNamespace(_activate_item=record)

    raise SystemExit(Application(os.environ["TUBEFIN_URI_APP_ID"]).run(["tubefin", *sys.argv[2:]]))

if "--private-bus" not in sys.argv:
    with tempfile.TemporaryDirectory(prefix="tubefin-uri-bus-") as bus_home:
        bus_env = os.environ.copy()
        for key in (
            "HOME",
            "XDG_CONFIG_HOME",
            "XDG_CACHE_HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "XDG_RUNTIME_DIR",
        ):
            bus_env[key] = str(Path(bus_home) / key)
            Path(bus_env[key]).mkdir(mode=0o700)
        raise SystemExit(
            subprocess.call(
                ["dbus-run-session", "--", sys.executable, __file__, "--private-bus"],
                env=bus_env,
            )
        )

with tempfile.TemporaryDirectory(prefix="tubefin-uri-") as temporary:
    root = Path(temporary)
    env = os.environ.copy()
    for key in (
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
    ):
        env[key] = str(root / key)
        Path(env[key]).mkdir(mode=0o700)
    env.update(
        GDK_BACKEND="x11",
        GSK_RENDERER="cairo",
        XDG_CURRENT_DESKTOP="Generic",
        DE="generic",
        TUBEFIN_URI_APP_ID=f"com.neg_zero.Tubefin.OpenSmoke{os.getpid()}",
        TUBEFIN_URI_LOG=str(root / "opened.jsonl"),
    )
    server = subprocess.Popen(
        ["Xvfb", "-displayfd", "1", "-screen", "0", "1280x900x24", "-nolisten", "tcp"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    env["DISPLAY"] = ":" + server.stdout.readline().strip()
    applications = Path(env["XDG_DATA_HOME"]) / "applications"
    applications.mkdir()
    desktop_id = "com.neg-zero.Tubefin.desktop"
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "data" / desktop_id, applications / desktop_id
    )
    (root / "bin").mkdir()
    launcher = root / "bin/tubefin"
    launcher.write_text(
        "#!/bin/sh\nexec "
        + shlex.join([sys.executable, str(Path(__file__).resolve()), "--service"])
        + ' "$@"\n'
    )
    launcher.chmod(0o700)
    env["PATH"] = str(root / "bin") + ":" + env["PATH"]
    (Path(env["XDG_CONFIG_HOME"]) / "mimeapps.list").write_text(
        f"[Default Applications]\nx-scheme-handler/tubefin={desktop_id}\n"
    )
    launches = []
    service_pid = None
    try:
        for count, video in enumerate(["YpPxGsELTgU", "dQw4w9WgXcQ"], 1):
            launches.append(
                subprocess.Popen(["xdg-open", f"tubefin:https://youtu.be/{video}"], env=env)
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                rows = (
                    [json.loads(line) for line in (root / "opened.jsonl").read_text().splitlines()]
                    if (root / "opened.jsonl").exists()
                    else []
                )
                if len(rows) >= count:
                    break
                time.sleep(0.02)
            assert len(rows) == count, rows
            assert rows[-1]["id"] == video, rows
            service_pid = rows[0]["pid"]
            assert rows[-1]["pid"] == service_pid, "Second link spawned a second application"
        print("XDG_OPEN_COLD_AND_EXISTING_INSTANCE_PASS", flush=True)
    finally:
        if service_pid:
            os.kill(service_pid, 15)
        for process in launches:
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=3)
        server.terminate()
        server.wait(timeout=3)
