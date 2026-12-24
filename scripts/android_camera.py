#!/usr/bin/env python3
"""Camera-to-webcam protocol for the unified `android` CLI.

The mechanism, end to end:

    phone camera2
        -> scrcpy-server.jar (pushed by adb, runs on the phone)
        -> H.264 encoded over the adb TCP transport
        -> scrcpy on the host decodes it
        -> frames written into a v4l2loopback device
        -> /dev/videoN, which every conferencing app already knows how to open

Two transport modes exist and both are supported:

  plain  adb over TCP 5555, already paired and authorized.  Needs the phone
         to run a persistent adbd on 5555, which a rooted phone does.

  tls    adb over TCP with wireless debugging (Android 11+).  The port is
         randomized and the transport is TLS.  This is the stock path.

The only hard requirement on top of adb is that the phone runs Android 12 or
newer: scrcpy's camera source is served by the Android camera2 API, and
before Android 12 there is no way to ask the phone for a camera stream.

v4l2loopback has one subtlety that matters.  With `exclusive_caps=1` the
device refuses to be opened for reading unless a writer already holds it,
so a conferencing app sees "camera busy" or nothing at all.  With
`exclusive_caps=0` the device can be opened by a reader first and the writer
attaches later.  The device therefore has to be configured that way.
"""

from __future__ import annotations

import fcntl
import json
import math as _math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, asdict

HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULT_SINK = "/dev/video0"
DEFAULT_LABEL = "Android Webcam"
DEFAULT_SIZE = "1280x720"
DEFAULT_FPS = 30
MODPROBE_CONF = "/etc/modprobe.d/v4l2loopback.conf"
MODULES_CONF = "/etc/modules-load.d/v4l2loopback.conf"


class CameraError(RuntimeError):
    """Any failure in the camera path. The message is user-facing."""


# --------------------------------------------------------------------------
# host-side capability checks
# --------------------------------------------------------------------------

def scrcpy_version() -> tuple[int, int]:
    """Return scrcpy's (major, minor). Raises CameraError if it is missing."""
    if not shutil.which("scrcpy"):
        raise CameraError("scrcpy is not installed")
    try:
        out = subprocess.run(["scrcpy", "--version"], capture_output=True,
                             text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise CameraError(f"could not run scrcpy: {exc}") from exc
    match = re.search(r"scrcpy (\d+)\.(\d+)", out)
    if not match:
        raise CameraError(f"could not parse scrcpy version from: {out.strip()!r}")
    return int(match.group(1)), int(match.group(2))


def scrcpy_supports_camera() -> tuple[bool, str]:
    """Check that this scrcpy has --video-source and --v4l2-sink.

    Camera support arrived in scrcpy 4.1 and the v4l2 sink in 2.0, but a
    build can also be missing the options, so the help text is the truth.
    """
    try:
        out = subprocess.run(["scrcpy", "--help"], capture_output=True,
                             text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise CameraError(f"could not run scrcpy: {exc}") from exc
    if "--video-source" not in out:
        return False, "this scrcpy has no --video-source option (needs scrcpy 4.1+)"
    if "--v4l2-sink" not in out:
        return False, "this scrcpy has no --v4l2-sink option (Linux only)"
    return True, "ok"


def loopback_module_loaded() -> bool:
    try:
        out = subprocess.run(["lsmod"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "v4l2loopback" in out


def sink_device(sink: str = DEFAULT_SINK) -> str | None:
    """Return the v4l2loopback device path, or None if there is none."""
    if os.path.exists(sink):
        return sink
    # The configured number may differ from the one that got allocated.
    for candidate in sorted(_video_devices()):
        if _is_loopback(candidate):
            return candidate
    return None


def _video_devices() -> list[str]:
    base = "/dev"
    try:
        names = os.listdir(base)
    except OSError:
        return []
    return [os.path.join(base, n) for n in names if n.startswith("video")]


def _is_loopback(path: str) -> bool:
    if not shutil.which("v4l2-ctl"):
        return False
    try:
        out = subprocess.run(["v4l2-ctl", "-d", path, "--all"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "v4l2 loopback" in out


def sink_label(path: str) -> str:
    if not shutil.which("v4l2-ctl"):
        return ""
    try:
        out = subprocess.run(["v4l2-ctl", "-d", path, "--all"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        if "Card type" in line:
            return line.split(":", 1)[1].strip()
    return ""


def sink_formats(path: str) -> list[str]:
    """The resolutions the loopback device accepts.

    v4l2-ctl reports either a list of discrete sizes or a continuous
    range, depending on the driver.  The v4l2loopback device on this host
    reports a continuous range, so both forms are handled.
    """
    if not shutil.which("v4l2-ctl"):
        return []
    try:
        out = subprocess.run(["v4l2-ctl", "-d", path, "--list-formats-ext"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []

    sizes = []
    # A discrete size is listed on its own.
    for match in re.finditer(r"Size:\s+Discrete\s+(\d+x\d+)", out):
        if match.group(1) not in sizes:
            sizes.append(match.group(1))
    # A continuous size is a range, so the maximum is what it can do.
    for match in re.finditer(r"Size:\s+Continuous\s+(\d+)x(\d+)\s*-\s*(\d+)x(\d+)",
                             out):
        largest = f"{match.group(3)}x{match.group(4)}"
        if largest not in sizes:
            sizes.append(largest)
    return sizes


def check_host() -> dict:
    """Everything the host needs for the camera path, as one report."""
    report = {
        "scrcpy": None,
        "scrcpy_version": None,
        "camera_supported": False,
        "camera_note": "",
        "loopback_loaded": loopback_module_loaded(),
        "sink": None,
        "sink_label": "",
        "sink_formats": [],
        "sink_format": "",
        "problems": [],
    }
    try:
        major, minor = scrcpy_version()
        report["scrcpy_version"] = f"{major}.{minor}"
    except CameraError as exc:
        # The loopback device is a separate concern.  Returning here would
        # hide it, so the rest of the checks still run.
        report["problems"].append(str(exc))

    report["scrcpy"] = shutil.which("scrcpy")
    try:
        ok, note = scrcpy_supports_camera()
    except CameraError as exc:
        ok, note = False, str(exc)
    report["camera_supported"] = ok
    report["camera_note"] = note
    if not ok:
        report["problems"].append(note)

    if not report["loopback_loaded"]:
        report["problems"].append(
            "the v4l2loopback kernel module is not loaded "
            "(pacman -S v4l2loopback-dkms)")

    device = sink_device()
    if device:
        report["sink"] = device
        report["sink_label"] = sink_label(device)
        report["sink_formats"] = sink_formats(device)
        # The format the device is actually pinned to. A reader needs
        # this to know whether the pin is the one the camera path needs,
        # because the supported sizes on their own do not say it.
        try:
            report["sink_format"] = sink_format(device)
        except CameraError:
            report["sink_format"] = ""
        # The size a reader will be told is the size the device is set
        # to, and that is the size the stream has to use.  A device that
        # is already set to some size is fine on its own: the stream
        # takes that size.  What is not fine is a stream running at a
        # size the device does not have, because then the reader expects
        # one size and gets another, so no frame completes.
        #
        # A device with no size at all is a different problem: it has
        # nothing to tell a reader, so the read fails.
        if not report["sink_format"]:
            report["problems"].append(
                f"the loopback device has no format set, so a reader will "
                f"fail with 'VIDIOC_STREAMON returned -1'. Pin it with: "
                f"sudo v4l2loopback-ctl set-caps {device} "
                f"YU12:{DEFAULT_SIZE}")
        else:
            streams = [s for s in running_webcam() if s.get("argv")]
            set_size = sink_size(device)
            for stream in streams:
                stream_size = stream_size_from_argv(stream["argv"])
                if stream_size and set_size and stream_size != set_size:
                    report["problems"].append(
                        f"the stream is writing {stream_size} but the "
                        f"loopback device is set to {set_size}, so a reader "
                        f"will not get a whole frame. Restart the stream "
                        f"with 'android webcam start --background'")
                    break
    else:
        report["problems"].append(
            f"no v4l2loopback device found (expected {DEFAULT_SINK})")

    return report


# --------------------------------------------------------------------------
# device-side checks
# --------------------------------------------------------------------------

def _split_detail(detail: str) -> list[str]:
    """Split the parenthetical camera detail into its fields.

    The server prints them in a fixed order:

        back, 4640x3472, fps={7.5, 15, 30, 60}, zoom-range=[1, 10]

    The first two are the facing and the size.  Everything after them is a
    keyed field, and two of those carry commas of their own: the fps set is
    a braced list and the zoom range is a bracketed pair.  A keyed field
    runs until the next key starts.
    """
    pieces = [p.strip() for p in detail.split(",") if p.strip()]
    if len(pieces) <= 2:
        return pieces

    fields = pieces[:2]
    keys = ("fps=", "zoom-range=", "torch=")
    # A field that opened a bracket or a brace keeps it until it closes, so
    # the commas inside it do not split it.
    openers = {"{": "}", "[": "]"}
    stack: list[str] = []
    for piece in pieces[2:]:
        if not stack and any(piece.startswith(key) for key in keys):
            fields.append(piece)
        else:
            # A continuation of the keyed field above it.  The server
            # separates its list entries with ", ", so the space is put
            # back to keep the value exactly as the server wrote it.
            fields[-1] = f"{fields[-1]}, {piece}"
        for char in piece:
            if char in openers and not stack:
                stack.append(openers[char])
            elif stack and char == stack[-1]:
                stack.pop()
    return fields


def parse_camera_list(text: str) -> list[dict]:
    """Parse the camera list that scrcpy's server prints.

    The format comes from the server's LogUtils.buildCameraListMessage in
    scrcpy v5.0.1:

        List of cameras:
            --camera-id=0    (back, 4640x3472, fps={7.5, 15, 30, 60})
            --camera-id=1    (front, 2592x1944, fps={7.5, 15, 30, 60})

    with the optional suffix ", zoom-range=1.0,10.0" on Android 11+, and
    the sizes listed under each camera for --list-camera-sizes.

    The list arrives through the server's log, so it is mixed with other
    server output on stdout.
    """
    cameras = []
    current = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Each camera starts with its own --camera-id option.
        id_match = re.search(r"--camera-id=(\S+)", line)
        if id_match:
            current = {"id": id_match.group(1)}
            cameras.append(current)
            # The rest of the line is "(facing, WxH, fps={...}, ...)".
            # The fps set contains commas of its own, so the fields cannot
            # be split on a plain comma.
            detail = line[line.index("(") + 1:] if "(" in line else ""
            detail = detail.rstrip(")")
            fields = _split_detail(detail)
            if fields:
                current["facing"] = fields[0]
            for part in fields[1:]:
                size_match = re.match(r"^(\d+)x(\d+)$", part)
                if size_match:
                    current["size"] = (f"{size_match.group(1)}"
                                       f"x{size_match.group(2)}")
                    continue
                if part.startswith("fps="):
                    current["fps"] = part[len("fps="):]
                    continue
                if part.startswith("zoom-range="):
                    current["zoom_range"] = part[len("zoom-range="):]
            continue

        # A size line belongs to the camera above it.  The high speed
        # section writes the size with its frame rates after it, on the
        # same line:
        #     - 1280x720 (fps={60, 120})
        # so the frame rates are allowed to follow the size.
        if current is not None:
            size_match = re.match(r"^-\s*(\d+)x(\d+)\b", line)
            if size_match:
                size = f"{size_match.group(1)}x{size_match.group(2)}"
                # A size can be listed twice, once normally and once in
                # the high speed section.  It is still one size.
                sizes = current.setdefault("sizes", [])
                if size not in sizes:
                    sizes.append(size)
            elif line.startswith("High speed capture"):
                current["high_speed"] = True

    return cameras


def list_cameras(serial: str) -> list[dict]:
    """Ask the phone which cameras it has.

    scrcpy asks the on-device server for the camera list and prints it.
    """
    try:
        proc = subprocess.run(
            ["scrcpy", "-s", serial, "--list-cameras"],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CameraError(f"could not list cameras: {exc}") from exc

    text = proc.stdout + proc.stderr
    if "Camera mirroring is not supported before Android 12" in text:
        raise CameraError(
            "this phone is older than Android 12, so its camera cannot be "
            "streamed (scrcpy needs Android 12+ for a camera source)")
    if "Camera mirroring is not supported" in text:
        raise CameraError("the phone does not support camera mirroring")

    cameras = parse_camera_list(text)
    if not cameras and "List of cameras:" in text and "(none)" in text:
        return []
    return cameras


def list_camera_sizes(serial: str) -> list[dict]:
    """Ask the phone which capture sizes its cameras support.

    This matters because scrcpy does not check.  The server takes the
    requested size as given, and when the camera cannot produce it the
    capture session fails.  There is no fallback: the server refuses to
    resize when an explicit size was asked for, so the stream dies.
    """
    try:
        proc = subprocess.run(
            ["scrcpy", "-s", serial, "--list-camera-sizes"],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CameraError(f"could not list camera sizes: {exc}") from exc

    text = proc.stdout + proc.stderr
    if "Camera mirroring is not supported" in text:
        raise CameraError("the phone does not support camera mirroring")
    return parse_camera_list(text)


def camera_facing_free(serial: str, facing: str, cameras=None) -> dict:
    """Ask the phone whether the requested camera is free right now.

    Another app can hold the camera, and the phone refuses the other side
    entirely with a "higher-priority client using camera" error.  On this
    device the face-unlock app takes the front camera every so often, which
    is enough to kill a stream that then cannot come back on its own.

    The answer is looked up in the camera service's own dump rather than
    guessed from a timeout, so a refusal is reported before the stream
    starts instead of after it dies.

    The camera service's device ids are the same ids scrcpy reports, which
    the phone's own dump confirms with "Device 0 maps to 0".  So the ids
    that belong to the wanted facing come from the camera list, and the
    held ids are compared against them.  A camera held that is on the
    OTHER side does not block the wanted one.
    """
    try:
        proc = subprocess.run(
            ["adb", "-s", serial, "shell", "dumpsys", "media.camera"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": True, "free": True, "detail": f"could not ask: {exc}"}

    text = proc.stdout
    if not text.strip():
        return {"ok": True, "free": True, "detail": "the phone did not answer"}

    # The open clients are listed between this marker and the next
    # section, which is not indented the same way.
    marker = "Active Camera Clients:"
    start = text.find(marker)
    if start < 0:
        # No marker at all is the normal case on a phone whose dump has
        # the list under a different name.  Treat it as "nobody holds it".
        return {"ok": True, "free": True, "detail": "no client list in the dump"}

    section = text[start + len(marker):]
    end = section.find("Allowed user IDs")
    if end >= 0:
        section = section[:end]

    if "Camera ID:" not in section:
        return {"ok": True, "free": True,
                "detail": "no camera client is open on the phone"}

    # Some app holds a camera.  Work out whether it holds the one that
    # was asked for, or only the other side.
    ids = re.findall(r"Camera ID: (\d+)", section)
    packages = re.findall(r"Client Package Name: ([\w.]+)", section)

    wanted_ids = set()
    if isinstance(cameras, list):
        for camera in cameras:
            if not isinstance(camera, dict):
                continue
            if camera.get("facing") == facing:
                wanted_ids.add(str(camera.get("id", "")))

    # With no camera list to compare against, a held camera is assumed to
    # block the wanted one.  That is the safe direction: the caller falls
    # back to the other camera rather than starting a stream that is
    # certain to be refused.
    blocking = [i for i in ids if not wanted_ids or i in wanted_ids]

    detail = (f"the phone has camera {','.join(ids) or '(unknown)'} open"
              + (f" for {', '.join(packages)}" if packages else ""))
    if not blocking:
        return {"ok": True, "free": True, "held_ids": ids,
                "held_by": packages, "detail": detail}
    return {"ok": True, "free": False, "held_ids": ids,
            "held_by": packages, "detail": detail}


def supported_sizes(cameras: list[dict]) -> list[str]:
    """Every capture size the phone reported, without duplicates."""
    sizes: list[str] = []
    for camera in cameras:
        for size in camera.get("sizes", []):
            if size not in sizes:
                sizes.append(size)
    return sizes


def check_camera_size(serial: str, size: str,
                      cameras: list[dict] | None = None) -> dict:
    """Check that the phone can actually produce the requested size.

    scrcpy passes the size straight through to the phone, and the phone
    fails the capture session if it cannot produce it.  The server will
    not fall back to another size, because an explicit size stops it
    from applying new video constraints.  So a size the phone does not
    support is a stream that starts and then dies.
    """
    if cameras is None:
        cameras = list_camera_sizes(serial)

    available = supported_sizes(cameras)
    result = {
        "ok": True,
        "size": size,
        "available": available,
        "detail": "",
    }
    if not available:
        # The phone did not report any sizes, so there is nothing to
        # check against.  That is not a failure.
        result["detail"] = "the phone did not report its camera sizes"
        return result

    if size in available:
        return result

    result["ok"] = False
    result["detail"] = (
        f"the phone does not support {size}. Its cameras support: "
        f"{', '.join(available)}")
    return result


def supported_fps(cameras: list[dict]) -> list[float]:
    """Every frame rate the phone reported, without duplicates.

    The server reports them as a set, for example "fps={7.5, 15, 30, 60}".
    """
    rates: list[float] = []
    for camera in cameras:
        raw = camera.get("fps", "")
        if not raw:
            continue
        raw = raw.strip()
        if raw.startswith("{") and raw.endswith("}"):
            raw = raw[1:-1]
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                value = float(part)
            except ValueError:
                continue
            if value not in rates:
                rates.append(value)
    return sorted(rates)


def check_camera_fps(serial: str, fps: int,
                     cameras: list[dict] | None = None) -> dict:
    """Check that the phone can produce the requested frame rate.

    The server asks the camera for exactly this rate.  A camera that
    cannot do it may clamp the request or fail the session, depending
    on the phone, so the rate is checked against what the phone
    reported.  A camera that reports no rates is not refused, because
    there is nothing to check against.
    """
    if cameras is None:
        cameras = list_camera_sizes(serial)

    available = supported_fps(cameras)
    result = {
        "ok": True,
        "fps": fps,
        "available": available,
        "detail": "",
    }
    if not available:
        result["detail"] = "the phone did not report its camera frame rates"
        return result

    if float(fps) in available:
        return result

    result["ok"] = False
    shown = ", ".join(str(rate) for rate in available)
    result["detail"] = (
        f"the phone does not report {fps} fps. Its cameras report: {shown}")
    return result


def device_android_version(serial: str) -> int:
    """The phone's SDK level, or 0 if it cannot be read."""
    try:
        proc = subprocess.run(
            ["adb", "-s", serial, "shell", "getprop", "ro.build.version.sdk"],
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return 0
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return 0


def device_model(serial: str) -> str:
    try:
        proc = subprocess.run(
            ["adb", "-s", serial, "shell", "getprop", "ro.product.model"],
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip()


def keep_phone_awake(serial: str) -> dict:
    """Wake the phone and stop the screen from sleeping again.

    This is not a nicety.  The phone's camera HAL releases the camera when
    the screen turns off, and scrcpy's on-device server is a camera client
    like any other, so the stream ends with the screen.  Measured on this
    host: the stream ran indefinitely while the screen was awake, and the
    camera buffer went black and the process exited once it slept.

    The wake has to be more than one key event.  Measured on this device:

      KEYCODE_WAKEUP alone   leaves the phone in "Dozing", which is the
                             ambient display.  The camera is released in
                             Dozing, so the frame goes black.
      KEYCODE_MENU           wakes it all the way to "Awake".  This is
                             the key a device without a soft keyboard
                             uses, and it is the one that works here.

    And the stay-awake setting only holds while the screen is genuinely
    on: `svc power stayon true` on a phone that is not charging keeps the
    screen on only if the screen is already lit, so it has to come after
    the wake and in the same shell invocation.  Run as separate adb calls
    the phone can fall back to Dozing in between, and the setting then
    has nothing to hold.

    So the whole sequence runs as one shell command, in one order:

        input keyevent KEYCODE_WAKEUP; input keyevent KEYCODE_MENU;
        svc power stayon true

    The keyguard is dismissed too, because a locked screen keeps the
    phone in a state where the camera produces a black frame even while
    the device is awake.

    All of it is adb shell, and none of it needs root.
    """
    result: dict = {"ok": False, "detail": "", "wakefulness": ""}

    # One shell command, so the phone cannot fall asleep between the
    # steps.  The semicolons are the shell's, inside one quoted argument,
    # so nothing here is interpreted by the host's shell.
    sequence = (
        "input keyevent KEYCODE_WAKEUP; "
        "input keyevent KEYCODE_MENU; "
        "svc power stayon true; "
        "settings put global stay_on_while_plugged_in 3; "
        "wm dismiss-keyguard"
    )
    try:
        proc = subprocess.run(
            ["adb", "-s", serial, "shell", sequence],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        result["detail"] = f"could not run the wake sequence: {exc}"
        return result
    if proc.returncode != 0:
        result["detail"] = (f"the wake sequence failed: "
                            f"{(proc.stderr or proc.stdout).strip()[:160]}")
        return result

    # The setting is read back, because it is the thing that has to hold
    # for the stream to survive.  A phone that refuses it says so here
    # rather than in a stream that dies ten minutes later.
    try:
        proc = subprocess.run(
            ["adb", "-s", serial, "shell", "dumpsys", "power"],
            capture_output=True, text=True, timeout=20)
        match = re.search(r"mWakefulness=(\w+)", proc.stdout)
        result["wakefulness"] = match.group(1) if match else ""
    except (OSError, subprocess.SubprocessError):
        pass

    # "Awake" is the state that matters.  "Dozing" is the ambient
    # display, and the camera is released there.  "Doze" is the state
    # before the ambient display turns on, and the camera is released
    # there too.
    if result["wakefulness"] == "Awake":
        result["ok"] = True
    else:
        result["ok"] = False
        result["detail"] = (f"the phone is {result['wakefulness'] or 'asleep'}, "
                            f"so the camera will not produce a picture")
    return result


# The screen-off timeout is pinned while a webcam stream runs, because it
# is the only stay-awake that holds on battery: `svc power stayon` and
# `stay_on_while_plugged_in` both require the phone to be charging, so on
# WiFi the screen still times out, the camera HAL releases the camera,
# and the stream keeps running while writing black frames.  The previous
# value is saved once so `webcam stop` can put it back; a second start
# must not overwrite the user's own timeout with the pinned one.
SCREEN_TIMEOUT_MAX_MS = "2147483647"


def _screen_timeout_state_path() -> str:
    base = os.environ.get(
        "XDG_STATE_HOME", os.path.expanduser("~/.local/state"))
    return os.path.join(base, "android-scrcpy-control",
                        "screen-awake.json")


def _adb_shell(serial: str, command: str, timeout: int = 20) -> dict:
    try:
        proc = subprocess.run(
            ["adb", "-s", serial, "shell"] + command.split(),
            capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "detail": str(exc), "out": ""}
    return {"ok": proc.returncode == 0, "out": proc.stdout.strip(),
            "detail": (proc.stderr or proc.stdout).strip()[:160]}


def hold_screen_awake(serial: str) -> dict:
    """Pin the screen-on timeout for as long as the stream runs.

    Returns the previous timeout in `previous` so the caller can say
    what was changed.  The pin is only applied when the current value
    could be read: a timeout that cannot be restored is worse than one
    that was never changed.
    """
    result: dict = {"ok": False, "detail": "", "previous": ""}
    current = _adb_shell(serial, "settings get system screen_off_timeout")
    if not current["ok"]:
        result["detail"] = (f"could not read the screen timeout: "
                            f"{current['detail']}")
        return result
    previous = current["out"]

    path = _screen_timeout_state_path()
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w") as handle:
                json.dump({"screen_off_timeout": previous,
                           "serial": serial}, handle)
        except OSError as exc:
            result["detail"] = f"could not record the screen timeout: {exc}"
            return result

    put = _adb_shell(
        serial,
        f"settings put system screen_off_timeout {SCREEN_TIMEOUT_MAX_MS}")
    if not put["ok"]:
        result["detail"] = (f"the phone refused the screen timeout: "
                            f"{put['detail']}")
        try:
            os.unlink(path)
        except OSError:
            pass
        return result
    result["ok"] = True
    result["previous"] = previous
    return result


def release_screen_awake(serial: str) -> dict:
    """Put the screen-off timeout back after the stream ends.

    A missing state file means nothing was pinned, so there is nothing
    to restore -- the common case when the phone was unreachable for the
    whole stream and the hold never ran.
    """
    result: dict = {"ok": False, "detail": "", "restored": ""}
    path = _screen_timeout_state_path()
    try:
        with open(path) as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        return result
    previous = saved.get("screen_off_timeout", "")
    # The phone the stream ran on is the one that has to be restored;
    # the serial in the file wins over the caller's guess when they
    # differ, because a re-paired phone keeps the same adb name only
    # until it does not.
    target = saved.get("serial") or serial
    if previous == "null":
        shell = _adb_shell(target, "settings delete system screen_off_timeout")
    elif previous:
        shell = _adb_shell(
            target, f"settings put system screen_off_timeout {previous}")
    else:
        result["detail"] = "the saved screen timeout was unreadable"
        return result
    if not shell["ok"]:
        result["detail"] = (f"could not restore the screen timeout: "
                            f"{shell['detail']}")
        return result
    try:
        os.unlink(path)
    except OSError:
        pass
    result["ok"] = True
    result["restored"] = previous
    return result


# --------------------------------------------------------------------------
# the command
# --------------------------------------------------------------------------

@dataclass
class WebcamConfig:
    facing: str = "back"
    camera_id: str | None = None
    size: str = DEFAULT_SIZE
    fps: int = 30
    torch: bool = False
    sink: str = DEFAULT_SINK
    buffer_ms: int = 120
    bit_rate: str = "8M"
    preview: bool = False
    with_audio: bool = False
    extra: list[str] = field(default_factory=list)


def build_argv(serial: str, config: WebcamConfig) -> list[str]:
    """The exact scrcpy command that turns the phone into a webcam.

    This is the whole protocol in one function.  --video-source=camera makes
    the on-device server open the camera instead of the screen, and
    --v4l2-sink sends the decoded frames to a loopback device rather than to
    a window.
    """
    argv = ["scrcpy", "-s", serial, "--video-source=camera"]
    if config.camera_id:
        argv.append(f"--camera-id={config.camera_id}")
    else:
        argv.append(f"--camera-facing={config.facing}")
    argv.append(f"--camera-size={config.size}")
    argv.append(f"--camera-fps={config.fps}")
    if config.torch:
        argv.append("--camera-torch")
    argv.append(f"--v4l2-sink={config.sink}")
    if config.buffer_ms:
        argv.append(f"--v4l2-buffer={config.buffer_ms}")
    if config.bit_rate:
        argv.append(f"--video-bit-rate={config.bit_rate}")
    if not config.preview:
        argv.append("--no-window")
    if not config.with_audio:
        argv.append("--no-audio")
    argv.extend(config.extra)
    return argv


def running_webcam() -> list[dict]:
    """Every webcam stream currently running on this host.

    The process is found by reading every process's command line, because
    scrcpy does not write a pid file.  The check cannot simply look at the
    first argument: a script launched through a shell has "bash" there
    and the real program further along.  So the command line is searched
    for the scrcpy executable and for the options that make it a camera
    stream.
    """
    streams = []
    proc_dir = "/proc"
    try:
        pids = [p for p in os.listdir(proc_dir) if p.isdigit()]
    except OSError:
        return streams
    for pid in pids:
        cmdline_path = os.path.join(proc_dir, pid, "cmdline")
        try:
            with open(cmdline_path, "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        if not raw:
            continue
        args = [a.decode("utf8", "replace") for a in raw.split(b"\0") if a]
        if not args:
            continue

        # The program can be the first argument or, when it is a script,
        # a later one.  The interpreter is not the program.
        program = None
        for arg in args:
            base = os.path.basename(arg)
            if base in ("bash", "sh", "dash", "env", "python", "python3"):
                continue
            program = base
            break
        if program != "scrcpy":
            continue

        # The argument has to be the flag itself, not a longer flag that
        # merely contains the text.  scrcpy accepts both
        # "--v4l2-sink=/dev/video0" and "--v4l2-sink /dev/video0", so
        # both have to be recognised.
        has_sink = any(a == "--v4l2-sink" or a.startswith("--v4l2-sink=")
                       for a in args)
        if not has_sink:
            continue
        if "--video-source=camera" not in args:
            continue
        streams.append({"pid": int(pid), "argv": args})
    return streams


def stop_webcam() -> int:
    """Stop every running webcam stream. Returns how many were stopped.

    The whole process group is signalled, not just the one process.  A
    detached stream is started in its own session, and scrcpy may have
    children that hold the loopback device open.  Killing only the
    parent would leave the device busy, so the next stream would fail
    to open it.
    """
    streams = running_webcam()
    for stream in streams:
        _kill_tree(stream["pid"], 15)
    if streams:
        time.sleep(1.0)
        for stream in running_webcam():
            _kill_tree(stream["pid"], 9)
    return len(streams)


def _kill_tree(pid: int, sig: int) -> None:
    """Signal a process and everything it started.

    The process group is signalled first, because that reaches the
    children in one go.  The children are then walked as well, because
    a process that changed its own group would otherwise be missed.
    """
    # The children are collected before the parent dies, because after
    # that its child list is gone.
    children = []
    try:
        task_dir = f"/proc/{pid}/task"
        for tid in os.listdir(task_dir):
            kids_path = os.path.join(task_dir, tid, "children")
            try:
                with open(kids_path) as handle:
                    kids = handle.read().split()
            except OSError:
                continue
            children.extend(int(k) for k in kids)
    except OSError:
        pass

    try:
        # The group is only signalled when the process is in one of its
        # own.  A foreground stream shares the group of the shell that
        # started it, and signalling that would kill this process too.
        group = os.getpgid(pid)
        if group != os.getpgrp():
            os.killpg(group, sig)
        else:
            os.kill(pid, sig)
    except OSError:
        try:
            os.kill(pid, sig)
        except OSError:
            pass

    for child in children:
        _kill_tree(child, sig)


def sink_has_signal(path: str, timeout: float = 6.0) -> dict:
    """Whether a writer is attached to the loopback device.

    v4l2loopback publishes the number of buffers its output side has
    allocated in sysfs.  A writer that has attached allocates buffers;
    with no writer the count is zero.  That answers "is anything being
    written into the device", which is the first of the two questions
    worth asking.

    It deliberately does not answer the second one.  The driver hands a
    reader a frame even when no writer is attached -- a flat fill -- and
    a phone whose camera HAL has dropped the camera writes flat black
    frames.  So "a frame was read" and "the device has a writer" are both
    compatible with a picture that does not exist.  `sink_frame_stats`
    reads the content, and that is what proves there is a picture.
    """
    name = os.path.basename(path.rstrip("/"))
    sysfs = os.path.join("/sys/devices/virtual/video4linux", name, "buffers")
    try:
        with open(sysfs) as handle:
            count = int(handle.read().strip() or "0")
    except (OSError, ValueError):
        # No sysfs entry means this is not a v4l2loopback device, so the
        # buffer count cannot answer.  Fall back to the old driver text
        # rather than claiming there is no writer.
        return _sink_has_signal_text(path, timeout)
    if count > 0:
        return {"ok": True, "detail": f"a writer holds {count} buffer(s) on the loopback"}
    return {"ok": False, "detail": "no writer is attached to the loopback"}


def _sink_has_signal_text(path: str, timeout: float = 6.0) -> dict:
    """The driver-text fallback for a device that is not v4l2loopback."""
    if not shutil.which("v4l2-ctl"):
        return {"ok": False, "detail": "v4l2-ctl is not installed"}
    try:
        proc = subprocess.run(
            ["v4l2-ctl", "-d", path, "--all"],
            capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "detail": str(exc)}
    text = proc.stdout
    if "no signal" in text:
        return {"ok": False, "detail": "the device is open but has no signal yet"}
    match = re.search(r"Video input : \d+ \(([^)]*)\)", text)
    detail = match.group(1) if match else "signal present"
    return {"ok": True, "detail": detail}


# The luma plane of each pixel format v4l2loopback can be configured with.
# Planar formats put Y first, packed YUV formats interleave it, and RGB
# formats have to be converted.  Anything unknown is treated as planar,
# which is what the CLI itself negotiates.
_PACKED_YUV = ("YUYV", "YUY2", "UYVY")
_PACKED_RGB = ("RGB24", "BGR24", "RGB32", "BGR32", "ARGB32", "XRGB32", "ABGR32")

# Pixel formats mapped to (ffmpeg rawvideo name, bytes-per-pixel numerator,
# denominator, chroma swap).  The byte count of a delivered frame is the
# authority on its real geometry: the phone's encoder crops frames to a
# multiple of 16 (a requested 1920x1080 arrives as 1920x1072) while the
# loopback keeps advertising the requested size, and readers that check
# bytesused against the advertised size -- ffmpeg's v4l2 demuxer being the
# common one -- drop every frame.  Deriving the height from the byte count
# is what lets a capture succeed anyway.
_FRAME_FORMATS = {
    "YU12": ("yuv420p", 3, 2, False),
    "I420": ("yuv420p", 3, 2, False),
    "YV12": ("yuv420p", 3, 2, True),
    "NV12": ("nv12", 3, 2, False),
    "NV21": ("nv21", 3, 2, False),
    "YUYV": ("yuyv422", 2, 1, False),
    "YUY2": ("yuyv422", 2, 1, False),
    "UYVY": ("uyvy422", 2, 1, False),
    "RGB3": ("rgb24", 3, 1, False),
    "BGR3": ("bgr24", 3, 1, False),
    "GREY": ("gray", 1, 1, False),
    "Y8": ("gray", 1, 1, False),
    "Y16": ("gray16le", 2, 1, False),
}


def _frame_shape(raw_len: int, pixel_format: str, width: int):
    """The real geometry of a raw frame, from its byte count.

    Returns a dict with width, height, the ffmpeg rawvideo pixel format
    name and whether the two chroma planes have to be swapped (YV12), or
    None when the format is unknown or the byte count does not describe
    a whole number of frames at this width.
    """
    spec = _FRAME_FORMATS.get((pixel_format or "").upper())
    if spec is None:
        return None
    pix_fmt, num, den, swap = spec
    # raw_len = width * height * num / den, so the height has to divide
    # exactly; a remainder means the buffer is not one frame of this
    # format and guessing would produce a corrupt image.
    if width <= 0 or raw_len * den % (width * num):
        return None
    height = raw_len * den // (width * num)
    if height <= 0:
        return None
    return {"width": width, "height": height, "pix_fmt": pix_fmt,
            "swap_chroma": swap}


def _luma_samples(raw: bytes, pixel_format: str, width: int, height: int):
    """The luma bytes of one raw frame, as a stepped slice."""
    fmt = (pixel_format or "").upper()
    pixels = width * height

    if fmt in _PACKED_YUV:
        # YUYV: Y0 U Y1 V.  UYVY: U Y0 V Y1.
        offset = 0 if fmt.startswith("YU") else 1
        return raw[offset:pixels * 2:2]

    if fmt in _PACKED_RGB:
        # One luminance value per pixel, computed on a sample rather than
        # every pixel: the spread is what matters, not the exact mean.
        step = 4 if fmt.endswith("32") else 3
        order = "bgr" if fmt.startswith("B") or fmt.startswith("A") else "rgb"
        out = bytearray()
        for i in range(0, min(len(raw), pixels * step), step * 16):
            base = i
            if order == "rgb":
                r, g, b = raw[base], raw[base + 1], raw[base + 2]
            else:
                b, g, r = raw[base], raw[base + 1], raw[base + 2]
            out.append((r * 299 + g * 587 + b * 114) // 1000)
        return bytes(out)

    # YU12 / YV12 / I420 / NV12 / NV21 and anything unknown: Y is the
    # first plane, one byte per pixel.
    return raw[:pixels]


def sink_frame_stats(path: str = DEFAULT_SINK, timeout: float = 5.0) -> dict:
    """Read one frame from the loopback and measure whether it has a picture.

    A flat fill is what the driver returns with no writer, and what a
    phone whose camera HAL has gone to sleep writes.  Both are valid
    frames of the right size, so byte counts and formats say the camera
    works when it does not.  A real camera frame, even a dark one, has
    sensor noise and structure; a flat fill does not.  The spread of the
    luma plane is therefore the measurement that separates the two.
    """
    v4l2 = shutil.which("v4l2-ctl")
    if not v4l2:
        return {"ok": False, "detail": "v4l2-ctl is not installed"}

    current = sink_format(path)
    match = re.match(r"^([A-Za-z0-9]+):(\d+)x(\d+)", current or "")
    if not match:
        return {"ok": False, "detail": "the loopback has no negotiated format"}
    pixel_format = match.group(1)
    width, height = int(match.group(2)), int(match.group(3))

    handle, raw_path = tempfile.mkstemp(prefix="android-frame-", suffix=".raw")
    os.close(handle)
    try:
        # --stream-count=1 makes the reader stop after one frame instead
        # of waiting for more.  Without it the command blocks until the
        # timeout, which reads as a failure even when the frame arrived.
        proc = subprocess.run(
            [v4l2, "-d", path, "--stream-mmap", "--stream-count=1",
             "--stream-to=" + raw_path],
            capture_output=True, text=True, timeout=timeout)
        try:
            with open(raw_path, "rb") as raw_file:
                raw = raw_file.read()
        except OSError as exc:
            return {"ok": False, "detail": f"the frame could not be read: {exc}"}
    except subprocess.TimeoutExpired:
        return {"ok": False,
                "detail": f"no frame arrived within {timeout:g}s"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "detail": str(exc)}
    finally:
        try:
            os.unlink(raw_path)
        except OSError:
            pass

    if len(raw) < width * height:
        return {"ok": False,
                "detail": f"read {len(raw)} bytes, expected at least {width * height}"}

    # The delivered frame can be shorter than the advertised geometry
    # when the phone's encoder crops to a multiple of 16.  The byte
    # count decides the real height; the luma plane is the first
    # width*height bytes either way.
    shape = _frame_shape(len(raw), pixel_format, width)
    real_height = shape["height"] if shape else height
    real_width = shape["width"] if shape else width

    luma = _luma_samples(raw, pixel_format, real_width, real_height)
    if len(luma) < 2:
        return {"ok": False, "detail": "the frame had no luma samples"}
    # Sampling keeps the measurement cheap on a 4K frame; the spread is
    # not sensitive to which pixels are sampled.
    sample = luma[::max(1, len(luma) // 20000)]
    count = len(sample)
    mean = sum(sample) / count
    variance = sum((value - mean) ** 2 for value in sample) / count
    spread = variance ** 0.5

    # A flat fill measures well under one.  A real frame, including a
    # dark room, carries sensor noise well above it.  Two is the
    # midpoint, chosen so neither side is near the line.
    blank = spread < 2.0
    geometry = (f"{real_width}x{real_height}" if (real_width, real_height)
                != (width, height) else f"{width}x{height}")
    if blank:
        detail = (f"the frame is flat ({geometry} {pixel_format}, "
                  f"mean {mean:.1f}, spread {spread:.1f}), so no picture is arriving")
    else:
        detail = (f"a picture is arriving ({geometry} {pixel_format}, "
                  f"mean {mean:.1f}, spread {spread:.1f})")
    return {
        "ok": not blank,
        "detail": detail,
        "blank": blank,
        "mean": round(mean, 1),
        "spread": round(spread, 1),
        "width": real_width,
        "height": real_height,
        "format": pixel_format,
        "bytes": len(raw),
    }


def sink_format(path: str = DEFAULT_SINK) -> str:
    """The format the loopback device is currently set to.

    The driver exposes this as a "Format:PIX_FMT:WIDTHxHEIGHT@FPS" string
    in sysfs.  An empty sysfs entry means nothing has been negotiated,
    but it also means something stronger than that: the driver returns
    an empty format when no process holds the device open, even when the
    device still has a size.  So an empty sysfs entry is not evidence
    that the device has no format, and the V4L2 API is asked directly
    through VIDIOC_G_FMT, which answers whether a writer is attached.
    """
    # The sysfs entry lives beside the device node, under the video4linux
    # tree, so the node name is derived from the path.
    name = os.path.basename(path.rstrip("/"))
    sysfs = os.path.join("/sys/devices/virtual/video4linux", name, "format")
    try:
        with open(sysfs) as handle:
            text = handle.read().strip()
    except OSError:
        text = ""
    if text:
        return text

    # The sysfs entry is empty, so ask the API.
    result = _sink_format_from_api(path)
    return result or ""


def sink_size(path: str = DEFAULT_SINK) -> str:
    """The size the loopback device is currently set to, like "1280x720".

    An empty result means the device has no negotiated size yet.
    """
    current = sink_format(path)
    if not current or ":" not in current:
        return ""
    # The format reads "YU12:1280x720@30".
    return current.split(":")[-1].split("@")[0]


def stream_size_from_argv(argv: list[str]) -> str:
    """The capture size a running stream is writing, like "1280x720".

    An empty result means the command line does not say.
    """
    for index, arg in enumerate(argv):
        if arg.startswith("--camera-size="):
            return arg.split("=", 1)[1]
        if arg == "--camera-size" and index + 1 < len(argv):
            return argv[index + 1]
    return ""


def _parse_size(size: str) -> tuple[int, int] | None:
    """"1920x1080" as (1920, 1080), or None when it is not that shape."""
    try:
        w, h = (int(part) for part in size.split("x"))
    except (ValueError, AttributeError):
        return None
    return (w, h) if w > 0 and h > 0 else None


def nearest_aligned_size(wanted: str, available: list[str]) -> str:
    """The supported size closest to `wanted` that survives the encoder.

    The phone's encoder crops every frame to a multiple of 16, so a
    requested 1920x1080 is delivered as 1920x1072 while the loopback
    keeps advertising 1920x1080.  Readers that check a frame's byte
    count against the advertised size -- ffmpeg's v4l2 demuxer and
    anything built on it, which is most browsers -- then see no
    picture at all.  The only safe sizes are the ones where both
    dimensions are already multiples of 16.

    When `wanted` is itself aligned, or nothing in `available` parses,
    `wanted` comes back unchanged and the caller's usual checks apply.
    Otherwise the aligned supported size nearest in pixel count wins,
    because that is the request closest to what was asked for.
    """
    dims = _parse_size(wanted)
    if dims is None or (dims[0] % 16 == 0 and dims[1] % 16 == 0):
        return wanted
    wanted_area = dims[0] * dims[1]
    best = ""
    best_score = 0.0
    for candidate in available:
        cdims = _parse_size(candidate)
        if cdims is None:
            continue
        if cdims[0] % 16 or cdims[1] % 16:
            continue
        # Log-ratio distance: symmetric, so a size half the requested
        # area and one twice it score the same, and a 4K candidate does
        # not win just for being big.
        score = abs(_math.log((cdims[0] * cdims[1]) / wanted_area))
        if not best or score < best_score:
            best, best_score = candidate, score
    return best or wanted


def workable_size(path: str, wanted: str,
                  available: list[str] | None = None) -> dict:
    """The size the stream should use so a reader gets whole frames.

    A reader and the writer have to agree on the frame size.  If they
    do not, the reader expects a frame of one size and gets one of
    another, so no frame ever completes and the read only ends when it
    times out.  This was measured: a writer at 1280x720 into a device
    set to 8192x8192 produced no frame at all, while the same writer at
    8192x8192 produced a full image.

    The size the device will hand a reader decides this, because a
    mismatch there means no frame.

    The device's size can be changed through the V4L2 API without root,
    so a device that is set to a size the phone cannot produce is not a
    dead end: the device is moved to the size that will work.  The wanted
    size has to be one the phone can produce, because the phone is what
    produces the frames.

    The result says which size to use and why.
    """
    current = sink_size(path)

    # The device is already at the wanted size.  Nothing to do.
    if current == wanted:
        return {"ok": True, "size": wanted,
                "reason": f"the device is already at {wanted}",
                "pinned": True}

    if current:
        if available is not None:
            if wanted in available:
                # The device can be moved (pin_sink_format does it
                # before the stream starts), so the requested size
                # wins over whatever the last stream left behind.
                return {"ok": True, "size": wanted,
                        "reason": f"the device is set to {current}, so it "
                                  f"is moved to {wanted}",
                        "pinned": False}
            if current in available:
                # The wanted size cannot be produced but the current
                # one can, so the stream keeps what already works.
                return {"ok": True, "size": current,
                        "reason": f"the device is set to {current} and a "
                                  f"reader will be told that size, so the "
                                  f"stream uses it",
                        "pinned": False}
        # The phone did not report its sizes, so neither size can be
        # verified.  The device's current size is kept: it is the size a
        # reader will be told, and the phone produced it before.
        return {"ok": True, "size": current,
                "reason": f"the device is set to {current} and a reader "
                f"will be told that size, so the stream uses it",
                "pinned": False}

    # The device has no size yet, so the wanted size is the one that
    # will be negotiated.
    return {"ok": True, "size": wanted,
            "reason": "the device has no size yet", "pinned": False}


def _v4l2_ioctl_numbers() -> tuple[int, int, int]:
    """The ioctl numbers and the struct size for VIDIOC_G_FMT and S_FMT.

    These come from linux/videodev2.h.  VIDIOC_G_FMT is
    _IOWR('V', 4, struct v4l2_format) and VIDIOC_S_FMT is
    _IOWR('V', 5, struct v4l2_format), which is 208 bytes on a 64-bit
    kernel.
    """
    return 0xC0D05604, 0xC0D05605, 208


# The fourcc values, which are the only pixel formats a camera stream
# can write.  They come from linux/videodev2.h.
FOURCC_NAMES = {
    0x32315559: "YU12",  # V4L2_PIX_FMT_YUV420
    0x56595559: "YUYV",  # V4L2_PIX_FMT_YUYV
    0x00000000: "",
}

# struct v4l2_pix_format: width, height, pixelformat, field, bytesperline,
#                         sizeimage, colorspace, priv, flags
PIX = "=IIIIIIIII"


def _sink_format_from_api(path: str = DEFAULT_SINK) -> str:
    """Read the device's format through the V4L2 API.

    Returns "PIX_FMT:WIDTHxHEIGHT" or an empty string.  The frame rate
    is not part of what VIDIOC_G_FMT returns, so it is left out.
    """
    get_fmt, set_fmt, fmt_size = _v4l2_ioctl_numbers()
    union_offset, _ = _v4l2_format_offsets()
    buf_type = 2  # V4L2_BUF_TYPE_VIDEO_OUTPUT
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return ""
    try:
        buf = bytearray(fmt_size)
        struct.pack_into("=I", buf, 0, buf_type)
        fcntl.ioctl(fd, get_fmt, buf)
        width, height, pixfmt, field, bpl, sizeimage, cspace, priv, flags = \
            struct.unpack_from(PIX, buf, union_offset)
    except OSError:
        return ""
    finally:
        os.close(fd)

    name = FOURCC_NAMES.get(pixfmt)
    if name is None or not width or not height:
        return ""
    return f"{name}:{width}x{height}"


def _v4l2_format_offsets() -> tuple[int, int]:
    """The offset of the pix_format union and of the pixelformat field.

    struct v4l2_format is a __u32 type followed by a union whose first
    member is struct v4l2_pix_format, which starts with width and height.
    So the union sits at offset 8, and within it width is at 0, height at
    4 and pixelformat at 8.
    """
    return 8, 8


def sink_keep_format(path: str = DEFAULT_SINK) -> dict:
    """Read the keep_format control, which locks the device's frame size.

    keep_format is a v4l2loopback control.  When it is on, the driver
    refuses every format change, so the device keeps whatever size it was
    created with no matter what a producer asks for.  It is off by
    default but it is one of the things a host can turn on, and when it
    is on the frame size cannot be negotiated at all.
    """
    if not shutil.which("v4l2-ctl"):
        return {"ok": False, "detail": "v4l2-ctl is not installed"}
    try:
        proc = subprocess.run(
            ["v4l2-ctl", "-d", path, "--all"],
            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "detail": f"could not run v4l2-ctl: {exc}"}
    match = re.search(r"keep_format.*?value=(\d)", proc.stdout)
    if not match:
        return {"ok": True, "detail": "", "value": None}
    return {"ok": True, "detail": "", "value": int(match.group(1))}


def set_sink_keep_format(path: str = DEFAULT_SINK, on: bool = True) -> dict:
    """Turn the keep_format control on or off.

    keep_format is a v4l2loopback control.  When it is on, the driver
    keeps the frame buffers when the last writer closes the device, so
    the last frame stays readable.  That is what makes
    "android webcam capture --allow-stale" able to read the frame that
    was there before the stream stopped.  When it is off, the driver
    frees the buffers as soon as the last writer leaves, and a read
    after the stream stopped fails.

    It also locks the frame size, so it has to be turned off before the
    size can be changed.
    """
    if not shutil.which("v4l2-ctl"):
        return {"ok": False, "detail": "v4l2-ctl is not installed"}
    value = 1 if on else 0
    try:
        proc = subprocess.run(
            ["v4l2-ctl", "-d", path, f"--set-ctrl=keep_format={value}"],
            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "detail": f"could not run v4l2-ctl: {exc}"}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {"ok": False, "detail": detail[:300] or "v4l2-ctl failed"}
    after = sink_keep_format(path)
    if after.get("value") == value:
        return {"ok": True,
                "detail": f"keep_format turned {'on' if on else 'off'}"}
    return {"ok": False,
            "detail": f"keep_format is still {after.get('value')}"}


def clear_sink_keep_format(path: str = DEFAULT_SINK) -> dict:
    """Turn the keep_format control off so the frame size can be negotiated.

    This is a normal V4L2 control, so the owner of the device node can
    set it without root.  It has to be off before the size can change,
    because the driver refuses a format change while it is on.
    """
    if not shutil.which("v4l2-ctl"):
        return {"ok": False, "detail": "v4l2-ctl is not installed"}
    current = sink_keep_format(path)
    if not current.get("ok"):
        return current
    if current.get("value") in (None, 0):
        return {"ok": True, "detail": "keep_format was already off"}

    try:
        proc = subprocess.run(
            ["v4l2-ctl", "-d", path, "--set-ctrl=keep_format=0"],
            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "detail": f"could not run v4l2-ctl: {exc}"}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {"ok": False, "detail": detail[:300] or "v4l2-ctl failed"}

    after = sink_keep_format(path)
    if after.get("value") == 0:
        return {"ok": True, "detail": "keep_format turned off"}
    return {"ok": False,
            "detail": "keep_format is still on, so the size cannot change"}


def set_sink_format(path: str = DEFAULT_SINK, size: str = DEFAULT_SIZE,
                    pixel_format: str = "YU12") -> dict:
    """Ask the loopback device for a frame size, without root.

    The sysfs format file is root-only, and in v4l2loopback 0.15.4 it
    only accepts an fps change anyway: attr_store_format() parses
    "@num/den" and returns -EINVAL for anything else.  So the documented
    way to set the size, "v4l2loopback-ctl set-caps", cannot change the
    size at all.  It exits 0 and leaves the device alone.

    The size can still be changed without root.  A producer opens the
    device as an output and negotiates the format with VIDIOC_S_FMT, and
    vidioc_s_fmt_vid() accepts a new format as long as the opener has no
    buffers allocated yet.  The driver clamps the request to the module's
    min and max bounds, so any size inside them is legal.

    keep_format has to be off first, or the driver refuses the change.
    """
    if "x" not in size:
        return {"ok": False, "detail": f"bad size {size!r}"}
    width, _, height = size.partition("x")
    try:
        width = int(width)
        height = int(height)
    except ValueError:
        return {"ok": False, "detail": f"bad size {size!r}"}

    unlock = clear_sink_keep_format(path)
    if not unlock.get("ok"):
        return {"ok": False,
                "detail": f"the frame size is locked: {unlock.get('detail', '')}"}

    fourcc = {"YU12": 0x32315559, "YUYV": 0x56525559}.get(pixel_format)
    if fourcc is None:
        return {"ok": False, "detail": f"unsupported pixel format {pixel_format!r}"}

    get_fmt, set_fmt, fmt_size = _v4l2_ioctl_numbers()
    union_offset, pixfmt_offset = _v4l2_format_offsets()
    buf_type = 2  # V4L2_BUF_TYPE_VIDEO_OUTPUT

    try:
        fd = os.open(path, os.O_RDWR)
    except OSError as exc:
        return {"ok": False, "detail": f"could not open {path}: {exc}"}
    try:
        buf = bytearray(fmt_size)
        struct.pack_into("=I", buf, 0, buf_type)
        struct.pack_into("=IIIIIIIII", buf, union_offset,
                         width, height, fourcc, 0, 0, 0, 0, 0, 0)
        fcntl.ioctl(fd, set_fmt, buf)
        got_w, got_h = struct.unpack_from("=II", buf, union_offset)
        got_pixfmt = struct.unpack_from("=I", buf, union_offset + pixfmt_offset)[0]
    except OSError as exc:
        return {"ok": False,
                "detail": f"the device refused {size}: {exc.strerror or exc}"}
    finally:
        os.close(fd)

    if got_w != width or got_h != height:
        return {"ok": False,
                "detail": f"the device gave {got_w}x{got_h} instead of {size}"}
    if got_pixfmt != fourcc:
        return {"ok": False,
                "detail": f"the device gave pixel format {got_pixfmt:#x}"}
    return {"ok": True, "detail": f"{pixel_format}:{got_w}x{got_h}"}


def restore_sink_format(path: str = DEFAULT_SINK,
                        pixel_format: str = "YU12") -> dict:
    """Give the loopback device a format again, without root.

    The device loses its format when the last writer closes it, so a read
    after the stream stopped fails with VIDIOC_STREAMON returning an
    input/output error.  The size it had is remembered in the cache, and
    the format can be set again through the V4L2 API.

    The size is taken from what the device last reported, because that is
    the size the stored frame is in.
    """
    current = sink_format(path)
    if not current:
        # Nothing is known about the size, so the default is used.
        return set_sink_format(path, DEFAULT_SIZE, pixel_format)
    try:
        _, size = current.split(":", 1)
        size = size.split("@", 1)[0]
    except ValueError:
        return set_sink_format(path, DEFAULT_SIZE, pixel_format)
    if "x" not in size:
        return set_sink_format(path, DEFAULT_SIZE, pixel_format)
    return set_sink_format(path, size, pixel_format)


def pin_sink_format(path: str = DEFAULT_SINK, size: str = DEFAULT_SIZE,
                    pixel_format: str = "YU12") -> dict:
    """Pin the loopback device to one format.

    This matters more than it looks.  A v4l2loopback device with no
    negotiated format advertises a capture format, but a reader that
    tries to stream from it fails with VIDIOC_STREAMON returning an
    input/output error.  Pinning the format first is what makes the
    capture side work.

    The size is set through the V4L2 API, which needs no root.  The
    sysfs file that used to be the way to do this is root-only, and in
    v4l2loopback 0.15.4 it only accepts an fps change, so writing a size
    to it fails.
    """
    if "x" not in size:
        return {"ok": False, "detail": f"bad size {size!r}"}

    current = sink_format(path)
    wanted = f"{pixel_format}:{size}"
    if current.startswith(wanted):
        return {"ok": True, "detail": current, "already": True}

    result = set_sink_format(path, size, pixel_format)
    if not result.get("ok"):
        return result
    return {"ok": True, "detail": result.get("detail", wanted),
            "already": False}


def signal_state(path: str = DEFAULT_SINK) -> dict:
    """The full picture of whether the webcam is actually producing frames.

    Three things have to be true for a conferencing app to see a picture:
    a stream is running, the loopback device has a writer, and a frame
    with actual content can be read out of it.  Each one can fail on its
    own, so they are reported separately rather than as a single yes or
    no.

    The second and third are different questions, which is the bug this
    used to have.  "The loopback has a writer" is a process fact.  "The
    frame has a picture in it" is a content fact.  A phone whose camera
    HAL released the camera keeps its writer and writes flat black
    frames, so only the content check catches it.
    """
    streams = running_webcam()
    device = sink_device(path)
    report = {
        "streaming": bool(streams),
        "pids": [s["pid"] for s in streams],
        "sink": device,
        "signal": False,
        "signal_detail": "",
        "frame": False,
        "frame_detail": "",
    }

    if not device:
        report["signal_detail"] = "no v4l2loopback device"
        report["frame_detail"] = "no v4l2loopback device"
        return report

    signal = sink_has_signal(device)
    report["signal"] = signal["ok"]
    report["signal_detail"] = signal["detail"]

    # Reading a frame costs a device open and a megabyte of I/O, so it is
    # only done when a writer is attached: with no writer the answer is
    # known and the read would only confirm the flat fill.
    if signal["ok"]:
        frame = sink_frame_stats(device)
    else:
        frame = {"ok": False,
                 "detail": "nothing is writing frames into the loopback"}
    report["frame"] = frame["ok"]
    report["frame_detail"] = frame["detail"]
    for key in ("blank", "mean", "spread", "format", "bytes"):
        if key in frame:
            report[f"frame_{key}"] = frame[key]
    return report


def capture_frame(path: str, output: str, timeout: float = 15.0) -> dict:
    """Grab one frame from the loopback device into an image file.

    The frame is read with v4l2-ctl rather than ffmpeg's v4l2 demuxer
    because the demuxer drops any buffer whose byte count does not
    match the advertised format exactly.  The phone's encoder crops
    frames to a multiple of 16 -- a requested 1920x1080 arrives as
    1920x1072 -- while the loopback keeps advertising 1920x1080, so
    ffmpeg sees a steady stream of "wrong size" buffers and produces
    nothing.  v4l2-ctl hands over whatever arrived, and the real
    geometry is derived from the byte count.

    The result carries the frame's brightness, because a black frame is
    the failure this device has: the back camera produces a perfectly
    valid 1280x720 H264 frame that is entirely black, so every check
    that counts bytes or reads the format says the stream works.  A
    number the user can compare against is the only thing that tells
    them the picture is not there.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return {"ok": False, "detail": "ffmpeg is not installed"}

    raw_path = None
    try:
        current = sink_format(path)
        match = re.match(r"^([A-Za-z0-9]+):(\d+)x(\d+)", current or "")
        v4l2 = shutil.which("v4l2-ctl")
        shape = None
        if match and v4l2:
            pixel_format = match.group(1)
            width = int(match.group(2))
            handle, raw_path = tempfile.mkstemp(prefix="android-capture-",
                                                suffix=".raw")
            os.close(handle)
            try:
                subprocess.run(
                    [v4l2, "-d", path, "--stream-mmap", "--stream-count=1",
                     "--stream-to=" + raw_path],
                    capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
            try:
                with open(raw_path, "rb") as raw_file:
                    raw = raw_file.read()
            except OSError:
                raw = b""
            if raw:
                shape = _frame_shape(len(raw), pixel_format, width)
                if shape is not None:
                    frame = raw
                    if shape["swap_chroma"]:
                        # YV12 stores V before U; ffmpeg's yuv420p wants
                        # U before V.  The chroma planes are the last
                        # two quarters of the frame, each width*height/4.
                        w, h = shape["width"], shape["height"]
                        plane = w * h // 4
                        y_end = w * h
                        frame = (raw[:y_end]
                                 + raw[y_end + plane:y_end + 2 * plane]
                                 + raw[y_end:y_end + plane])
                    with open(raw_path, "wb") as raw_file:
                        raw_file.write(frame)
                    proc = subprocess.run(
                        [ffmpeg, "-hide_banner", "-loglevel", "error",
                         "-f", "rawvideo", "-pix_fmt", shape["pix_fmt"],
                         "-s", f"{shape['width']}x{shape['height']}",
                         "-i", raw_path, "-frames:v", "1", "-y", output],
                        capture_output=True, text=True, timeout=timeout)
                    if proc.returncode == 0 and os.path.exists(output):
                        return _capture_result(output, shape)
        # The v4l2-ctl path could not produce a file (no v4l2-ctl, an
        # unknown pixel format, or a geometry that did not parse).  The
        # direct ffmpeg read is the fallback for devices whose delivered
        # frames match the advertised format.
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "v4l2",
                 "-i", path, "-frames:v", "1", "-y", output],
                capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            # The frame may well have been written before the reader hung.
            if os.path.exists(output) and os.path.getsize(output) > 0:
                return {"ok": True, "detail": output,
                        "bytes": os.path.getsize(output), "timed_out": True}
            return {"ok": False, "detail": f"timed out after {timeout}s"}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "detail": str(exc)}
        if proc.returncode != 0 or not os.path.exists(output):
            return {"ok": False, "detail": (proc.stderr or "ffmpeg failed").strip()[:300]}
        return _capture_result(output, shape)
    finally:
        if raw_path:
            try:
                os.unlink(raw_path)
            except OSError:
                pass


def _capture_result(output: str, shape: dict | None) -> dict:
    result = {"ok": True, "detail": output,
              "bytes": os.path.getsize(output)}
    if shape is not None:
        result["width"] = shape["width"]
        result["height"] = shape["height"]
    brightness = frame_brightness(output)
    if brightness is not None:
        result["brightness"] = brightness
        result["mean"] = brightness.get("mean")
    return result


def frame_brightness(output: str, timeout: float = 20.0) -> dict | None:
    """Measure a frame's brightness with ffmpeg's signalstats filter.

    The mean luminance is the number that separates a real picture from
    a black one.  ffmpeg prints the per-frame average in its metadata
    log, so the measurement is one command rather than a decode in
    Python.

    A measurement that cannot be made is not a failure: the capture
    itself succeeded, and the number is only extra detail.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not os.path.exists(output):
        return None
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "info", "-i", output,
             "-vf", "signalstats,metadata=print", "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None

    # The metadata filter prints each frame's statistics as
    # "lavfi.signalstats.YAVG=..." on stderr.  The file is read as an
    # image rather than as a video device, because it is an image by
    # this point and asking ffmpeg to open a PNG as a V4L2 device fails.
    def value(name):
        match = re.search(rf"signalstats\.{name}=([0-9.]+)", proc.stderr)
        return float(match.group(1)) if match else None

    mean = value("YAVG")
    if mean is None:
        return None
    return {
        "mean": round(mean, 1),
        "min": value("YMIN"),
        "max": value("YMAX"),
        # The difference between the darkest and the brightest part of the
        # frame.  A black frame has almost none of it, which is what
        # separates "the picture is dark" from "there is no picture".
        "range": round(value("YMAX") - value("YMIN"), 1)
        if value("YMAX") is not None and value("YMIN") is not None else None,
        "saturation": value("SATAVG"),
        # The thresholds are measured, not guessed.  On this device the
        # front camera in a lit room gives mean 112.4 and range 214, and
        # the back camera gives a valid-looking but entirely black frame
        # with mean 17.7 and range 15.  So a frame whose range is under
        # about a fifth of that has no picture in it, whatever its mean.
        #
        # The mean alone is not enough: the black frame's mean of 17.7
        # is well inside the range a dim room would give.
        #
        # A flat frame that is not black is a different thing: a solid
        # white frame has a range of 0 too, and it is not a failure.  So
        # the range only decides it when the frame is also dark.
        "black": (mean < 30.0 and value("YMAX") is not None
                  and value("YMIN") is not None
                  and (value("YMAX") - value("YMIN")) < 40.0),
    }


def to_json(value) -> str:
    return json.dumps(value, indent=2, sort_keys=True)


if __name__ == "__main__":
    print(to_json(check_host()))
