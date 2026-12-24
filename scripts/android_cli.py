#!/usr/bin/env python3
"""android - one CLI for the whole phone.

Everything this skill can do to an Android device lives behind one command:

    android status              what is reachable right now
    android discover            find devices on the network
    android connect             connect and authorize
    android pair                pair a TLS wireless-debugging device
    android mirror              mirror the screen (scrcpy)
    android webcam              turn the camera into a host webcam
    android webcam list         what cameras the phone has
    android webcam stop         stop the webcam stream
    android camera ...          the webcam subcommands, also under 'camera'
    android shell               run a command on the phone
    android push / pull         move files
    android doctor              diagnose the whole setup
    android watch               keep the device connected (the service)

The command names are deliberately short and stable so they can be scripted.
Every subcommand accepts --json so it can be driven from another tool.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import adb_connect  # noqa: E402
import adb_discover  # noqa: E402
import adb_pair  # noqa: E402
import android_camera  # noqa: E402

STATE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
    "android-scrcpy-control")


class CliError(RuntimeError):
    """A failure with a message meant for the person at the terminal."""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def emit(value, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True, default=str))
    else:
        print(value)


def log(message: str) -> None:
    print(f"[android] {message}", file=sys.stderr)


def current_serial(explicit: str | None = None) -> str | None:
    """The serial to act on.

    An explicit --serial wins.  Otherwise an already-authorized adb device is
    used.  Otherwise the last device this skill talked to is tried.
    """
    if explicit:
        return explicit
    device = adb_connect.authorized_device()
    if device:
        return device.get("serial")
    remembered = _last_known_serial()
    if remembered:
        return remembered
    return None


def _last_known_serial() -> str | None:
    path = os.path.join(STATE_DIR, "last-known.json")
    try:
        with open(path) as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return None
    last = state.get("_last")
    if isinstance(last, dict) and last.get("key"):
        return last["key"]
    return None


def require_serial(explicit: str | None, action: str) -> str:
    serial = current_serial(explicit)
    if not serial:
        raise CliError(
            f"no device available for {action}.\n"
            f"On the phone: Developer options -> Wireless debugging -> ON.\n"
            f"Then run 'android discover --network' and 'android connect'.")
    return serial


def webcam_serial(explicit: str | None) -> str:
    """The serial to stream the camera from, with endpoint refresh.

    The phone's wireless-debugging endpoint changes whenever its IP lease
    or randomized port changes, so the remembered serial is stale by
    default.  An authorized device is used as-is; otherwise discovery runs
    once so a phone that moved is found instead of every adb call failing
    on the old address.  ANDROID_HOST, when set, narrows the sweep the
    same way it does for 'android connect'.
    """
    if explicit:
        return explicit
    device = adb_connect.authorized_device()
    if device:
        return device.get("serial")
    pinned = os.environ.get("ANDROID_HOST")
    serial, _detail = adb_connect.discover_and_connect(
        hosts=[pinned] if pinned else None)
    if serial:
        log(f"connected to the phone at {serial}")
        return serial
    raise CliError(
        "the phone is not reachable over adb. On the phone: Developer "
        "options -> Wireless debugging -> ON, then try again (or run "
        "'android discover' and 'android connect').")


def load_webcam_settings(path: str | None) -> dict:
    """Read the webcam settings file, or nothing if there is no usable one.

    A missing file is not an error: the settings are optional, and a first
    run has none.  A file that cannot be parsed is also not an error, but
    it is worth saying so, because a typo in the file would otherwise look
    like the setting was ignored.
    """
    if not path:
        return {}
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        log(f"ignoring the settings file {path}: {error}")
        return {}
    if not isinstance(data, dict):
        log(f"ignoring the settings file {path}: it is not a JSON object")
        return {}
    return data


def apply_webcam_settings(args, settings: dict) -> None:
    """Apply the values from a settings file onto the parsed arguments.

    Only the keys the file actually carries are applied, so a file with
    just the facing set does not reset the size to its default.  A value
    that is not usable is ignored rather than fatal, because the command
    line's own checks are the authority on what the phone can do.
    """
    facing = settings.get("facing")
    if facing in ("front", "back", "external"):
        args.facing = facing

    size = settings.get("size")
    if isinstance(size, str) and "x" in size:
        args.size = size

    fps = settings.get("fps")
    if isinstance(fps, (int, float)) and not isinstance(fps, bool):
        args.fps = int(fps)
    elif isinstance(fps, str) and fps.isdigit():
        args.fps = int(fps)

    bit_rate = settings.get("bitRate") or settings.get("bit_rate")
    if isinstance(bit_rate, str) and bit_rate:
        args.bit_rate = bit_rate

    # The two flags are booleans, so a file that says false has to turn
    # them off.  Only a real boolean is honoured: a string "false" is
    # truthy in Python and would switch the torch on by accident.
    torch = settings.get("torch")
    if isinstance(torch, bool):
        args.torch = torch

    audio = settings.get("audio")
    if isinstance(audio, bool):
        args.with_audio = audio


def camera_in_use_fallback(args, serial, sink, cameras, available_sizes,
                          argv, config):
    """Try the other camera when the stream died because this one was busy.

    Returns the new argv, or None when there is nothing to try.

    The phone refuses a camera that another app is holding, and the stream
    dies with "higher-priority client using camera".  On this device the
    face-unlock app takes the front camera in bursts, so a stream that
    worked a minute ago can be refused the next time.  Using the other
    side turns a dead webcam into a working one, which is what the user
    asked for.

    The switch is never silent.  The new facing is returned so the caller
    can report it, and it is written into the settings file by the
    surface that owns it.
    """
    if not getattr(args, "fallback_camera", True):
        return None

    other = "back" if args.facing == "front" else "front"
    if other == args.facing:
        return None

    # The camera is checked first, so a failure that had nothing to do
    # with the camera is not retried.  The log is what says which.
    log_path = os.path.join(
        os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")),
        "android-scrcpy-control", "webcam.log")
    busy = False
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            recent = handle.read()[-8000:]
        busy = ("CAMERA_IN_USE" in recent
                or "Higher-priority client using camera" in recent)
    except OSError:
        # With no log to read, the camera is checked directly.
        busy = True

    if not busy:
        free = android_camera.camera_facing_free(serial, args.facing, cameras)
        busy = not free.get("free")

    if not busy:
        return None

    log(f"the {args.facing} camera was taken by another app on the phone, "
        f"using the {other} camera instead")

    # The size and the rate have to be valid for the camera that will
    # actually be used, not only for the one that was asked for.
    if cameras is not None:
        size_check = android_camera.check_camera_size(serial, args.size, cameras)
        if not size_check["ok"]:
            return None
        fps_check = android_camera.check_camera_fps(serial, args.fps, cameras)
        if not fps_check["ok"]:
            return None

    args.facing = other
    config = android_camera.WebcamConfig(
        facing=other,
        camera_id=args.camera_id,
        size=args.size,
        fps=args.fps,
        torch=args.torch,
        sink=sink,
        buffer_ms=args.buffer,
        bit_rate=args.bit_rate,
        preview=args.preview,
        with_audio=args.with_audio,
        extra=list(args.extra or []),
    )
    return android_camera.build_argv(serial, config)


def ensure_display() -> None:
    """scrcpy needs a display. Recover the session variables if missing."""
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
        return
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    os.environ["XDG_RUNTIME_DIR"] = runtime
    try:
        result = subprocess.run(["systemctl", "--user", "show-environment"],
                                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        result = None
    if result:
        for line in result.stdout.splitlines():
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key in ("WAYLAND_DISPLAY", "DISPLAY") and value:
                os.environ[key] = value
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
        return
    try:
        for name in sorted(os.listdir(runtime)):
            if name.startswith("wayland-"):
                os.environ["WAYLAND_DISPLAY"] = name
                return
    except OSError:
        pass
    raise CliError(
        "no Wayland or X11 display found, so a window cannot be opened. "
        "Run this from the desktop session, not a bare ssh shell.")


# --------------------------------------------------------------------------
# subcommands
# --------------------------------------------------------------------------

def cmd_status(args) -> int:
    devices = adb_connect.device_states()
    authorized = adb_connect.authorized_device()
    report = {
        "adb_devices": devices,
        "authorized": authorized,
        "last_known": _last_known_serial(),
        "webcam_streams": android_camera.running_webcam(),
        "host_camera": android_camera.check_host(),
    }
    if args.json:
        emit(report, True)
        return 0

    print("Devices")
    if devices:
        for serial, state in sorted(devices.items()):
            mark = "*" if state == "device" else " "
            print(f"  {mark} {serial}  [{state}]")
    else:
        print("  (none connected)")

    print()
    print("Webcam")
    streams = report["webcam_streams"]
    if streams:
        for stream in streams:
            print(f"  running  pid {stream['pid']}")
    else:
        print("  not streaming")
    host = report["host_camera"]
    print(f"  sink     {host.get('sink') or '(none)'} "
          f"{host.get('sink_label') or ''}".rstrip())
    print(f"  scrcpy   {host.get('scrcpy_version') or '(missing)'} "
          f"camera={'yes' if host.get('camera_supported') else 'no'}")
    for problem in host.get("problems", []):
        print(f"  ! {problem}")
    return 0


def cmd_discover(args) -> int:
    hosts = [args.host] if args.host else None
    candidates = adb_discover.discover(hosts=hosts, scan=args.scan,
                                       mdns=not args.no_mdns)

    # The network sweep is the fallback for the case mDNS cannot cover:
    # the phone moved to a new IP, or its mDNS responder is unreachable.
    if args.network:
        def progress(message: str) -> None:
            log(message)

        for probe in adb_discover.scan_network(prefilter=not args.full,
                                              progress=progress):
            entry = probe.as_dict()
            entry.setdefault("source", "network-scan")
            candidates.append(entry)

    classified = adb_discover.classify(candidates)
    # A remembered endpoint that is not answering is not a discovery.  The
    # exit code has to say whether something is actually live, or a script
    # would treat a stale cache as a successful discovery.
    live = [entry for entry in classified
            if entry.get("reachable") and entry.get("mode") != "none"]

    if args.json:
        emit(classified, True)
        return 0 if live else 1

    if not live:
        if classified:
            print(f"{len(classified)} remembered endpoint(s), none of them "
                  "answering right now.")
        else:
            print("No adb endpoints found.")
        print("Turn on Wireless debugging on the phone and run "
              "'android discover --network' again.")
        return 1
    for entry in classified:
        state = entry.get("mode", "none")
        reachable = "yes" if entry.get("reachable") else "no"
        print(f"  {entry['key']:<24} {state:<6} reachable={reachable} "
              f"source={entry.get('source', '')}")
    return 0


def cmd_connect(args) -> int:
    hosts = [args.host] if args.host else None
    serial, detail = adb_connect.discover_and_connect(
        hosts=hosts,
        auth_timeout=args.auth_timeout,
    )
    result = dict(detail)
    result["ok"] = bool(serial)
    result["serial"] = serial
    if args.json:
        emit(result, True)
    else:
        if serial:
            print(f"connected: {serial}")
        else:
            errors = result.get("errors") or []
            reason = errors[-1] if errors else "no endpoint found"
            print(f"failed: {reason}")
    return 0 if serial else 1


def cmd_pair(args) -> int:
    if args.code:
        code = args.code
    else:
        code = adb_pair.prompt_code()
        if not code:
            raise CliError("no pairing code given")
    candidates = adb_pair.pairing_candidates(args.host)
    if not candidates:
        raise CliError(
            "no pairing service found. On the phone open "
            "Developer options -> Wireless debugging -> Pair device with "
            "pairing code, then run 'android pair' again.")
    # The pairing port and the connect port are different services on
    # different ports, and the phone only shows the pairing one on the
    # "Pair device with pairing code" screen.  Pairing against the
    # connect port fails with a protocol fault every time, so a candidate
    # that is really the pairing service is preferred.
    pairing = [c for c in candidates if c.get("service") == "tls-pairing"]
    target = pairing[0] if pairing else candidates[0]
    ok, message = adb_pair.pair(target["host"], target["port"], code)
    if args.json:
        # The pairing candidates carry host and port, not a combined key.
        endpoint = f"{target['host']}:{target['port']}"
        emit({"ok": ok, "message": message, "target": endpoint}, True)
    else:
        print(message)
    return 0 if ok else 1


def cmd_mirror(args) -> int:
    serial = require_serial(args.serial, "mirroring")
    ensure_display()
    argv = ["scrcpy", "-s", serial, "--turn-screen-off", "--stay-awake",
            "--show-touches"]
    if args.no_audio:
        argv.append("--no-audio")
    if args.max_size:
        argv.append(f"--max-size={args.max_size}")
    argv.extend(args.extra or [])

    if args.dry_run:
        emit(" ".join(argv), False)
        return 0
    log(f"mirroring {serial}")
    return subprocess.call(argv)


def _spawn_keep_awake() -> None:
    """Start the screen keep-awake watchdog for the running stream.

    Detached and self-terminating: the script loops only while a
    `--v4l2-sink` stream exists, so it needs no lifecycle management and
    a missing script is not a reason to fail a start that already
    succeeded.
    """
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "android-keep-awake")
    if not os.path.exists(script):
        return
    try:
        subprocess.Popen([script], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        pass


def cmd_webcam(args) -> int:
    action = args.action

    if action == "stop":
        stopped = android_camera.stop_webcam()
        # The screen timeout pinned at start goes back too, on whichever
        # authorized device is there; a phone that is gone simply has
        # nothing restored, which the state file already allows for.
        device = adb_connect.authorized_device()
        if device:
            released = android_camera.release_screen_awake(device["serial"])
            if released["ok"]:
                log(f"the phone's screen timeout is back "
                    f"({released['restored']} ms)")
        if args.json:
            emit({"stopped": stopped}, True)
        else:
            print(f"stopped {stopped} webcam stream(s)")
        return 0

    if action == "status":
        report = {
            "streams": android_camera.running_webcam(),
            "host": android_camera.check_host(),
            "signal": android_camera.signal_state(args.sink),
        }
        if args.json:
            emit(report, True)
        else:
            for stream in report["streams"]:
                print(f"running  pid {stream['pid']}")
            if not report["streams"]:
                print("not streaming")
            host = report["host"]
            print(f"sink     {host.get('sink') or '(none)'} "
                  f"{host.get('sink_label') or ''}".rstrip())
            signal = report["signal"]
            print(f"signal   {signal['signal_detail'] or 'unknown'}")
            for problem in host.get("problems", []):
                print(f"! {problem}")
        # A running stream with no signal is a failure, not a success.
        signal = report["signal"]
        return 0 if (report["streams"] and signal["signal"]) else 1

    if action == "capture":
        sink = android_camera.sink_device(args.sink)
        if not sink:
            raise CliError(f"no v4l2loopback device found (expected {args.sink})")
        output = args.output or os.path.join(
            os.environ.get("XDG_STATE_HOME",
                           os.path.expanduser("~/.local/state")),
            "android-scrcpy-control", "frame.png")
        # A bare filename has no directory part, and making an empty
        # directory name is an error.  The file goes where the caller
        # asked for it.
        directory = os.path.dirname(os.path.abspath(output))
        os.makedirs(directory, exist_ok=True)

        # A loopback device keeps the last frame it was given, so a reader
        # will happily return that stale frame and look like a success.
        # When the stream is down, that would be a lie, so it is refused
        # unless the caller says it knows the stream is elsewhere.
        streams = android_camera.running_webcam()
        if not streams and not getattr(args, "allow_stale", False):
            raise CliError(
                "no webcam stream is running, so the loopback device holds "
                "only its last frame and a capture now would be stale. "
                "Start it with 'android webcam start --background', or pass "
                "--allow-stale to read the stored frame anyway")

        result = android_camera.capture_frame(sink, output)
        if not result["ok"] and getattr(args, "allow_stale", False):
            # The loopback device loses its format when the last writer
            # closes it, so a read after the stream stopped fails with
            # VIDIOC_STREAMON returning an input/output error.  The
            # format can be set again through the V4L2 API, so the stored
            # frame can still be read.
            restored = android_camera.restore_sink_format(sink)
            if restored["ok"]:
                result = android_camera.capture_frame(sink, output)
                if result["ok"]:
                    result["restored_format"] = restored["detail"]
        if args.json:
            emit(result, True)
        else:
            if result["ok"]:
                print(f"captured {result['bytes']} bytes to {result['detail']}")
            else:
                print(f"no frame: {result['detail']}", file=sys.stderr)
        return 0 if result["ok"] else 1

    if action == "list":
        serial = require_serial(args.serial, "listing cameras")
        cameras = android_camera.list_cameras(serial)
        if args.json:
            emit(cameras, True)
        else:
            if not cameras:
                print("the phone reported no cameras")
            for camera in cameras:
                print(f"  id {camera['id']}  {camera.get('facing', '?')}  "
                      f"{', '.join(camera.get('sizes', [])[:4])}")
        # A phone that reports no cameras is a failure, the same way an
        # empty discovery is. Returning 0 would tell a caller the phone
        # has no camera, when the truth is that it did not answer.
        return 0 if cameras else 1

    if action == "sizes":
        serial = require_serial(args.serial, "listing camera sizes")
        cameras = android_camera.list_camera_sizes(serial)
        sizes = android_camera.supported_sizes(cameras)
        rates = android_camera.supported_fps(cameras)
        if args.json:
            emit({"sizes": sizes, "fps": rates, "cameras": cameras}, True)
        else:
            if not sizes:
                print("the phone reported no camera sizes")
            for size in sizes:
                print(f"  {size}")
            if rates:
                shown = ", ".join(str(rate) for rate in rates)
                print(f"  frame rates: {shown}")
        return 0 if (sizes or rates) else 1

    # action == "start"
    serial = webcam_serial(args.serial)

    # A settings file is the shared truth between the surfaces that can
    # start the stream: a bar panel that the user configures, and a service
    # that restarts it when the phone sleeps.  Two owners that each carry
    # their own copy of the settings will eventually disagree, and the
    # symptom is a stream that comes back with the wrong camera after the
    # user changed it.
    #
    # The file is read before anything else, so a value it carries
    # replaces the same value given on the command line.  That is the
    # order a user expects: the file is the remembered choice and the
    # command line is the one-off.
    settings = load_webcam_settings(getattr(args, "settings", None))
    if settings:
        apply_webcam_settings(args, settings)

    # The flag is `--no-fallback-camera`, but the code reads the positive
    # form.  argparse's `store_true` on a negated flag gives the negative,
    # so the value is flipped once here and read the right way round
    # everywhere below.
    args.fallback_camera = not getattr(args, "no_fallback_camera", False)

    sink = android_camera.sink_device(args.sink)
    if not sink:
        raise CliError(f"no v4l2loopback device found (expected {args.sink})")

    sdk = android_camera.device_android_version(serial)
    if sdk and sdk < 31:
        raise CliError(
            f"this phone runs API {sdk}, but a camera stream needs Android 12 "
            f"(API 31) or newer")

    # The phone has to be able to produce the requested size and frame
    # rate.  scrcpy passes both straight through and the server does
    # not fall back to another size, so an unsupported size is a stream
    # that starts and then dies with nothing to show for it.
    #
    # This is checked before the host, because a size the phone cannot
    # produce is wrong whichever state the host is in, and saying so
    # first gives the clearer error.
    cameras = None
    try:
        cameras = android_camera.list_camera_sizes(serial)
    except android_camera.CameraError:
        # The phone could not be asked.  That is not a reason to refuse
        # to start, so the checks are skipped.
        cameras = None

    if cameras is not None:
        size_check = android_camera.check_camera_size(serial, args.size,
                                                      cameras)
        if not size_check["ok"]:
            raise CliError(size_check["detail"])

        fps_check = android_camera.check_camera_fps(serial, args.fps, cameras)
        if not fps_check["ok"]:
            raise CliError(fps_check["detail"])

        log(f"the phone reports {len(size_check['available'])} capture "
            f"size(s) and {len(fps_check['available'])} frame rate(s)")
        if not size_check["available"]:
            # The phone answered but enumerated no cameras.  On a reachable
            # device that is a phone-side problem, not a host one: the
            # screen is asleep, the camera permission is missing, or
            # another app holds the camera.
            log("the phone reported no capture sizes; on a connected phone "
                "this usually means the camera HAL is not enumerating "
                "(screen asleep, camera permission, or another app holds "
                "the camera)")
        available_sizes = size_check["available"]
    else:
        available_sizes = None

    # Another app on the phone can hold the camera, and the phone then
    # refuses this side with "higher-priority client using camera".  On
    # this device the face-unlock app takes the front camera every so
    # often, which is enough to kill a stream that cannot then come back.
    #
    # The check happens after our own stream is stopped, because our own
    # stream is a camera client too: checking before would report our own
    # scrcpy as the thing holding the camera and fall back to the wrong
    # side every single time.
    #
    # So the wanted camera is checked before the stream starts, and the
    # other side is used when the wanted one is taken.  The user asked
    # for a working webcam, and a working webcam on the other side is
    # closer to that than no webcam at all.  What happened is said out
    # loud, so it is never a silent switch.

    # The reader and the writer have to agree on the frame size, or no
    # frame ever completes.
    #
    # Pinning the device is one way to agree, but it needs root.  It is
    # not the only way: a device that is already set to a size the phone
    # can produce is used as it is, and the stream takes that size.  So
    # the pin is only needed when the device has no size yet, or when it
    # is set to a size the phone cannot produce.
    chosen = android_camera.workable_size(sink, args.size, available_sizes)
    if not chosen["ok"]:
        raise CliError(
            f"{chosen['reason']}. The size is set through the V4L2 API "
            f"without root, but it has to be a size the phone can produce")
    stream_size = chosen["size"]
    if stream_size != args.size:
        log(f"using {stream_size} instead of {args.size}: {chosen['reason']}")
        args.size = stream_size

    # The phone's encoder crops frames to a multiple of 16, so a size
    # like 1920x1080 is delivered as 1920x1072 while the loopback keeps
    # advertising 1920x1080.  Readers that check the frame's byte count
    # against the advertised size -- ffmpeg's v4l2 demuxer and anything
    # built on it, which is what browsers use -- then see no picture at
    # all.  When the phone's sizes are known, an unaligned request is
    # moved to the nearest aligned size it really supports, so what the
    # device advertises is what arrives.
    if available_sizes is not None:
        snapped = android_camera.nearest_aligned_size(args.size,
                                                      available_sizes)
        if snapped != args.size:
            log(f"using {snapped} instead of {args.size}: {args.size} is "
                f"not a multiple of 16 in both dimensions, so the phone "
                f"would deliver a cropped frame that size-checking "
                f"readers drop")
            args.size = snapped
    else:
        # The sizes are unknown, so the request cannot be checked
        # against the phone.  The mismatch is worth saying out loud at
        # start time rather than discovered as a black webcam in a
        # call.
        try:
            req_w, req_h = (int(part) for part in args.size.split("x"))
            if req_w % 16 or req_h % 16:
                log(f"note: {args.size} is not a multiple of 16 in both "
                    f"dimensions, so the phone will deliver a cropped "
                    f"frame (e.g. 1920x1080 arrives as 1920x1072) while "
                    f"the loopback advertises {args.size}; readers that "
                    f"validate the frame size will see nothing.  A size "
                    f"like 1280x720 or 1920x1440 avoids this")
        except (ValueError, AttributeError):
            pass

    if args.dry_run:
        emit(" ".join(android_camera.build_argv(
            serial, android_camera.WebcamConfig(
                facing=args.facing, camera_id=args.camera_id,
                size=args.size, fps=args.fps, torch=args.torch, sink=sink,
                buffer_ms=args.buffer, bit_rate=args.bit_rate,
                preview=args.preview, with_audio=args.with_audio,
                extra=list(args.extra or [])))), False)
        return 0

    config = android_camera.WebcamConfig(
        facing=args.facing,
        camera_id=args.camera_id,
        size=args.size,
        fps=args.fps,
        torch=args.torch,
        sink=sink,
        buffer_ms=args.buffer,
        bit_rate=args.bit_rate,
        preview=args.preview,
        with_audio=args.with_audio,
        extra=list(args.extra or []),
    )
    argv = android_camera.build_argv(serial, config)

    if not args.keep_existing:
        android_camera.stop_webcam()

    # The camera is checked for use once our own stream has let go of it.
    # See the note above: our own stream is a camera client, so checking
    # earlier would blame ourselves.
    #
    # The check is a hint, not a guarantee.  On this device the face-unlock
    # app takes the front camera in bursts, and it can take it in the
    # moment between this check and the stream opening.  So the check
    # saves a doomed attempt when it can, and the retry below catches the
    # case it cannot.
    if getattr(args, "fallback_camera", True):
        free = android_camera.camera_facing_free(serial, args.facing, cameras)
        if not free.get("free"):
            other = "back" if args.facing == "front" else "front"
            if other != args.facing:
                log(f"the {args.facing} camera is in use ({free.get('detail')}), "
                    f"using the {other} camera instead")
                args.facing = other
                if cameras is not None:
                    size_check = android_camera.check_camera_size(
                        serial, args.size, cameras)
                    if not size_check["ok"]:
                        raise CliError(size_check["detail"])
                    fps_check = android_camera.check_camera_fps(
                        serial, args.fps, cameras)
                    if not fps_check["ok"]:
                        raise CliError(fps_check["detail"])
                    available_sizes = size_check["available"]
                # The argv was built with the old facing, so it is built
                # again with the new one.
                config = android_camera.WebcamConfig(
                    facing=args.facing,
                    camera_id=args.camera_id,
                    size=args.size,
                    fps=args.fps,
                    torch=args.torch,
                    sink=sink,
                    buffer_ms=args.buffer,
                    bit_rate=args.bit_rate,
                    preview=args.preview,
                    with_audio=args.with_audio,
                    extra=list(args.extra or []),
                )
                argv = android_camera.build_argv(serial, config)
            else:
                raise CliError(
                    f"the {args.facing} camera is in use ({free.get('detail')}), "
                    f"so the stream cannot start")

    # The phone's camera HAL releases the camera when the screen sleeps, and
    # scrcpy's on-device server is a camera client like any other, so the
    # stream ends with the screen.  The screen is woken and kept awake
    # first, or the stream dies a few seconds after it starts.
    awake = android_camera.keep_phone_awake(serial)
    if awake["ok"]:
        log(f"the phone is awake ({awake.get('wakefulness') or 'awake'})")
    else:
        log(f"could not keep the phone awake: {awake['detail']}")

    # Waking once is not enough on battery: `svc power stayon` only holds
    # while the phone is charging, so the screen still times out, the
    # camera HAL releases the camera, and the stream writes black frames
    # until something wakes the phone again.  The screen-off timeout is
    # pinned for the life of the stream and put back by `webcam stop`.
    hold = android_camera.hold_screen_awake(serial)
    if hold["ok"]:
        log(f"the screen stays on for the stream "
            f"(was {hold.get('previous') or 'default'} ms)")
    else:
        log(f"could not pin the screen timeout: {hold['detail']}")

    # The device has to have a size before anything can read from it.
    # The size is set through the V4L2 API, which needs no root.
    pinned = android_camera.pin_sink_format(sink, args.size)
    if not pinned["ok"]:
        raise CliError(
            f"the loopback device cannot be set to YU12:{args.size}: "
            f"{pinned['detail']}")
    if not pinned.get("already"):
        log(f"set the loopback format to {pinned['detail']}")

    # The device keeps its frame when the last writer closes it, so the
    # frame that was there before the stream stopped can still be read.
    # The control also locks the size, so it is turned on after the size
    # has been set.
    keep = android_camera.set_sink_keep_format(sink, on=True)
    if not keep["ok"]:
        log(f"could not keep the last frame: {keep['detail']}")

    log(f"starting the camera stream into {sink}")

    if args.background:
        # A webcam is something a conferencing app opens while the user
        # keeps working, so it has to be able to run without holding the
        # terminal.  The stream is detached, and its output goes to a log
        # file so a failure can still be read.
        log_path = os.path.join(
            os.environ.get("XDG_STATE_HOME",
                           os.path.expanduser("~/.local/state")),
            "android-scrcpy-control", "webcam.log")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        handle = open(log_path, "ab")
        try:
            process = subprocess.Popen(
                argv, stdout=handle, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True)
        finally:
            handle.close()
        time.sleep(2.0)
        if process.poll() is not None:
            # The stream died.  If it died because another app on the
            # phone took the camera, the other side is tried instead.
            # The face-unlock app takes the front camera in bursts, and
            # it can take it in the moment between the check above and
            # the camera being opened, so the check cannot be the only
            # defence.
            retry = camera_in_use_fallback(
                args, serial, sink, cameras, available_sizes, argv, config)
            if retry is None:
                raise CliError(
                    f"the camera stream exited immediately with status "
                    f"{process.returncode}. See {log_path} for the reason.")
            argv = retry
            handle = open(log_path, "ab")
            try:
                process = subprocess.Popen(
                    argv, stdout=handle, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True)
            finally:
                handle.close()
            time.sleep(2.0)
            if process.poll() is not None:
                raise CliError(
                    f"the camera stream exited immediately with status "
                    f"{process.returncode}. See {log_path} for the reason.")
        # The stream opens the device, and a writer that opens it at a
        # different size clears the pin.  If that happened the device is
        # unreadable again, so it is pinned once more and checked.
        after = android_camera.sink_format(sink)
        if not after.startswith(f"YU12:{args.size}"):
            log(f"the stream changed the loopback format to "
                f"{after or '(none)'}, re-pinning it")
            repinned = android_camera.pin_sink_format(sink, args.size)
            if not repinned["ok"]:
                raise CliError(
                    f"the camera stream changed the loopback format to "
                    f"{after or '(none)'} and it could not be pinned back: "
                    f"{repinned['detail']}")
        _spawn_keep_awake()
        log(f"running in the background as pid {process.pid}, log {log_path}")
        if args.json:
            emit({"ok": True, "pid": process.pid, "sink": sink,
                  "log": log_path, "facing": args.facing}, True)
        return 0

    process = subprocess.Popen(argv)
    _spawn_keep_awake()

    # A timeout of 0 means "run until something stops it", not "give up now".
    # process.wait treats 0 as an immediate deadline, so it has to be None.
    deadline = args.timeout if args.timeout and args.timeout > 0 else None
    try:
        returncode = process.wait(timeout=deadline)
    except subprocess.TimeoutExpired:
        log(f"stopping the stream after {args.timeout}s")
        process.terminate()
        try:
            returncode = process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            returncode = process.wait(timeout=10)
    if returncode != 0:
        raise CliError(
            f"the camera stream exited with status {returncode}. "
            f"Run 'android webcam list' to check the camera is available.")
    return 0


def cmd_wait(args) -> int:
    """Wait for the phone to show up, then connect it.

    A phone with wireless debugging on is not always reachable.  The
    wireless-debugging toggle gets switched off, the phone sleeps, or the
    WiFi drops, and each of those looks the same from here: a port that
    refuses connections.  This command keeps looking until the phone
    answers, so the workflow does not have to be repeated by hand.
    """
    deadline = time.time() + args.timeout
    attempt = 0

    while time.time() < deadline:
        attempt += 1
        if attempt > 1:
            time.sleep(args.interval)

        # The mDNS lookup always runs, because it is quick.  The network
        # sweep is the fallback for the case mDNS cannot cover: the phone
        # moved to a new IP or its mDNS responder is unreachable.
        candidates = adb_discover.discover(mdns_timeout=2.0,
                                           mdns=not args.no_mdns)
        if args.network:
            def progress(message: str) -> None:
                log(message)

            for probe in adb_discover.scan_network(prefilter=True,
                                                  progress=progress):
                if probe.mode != "none":
                    candidates.append(probe.as_dict())

        hosts = [args.host] if args.host else None
        if hosts:
            for host in hosts:
                for probe in adb_discover.scan_host(host, [5555]):
                    if probe.mode != "none":
                        candidates.append(probe.as_dict())

        classified = adb_discover.classify(candidates)
        live = [c for c in classified if c.get("mode") != "none"]
        if not live:
            log(f"attempt {attempt}: nothing yet")
            continue

        endpoint = live[0]["key"]
        log(f"attempt {attempt}: found {endpoint} ({live[0].get('mode')})")
        ok, reason, output = adb_connect.connect_and_wait(
            endpoint, auth_timeout=args.auth_timeout)
        if ok:
            device = adb_connect.authorized_device()
            serial = device.get("serial") if device else endpoint
            log(f"connected: {serial}")
            if args.json:
                emit({"ok": True, "serial": serial, "endpoint": endpoint}, True)
            else:
                print(f"connected: {serial}")
            return 0
        log(f"attempt {attempt}: {endpoint} did not authorize ({reason})")

    message = (f"the phone did not appear within {args.timeout}s. "
               f"Check that Wireless debugging is ON.")
    if args.json:
        emit({"ok": False, "error": message}, True)
    else:
        print(f"error: {message}", file=sys.stderr)
    return 1


def cmd_shell(args) -> int:
    # The command's arguments are the shell subparser's positionals.  The
    # extra list is only used when the '--' was consumed before parsing,
    # which the shell does not do, so it is not appended here.
    command = list(getattr(args, "argv", None) or [])
    if not command:
        raise CliError("no command given. Try: android shell -- ls -la /sdcard")
    serial = require_serial(args.serial, "running a shell command")
    argv = ["adb", "-s", serial, "shell"] + command
    if args.json:
        try:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=args.timeout)
        except subprocess.TimeoutExpired as exc:
            # A hang must come out as a clean error, not a traceback.
            raise CliError(
                f"the command timed out after {args.timeout}s") from exc
        emit({"returncode": proc.returncode, "stdout": proc.stdout,
              "stderr": proc.stderr}, True)
        return proc.returncode
    return subprocess.call(argv)


def cmd_push(args) -> int:
    serial = require_serial(args.serial, "pushing a file")
    argv = ["adb", "-s", serial, "push", args.local, args.remote]
    return subprocess.call(argv)


def cmd_pull(args) -> int:
    serial = require_serial(args.serial, "pulling a file")
    argv = ["adb", "-s", serial, "pull", args.remote, args.local]
    return subprocess.call(argv)


def cmd_doctor(args) -> int:
    report = {
        "host": android_camera.check_host(),
        "adb": shutil.which("adb"),
        "scrcpy": shutil.which("scrcpy"),
        "v4l2-ctl": shutil.which("v4l2-ctl"),
        "ffmpeg": shutil.which("ffmpeg"),
        "v4l2loopback-ctl": shutil.which("v4l2loopback-ctl"),
        "sink_format": android_camera.sink_format(),
        "devices": adb_connect.device_states(),
        "avahi_running": _service_running("avahi-daemon"),
        "watch_service": _service_running("android-scrcpy-watch"),
        "problems": [],
    }
    problems = report["problems"]
    if not report["adb"]:
        problems.append("adb is not installed")
    if not report["scrcpy"]:
        problems.append("scrcpy is not installed")
    problems.extend(report["host"]["problems"])
    # A loopback device with no pinned format cannot be read from, so the
    # camera would look broken even though the stream is running.
    if report["host"].get("sink") and not report["sink_format"]:
        problems.append(
            "the v4l2loopback device has no pinned format, so nothing can "
            "read frames from it. Fix it with: "
            f"sudo v4l2loopback-ctl set-caps {report['host']['sink']} "
            "YU12:1280x720")
    if not report["avahi_running"]:
        problems.append(
            "avahi-daemon is not running, so mDNS discovery cannot work. "
            "The phone is still findable by scanning its port.")
    if not report["devices"]:
        problems.append("no adb device is connected")
    report["problems"] = problems

    if args.json:
        emit(report, True)
        return 0 if not problems else 1

    print("Host")
    print(f"  adb      {report['adb'] or '(missing)'}")
    print(f"  scrcpy   {report['scrcpy'] or '(missing)'} "
          f"{report['host'].get('scrcpy_version') or ''}".rstrip())
    print(f"  v4l2-ctl {report['v4l2-ctl'] or '(missing)'}")
    print(f"  ffmpeg   {report['ffmpeg'] or '(missing)'}")
    print(f"  sink     {report['host'].get('sink') or '(none)'} "
          f"{report['host'].get('sink_label') or ''}".rstrip())
    print(f"  format   {report['sink_format'] or '(not pinned)'}")
    print(f"  avahi    {'running' if report['avahi_running'] else 'stopped'}")
    print(f"  watcher  {'running' if report['watch_service'] else 'stopped'}")
    print()
    if problems:
        print("Problems")
        for problem in problems:
            print(f"  ! {problem}")
        return 1
    print("Everything checks out.")
    return 0


def _service_running(name: str) -> bool:
    try:
        result = subprocess.run(["systemctl", "--user", "is-active", name],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() == "active"


def cmd_watch(args) -> int:
    """Run the reconnect loop in the foreground."""
    script = os.path.join(HERE, "android-watch")
    if not os.path.exists(script):
        raise CliError(f"the watcher script is missing at {script}")
    if args.json:
        raise CliError("the watcher does not support --json")
    os.execv("/bin/bash", ["bash", script])


# --------------------------------------------------------------------------
# argument parsing
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="android",
        description="One CLI for the Android phone: discover, connect, mirror, webcam.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("android status")[1].join(["android status", ""]),
    )
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("status", help="what is reachable right now")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("discover", help="find devices on the network")
    p.add_argument("--host", help="also probe this host")
    p.add_argument("--scan", action="store_true",
                   help="also sweep the remembered hosts for open ports")
    p.add_argument("--network", action="store_true",
                   help="sweep the whole subnet for a randomized adb port "
                        "(slow, but works when mDNS does not)")
    p.add_argument("--full", action="store_true",
                   help="with --network, sweep every address instead of "
                   "only the live ones")
    p.add_argument("--no-mdns", action="store_true",
                   help="do not send real mDNS queries to the multicast "
                        "group, only read adb's own cache")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("connect", help="connect and authorize")
    p.add_argument("--host", help="prefer this host")
    p.add_argument("--auth-timeout", type=int, default=25,
                   help="seconds to wait for the RSA prompt")
    p.set_defaults(func=cmd_connect)

    p = sub.add_parser("pair", help="pair a TLS wireless-debugging device")
    p.add_argument("--host")
    p.add_argument("--code", help="the 6-digit code from the phone")
    p.set_defaults(func=cmd_pair)

    p = sub.add_parser("mirror", help="mirror the screen")
    p.add_argument("--serial")
    p.add_argument("--no-audio", action="store_true")
    p.add_argument("--max-size", help="limit the mirrored size, e.g. 1024")
    p.add_argument("--dry-run", action="store_true",
                   help="print the command instead of running it")
    p.set_defaults(func=cmd_mirror)

    for name in ("webcam", "camera"):
        p = sub.add_parser(name, help="turn the camera into a host webcam")
        p.add_argument("action", nargs="?", default="start",
                       choices=["start", "stop", "status", "list", "sizes",
                                "capture"])
        p.add_argument("--serial")
        p.add_argument("--facing", default="back",
                       choices=["front", "back", "external"])
        p.add_argument("--camera-id")
        p.add_argument("--size", default=android_camera.DEFAULT_SIZE)
        p.add_argument("--fps", type=int, default=30)
        p.add_argument("--torch", action="store_true")
        p.add_argument("--sink", default=android_camera.DEFAULT_SINK)
        p.add_argument("--output",
                       help="where 'capture' writes the frame "
                            "(default ~/.local/state/android-scrcpy-control/frame.png)")
        p.add_argument("--allow-stale", action="store_true",
                       help="for 'capture': read the stored frame even when "
                            "no stream is running, which returns the last "
                            "frame the device held")
        p.add_argument("--buffer", type=int, default=120,
                       help="v4l2 buffer delay in ms")
        p.add_argument("--bit-rate", default="8M")
        p.add_argument("--preview", action="store_true",
                       help="also open a scrcpy window")
        p.add_argument("--with-audio", action="store_true",
                       help="forward the phone microphone too")
        p.add_argument("--keep-existing", action="store_true",
                       help="do not stop a webcam that is already running")
        p.add_argument("--settings",
                       help="read the facing, size, fps, bit rate, torch and "
                            "audio from this JSON file instead of the "
                            "command line, so a panel and a service that "
                            "both start the stream cannot disagree")
        p.add_argument("--no-fallback-camera", action="store_true",
                       help="fail instead of using the other camera when "
                            "another app on the phone is holding this one")
        p.add_argument("--timeout", type=int, default=0,
                       help="stop the stream after N seconds (0 = forever)")
        p.add_argument("--background", action="store_true",
                       help="detach the stream and return, so the terminal "
                            "stays free while the webcam is live")
        p.add_argument("--dry-run", action="store_true",
                       help="print the command instead of running it")
        p.set_defaults(func=cmd_webcam)

    p = sub.add_parser("wait", help="wait for the phone and connect it")
    p.add_argument("--timeout", type=int, default=300,
                   help="how long to keep looking, in seconds")
    p.add_argument("--interval", type=int, default=5,
                   help="how long to wait between attempts")
    p.add_argument("--host", help="only look at this host")
    p.add_argument("--network", action="store_true",
                   help="also sweep the subnet for a randomized port")
    p.add_argument("--auth-timeout", type=int, default=25)
    p.add_argument("--no-mdns", action="store_true",
                   help="do not send real mDNS queries to the multicast "
                        "group, only read adb's own cache")
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("shell", help="run a command on the phone")
    p.add_argument("--serial")
    p.add_argument("--timeout", type=int, default=60)
    # The dest cannot be "command", because the subparser itself uses that
    # name for the subcommand and the positional would overwrite it.
    #
    # The command's own arguments have to survive argparse, so they are
    # taken out of the argument list before parsing and put back
    # afterwards.  The rule is simple and it is the same one a person
    # would use: the shell's own flags come first, then the command.
    # A "--" marks the boundary and is optional.
    p.add_argument("argv", nargs="*",
                   help="the command and its arguments")
    p.set_defaults(func=cmd_shell)
    p = sub.add_parser("push", help="copy a file to the phone")
    p.add_argument("--serial")
    p.add_argument("local")
    p.add_argument("remote")
    p.set_defaults(func=cmd_push)

    p = sub.add_parser("pull", help="copy a file from the phone")
    p.add_argument("--serial")
    p.add_argument("remote")
    p.add_argument("local")
    p.set_defaults(func=cmd_pull)

    p = sub.add_parser("doctor", help="diagnose the whole setup")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("watch", help="keep the device connected")
    p.set_defaults(func=cmd_watch)

    # Every subcommand also takes --json, so it can be written either as
    # "android --json webcam status" or "android webcam status --json".
    # The top-level default is False, so the flag after the subcommand
    # turns it on rather than being overwritten.
    for subparser in sub.choices.values():
        has_json = any("--json" in action.option_strings
                       for action in subparser._actions)
        if not has_json:
            # SUPPRESS matters here.  A normal default would overwrite the
            # value the top-level parser already set, so "android --json
            # webcam status" would come out as text.
            subparser.add_argument("--json", action="store_true",
                                   default=argparse.SUPPRESS,
                                   help="print machine-readable JSON")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)

    # A bare '--' separates our own flags from the arguments that go to
    # the phone or to scrcpy.  It is removed before parsing so it cannot
    # shadow our own flags.
    #
    # The shell command is the exception.  Its arguments are the
    # command's own, so "android shell -- ls -la /sdcard" has to keep
    # "-la" out of our parser.  For the shell the '--' only marks where
    # the command starts, and everything after it belongs to the
    # command, including anything that looks like our flag.
    passthrough: list[str] = []
    # The shell's own flags are "--serial", "--timeout" and "--json".
    # Everything after them is the command that runs on the phone, and
    # it has to reach the phone exactly as it was written, including
    # arguments that look like our own flags.
    shell_command: list[str] | None = None
    # The subcommand is the first word that is not a flag or a flag's
    # value.  Only that position counts, so a "shell" that appears as
    # somebody else's argument does not start a shell command.
    subcommand = ""
    skip = False
    for item in raw:
        if skip:
            skip = False
            continue
        if item in ("--serial", "--timeout"):
            skip = True
            continue
        if item.startswith("-"):
            continue
        subcommand = item
        break
    if subcommand == "shell":
        index = raw.index("shell")
        rest = raw[index + 1:]
        flags: list[str] = []
        command: list[str] = []
        in_command = False
        # An index is used rather than a for loop, because after a flag
        # that takes a value the value itself has to be stepped over.
        position = 0
        while position < len(rest):
            item = rest[position]
            position += 1
            if in_command:
                command.append(item)
            elif item == "--":
                # The separator is dropped.  It only marks the boundary.
                in_command = True
            elif item in ("--serial", "--timeout"):
                # These take a value.  The value is kept with the flag
                # so argparse still sees the pair, and it is stepped
                # over so it is not read a second time.
                flags.append(item)
                if position < len(rest):
                    flags.append(rest[position])
                    position += 1
            elif item.startswith("--serial=") or item.startswith("--timeout=") \
                    or item == "--json":
                flags.append(item)
            elif item.startswith("-"):
                # An unknown option before the command is ours to
                # complain about, so it stays in the list and argparse
                # reports it.
                flags.append(item)
            else:
                # The first word that is not a flag starts the command.
                in_command = True
                command.append(item)
        raw = raw[:index + 1] + flags
        shell_command = command
    elif "--" in raw:
        # For every other command the '--' separates our flags from
        # the arguments that go to scrcpy.
        index = raw.index("--")
        passthrough = raw[index + 1:]
        raw = raw[:index]

    parser = build_parser()
    args = parser.parse_args(raw)
    if shell_command is not None:
        args.argv = shell_command
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    args.extra = passthrough

    try:
        return args.func(args)
    except CliError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except android_camera.CameraError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
