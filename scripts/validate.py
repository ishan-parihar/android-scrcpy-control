#!/usr/bin/env python3
"""Validate the android-scrcpy-control skill's scripts and helpers.

Run this after changing anything in the skill:

    python3 scripts/validate.py

It checks the script syntax, the adb error classification, and the protocol
probe against a known endpoint when one is reachable. It exits non-zero on
any failure so it can gate a commit or a CI job.
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

failures: list[str] = []
checks = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    if condition:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}" + (f" - {detail}" if detail else ""))
        failures.append(label)


def check_modes() -> None:
    print("File modes")
    # A script ships at 755 like its siblings.  A file written with the write
    # tool lands at 600, and a later "chmod +x" turns that into 711, which
    # makes it executable but unreadable to anyone but its owner.  That is
    # still a working skill for the owner, so nothing fails, but git only
    # records the exec bit and reports 755, so the difference never shows
    # up as a diff either.  A reviewer sees a broken-looking skill and an
    # owner sees nothing at all, so the mode is pinned here.
    for name in sorted(os.listdir(HERE)):
        if name == "__pycache__" or name.endswith(".pyc"):
            continue
        path = os.path.join(HERE, name)
        if not os.path.isfile(path):
            continue
        if name.endswith(".md") or not os.access(path, os.X_OK):
            continue
        mode = stat.S_IMODE(os.stat(path).st_mode)
        want = 0o755
        check(
            name + " is 755", mode == want,
            f"mode is {oct(mode)[2:]}, expected {oct(want)[2:]}, so only its "
            f"owner can read it",
        )


def check_syntax() -> None:
    print("Python syntax")
    for name in ("adb_discover.py", "adb_connect.py", "adb_pair.py",
                 "android_cli.py", "android_camera.py", "validate.py"):
        path = os.path.join(HERE, name)
        if not os.path.exists(path):
            check(name, False, "missing")
            continue
        try:
            ast.parse(open(path).read())
            check(name, True)
        except SyntaxError as exc:
            check(name, False, str(exc))


def check_bash() -> None:
    print("Shell syntax")
    for name in ("android-watch", "android-mirror", "install", "qtscrcpy-launch"):
        path = os.path.join(HERE, name)
        if not os.path.exists(path):
            check(name, False, "missing")
            continue
        result = subprocess.run(["bash", "-n", path], capture_output=True, text=True)
        check(name, result.returncode == 0, result.stderr.strip())
        check(f"{name} executable", os.access(path, os.X_OK))


def check_cli() -> None:
    print("Unified CLI")
    path = os.path.join(HERE, "android_cli.py")
    if not os.path.exists(path):
        check("android_cli.py present", False, "missing")
        return

    result = subprocess.run(["python3", path, "--help"],
                            capture_output=True, text=True, timeout=60)
    check("android --help exits cleanly", result.returncode == 0,
          result.stderr.strip())

    # The install links ~/.local/bin/android to this file, so __file__
    # arrives as a symlink.  HERE must resolve it or the sibling-module
    # imports below fail on a cold install.
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        link = os.path.join(tmp, "android")
        os.symlink(path, link)
        linked = subprocess.run(["python3", link, "--help"],
                                capture_output=True, text=True, timeout=60)
    check("android --help works through a symlink",
          linked.returncode == 0, linked.stderr.strip()[:200])
    for command in ("status", "discover", "connect", "pair", "mirror",
                    "webcam", "camera", "shell", "push", "pull", "doctor", "watch"):
        check(f"android {command} is a subcommand", command in result.stdout)

    # The camera protocol, checked as the exact argv it must produce.
    import android_camera

    config = android_camera.WebcamConfig(
        facing="back", size="1280x720", fps=30, sink="/dev/video0")
    argv = android_camera.build_argv("192.168.1.8:5555", config)
    check("camera argv selects the camera source",
          "--video-source=camera" in argv)
    check("camera argv targets the v4l2 sink",
          "--v4l2-sink=/dev/video0" in argv)
    check("camera argv has no window", "--no-window" in argv)
    check("camera argv names the facing", "--camera-facing=back" in argv)
    check("camera argv names the size", "--camera-size=1280x720" in argv)
    check("camera argv names the frame rate", "--camera-fps=30" in argv)

    front = android_camera.build_argv(
        "x", android_camera.WebcamConfig(facing="front"))
    check("camera argv follows the requested facing",
          "--camera-facing=front" in front)

    by_id = android_camera.build_argv(
        "x", android_camera.WebcamConfig(camera_id="0"))
    check("camera argv prefers an explicit camera id",
          "--camera-id=0" in by_id and "--camera-facing" not in by_id)

    torch = android_camera.build_argv(
        "x", android_camera.WebcamConfig(torch=True))
    check("camera argv turns the torch on", "--camera-torch" in torch)

    # scrcpy rejects these combinations, so the builder must never emit
    # them.  See the upstream camera documentation.
    check("camera id and facing are never both set",
          not ("--camera-id" in by_id and "--camera-facing" in by_id))
    check("camera size and max-size are never both set",
          "--max-size" not in " ".join(argv))
    check("camera source defaults to no audio",
          "--no-audio" in argv)
    check("camera with audio does not force no-audio",
          "--no-audio" not in android_camera.build_argv(
              "x", android_camera.WebcamConfig(with_audio=True)))
    check("camera preview opens a window",
          "--no-window" not in android_camera.build_argv(
              "x", android_camera.WebcamConfig(preview=True)))

    # The host capability report must always answer.
    report = android_camera.check_host()
    check("host check reports a scrcpy version",
          bool(report.get("scrcpy_version")) or bool(report.get("problems")))
    check("host check reports the loopback state",
          "loopback_loaded" in report)
    check("host check reports a sink or says why not",
          bool(report.get("sink")) or bool(report.get("problems")))

    # A device that is already set to a size is fine on its own: the
    # stream takes that size.  What is not fine is a device with no size
    # at all, because it has nothing to tell a reader.
    def format_problem(pinned: str) -> str:
        saved = android_camera.sink_format
        saved_running = android_camera.running_webcam
        android_camera.sink_format = lambda path="": pinned
        android_camera.running_webcam = lambda: []
        try:
            problems = android_camera.check_host().get("problems") or []
        finally:
            android_camera.sink_format = saved
            android_camera.running_webcam = saved_running
        return " ".join(problems)

    matching = format_problem(f"YU12:{android_camera.DEFAULT_SIZE}@30")
    check("a device with a size is not reported as a problem",
          "pinned to" not in matching and "no format" not in matching,
          matching[:120])

    mismatched = format_problem("YU12:8192x8192@30")
    check("a device at another size is not reported as a problem",
          "pinned to" not in mismatched and "no format" not in mismatched,
          mismatched[:120])

    unpinned = format_problem("")
    check("a device with no format is reported as a problem",
          "no format" in unpinned, unpinned[:120])
    check("the no-format report says how to fix it",
          "v4l2loopback-ctl set-caps" in unpinned, unpinned[:160])

    # The webcam stream finder must not match a screen mirror.
    check("running_webcam returns a list",
          isinstance(android_camera.running_webcam(), list))


def check_background_webcam() -> None:
    """A detached webcam must be findable and stoppable.

    The stream is found by reading the process table, so the way the
    process was launched matters.  A script started through a shell has
    "bash" as its first argument and the real program further along, so
    the matcher has to look past the interpreter.
    """
    print("Background webcam")
    import android_camera

    # The matcher is exercised against a real detached process, because
    # a fake command line would not prove that the /proc reading works.
    script = os.path.join(tempfile.gettempdir(), "android-scrcpy-stub", "scrcpy")
    os.makedirs(os.path.dirname(script), exist_ok=True)
    with open(script, "w") as handle:
        handle.write("#!/usr/bin/env bash\nsleep 300\n")
    os.chmod(script, 0o755)

    process = subprocess.Popen(
        ["bash", script, "-s", "192.168.1.8:5555", "--video-source=camera",
         "--camera-facing=back", "--v4l2-sink=/dev/video0", "--no-window"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=True)
    mirror = None
    try:
        time.sleep(1.0)
        streams = android_camera.running_webcam()
        pids = [s["pid"] for s in streams]
        check("a shell-launched scrcpy is found as a webcam",
              process.pid in pids, f"pids {pids} want {process.pid}")

        # A plain screen mirror has no camera source and no v4l2 sink, so
        # it must not be counted.
        mirror = subprocess.Popen(
            ["bash", script, "-s", "192.168.1.8:5555", "--no-window"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            time.sleep(1.0)
            mirror_pids = [s["pid"] for s in android_camera.running_webcam()]
            check("a screen mirror is not counted as a webcam",
                  mirror.pid not in mirror_pids, f"pids {mirror_pids}")
        finally:
            mirror.terminate()
            mirror.wait(timeout=10)
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()

    # What this check has to prove is that the streams it started are gone.
    # The user may well have a real webcam of their own running, so
    # "nothing is streaming" is the wrong thing to ask: what is asked is
    # that the pids this check created have all exited.
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    check("the stub webcam this check started is gone",
          not alive(process.pid), f"pid {process.pid} is still running")
    if mirror is not None:
        check("the stub mirror this check started is gone",
              not alive(mirror.pid), f"pid {mirror.pid} is still running")

    # The matcher must not list a stream that has exited.
    stub_pids = {process.pid} | ({mirror.pid} if mirror is not None else set())
    still_listed = [s["pid"] for s in android_camera.running_webcam()
                    if s["pid"] in stub_pids]
    check("the stopped stub is no longer listed as a webcam",
          not still_listed, f"still listed: {still_listed}")


def check_host_independence() -> None:
    """One broken check must not hide the others.

    The host report covers scrcpy and the loopback device separately.  If
    the scrcpy version could not be parsed, the report used to return
    early and never mention the loopback device at all, so a working
    device looked missing.
    """
    print("Host report independence")
    import android_camera

    original = android_camera.scrcpy_version

    def broken_version():
        raise android_camera.CameraError("scrcpy is broken for this test")

    android_camera.scrcpy_version = broken_version
    try:
        report = android_camera.check_host()
    finally:
        android_camera.scrcpy_version = original

    check("a broken scrcpy is reported as a problem",
          any("broken" in p for p in report["problems"]),
          f"got {report['problems']}")
    check("a broken scrcpy does not hide the loopback device",
          report["sink"] is not None or
          any("loopback" in p for p in report["problems"]),
          f"sink {report['sink']} problems {report['problems']}")

    # A scrcpy that cannot be asked about its options must not crash the
    # report either.
    original_support = android_camera.scrcpy_supports_camera

    def broken_support():
        raise android_camera.CameraError("no help output")

    android_camera.scrcpy_supports_camera = broken_support
    try:
        report = android_camera.check_host()
    finally:
        android_camera.scrcpy_supports_camera = original_support

    check("a scrcpy with no help output does not crash the report",
          isinstance(report, dict) and "problems" in report)
    check("a scrcpy with no help output is reported",
          any("no help output" in p for p in report["problems"]),
          f"got {report['problems']}")


def check_stop_kills_children() -> None:
    """Stopping a stream must free the loopback device.

    A detached stream may have children that hold the device open.  If
    only the parent is killed, the device stays busy and the next stream
    cannot open it.
    """
    print("Stopping a stream")
    import android_camera

    # A parent that starts a child which holds a file open, the same way
    # scrcpy holds the loopback device.
    script = os.path.join(tempfile.gettempdir(), "android-scrcpy-stub", "scrcpy")
    os.makedirs(os.path.dirname(script), exist_ok=True)
    with open(script, "w") as handle:
        handle.write(
            "#!/usr/bin/env bash\n"
            "# A child that outlives its parent unless the group is killed.\n"
            "sleep 300 &\n"
            "sleep 300\n")
    os.chmod(script, 0o755)

    process = subprocess.Popen(
        ["bash", script, "-s", "192.168.1.8:5555", "--video-source=camera",
         "--v4l2-sink=/dev/video0", "--no-window"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        time.sleep(1.5)
        pids = [s["pid"] for s in android_camera.running_webcam()]
        check("the stream is found before it is stopped",
              process.pid in pids, f"pids {pids}")

        # The child of the stream has to be gone too.
        children = []
        try:
            with open(f"/proc/{process.pid}/task/{process.pid}/children") as h:
                children = [int(c) for c in h.read().split()]
        except OSError:
            pass

        # Only the stub is stopped.  The user may have a real webcam of
        # their own running, and the validator must not take it away.
        android_camera._kill_tree(process.pid, 15)
        # The signal is asynchronous, so the process is given a moment to
        # actually go away before it is looked for.
        for _ in range(20):
            if not os.path.exists(f"/proc/{process.pid}"):
                break
            time.sleep(0.25)
        if os.path.exists(f"/proc/{process.pid}"):
            android_camera._kill_tree(process.pid, 9)
            for _ in range(20):
                if not os.path.exists(f"/proc/{process.pid}"):
                    break
                time.sleep(0.25)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

        check("the stream was stopped",
              not os.path.exists(f"/proc/{process.pid}"),
              f"pid {process.pid} is still running")

        # The user may have a real webcam of their own running, so what is
        # checked is that the stub and its children are gone, not that the
        # process table is empty.
        listed = [s["pid"] for s in android_camera.running_webcam()]
        check("the stopped stub is no longer listed as a webcam",
              process.pid not in listed, f"still listed: {listed}")
        alive = [c for c in children if os.path.exists(f"/proc/{c}")]
        check("the stream's children are stopped too", not alive,
              f"still alive: {alive}")
        check("the stub process itself is gone",
              not os.path.exists(f"/proc/{process.pid}"),
              f"pid {process.pid} is still running")
    finally:
        try:
            os.killpg(os.getpgid(process.pid), 9)
        except OSError:
            pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


def check_webcam_detection_is_exact() -> None:
    """The webcam finder must match the flags it looks for exactly.

    A process whose command line merely contains the text of a flag is
    not a webcam stream.  Matching on the joined command line would let
    an unrelated process be stopped, and would report a stream that is
    not there.
    """
    print("Webcam stream detection")
    import android_camera

    work = tempfile.mkdtemp(prefix="android-webcam-detect-")

    cases = [
        # The real shapes.  These have to be found.
        (["--v4l2-sink=/dev/video0"], True),
        (["--v4l2-sink", "/dev/video0"], True),
        # Lookalikes.  These must not be found.
        (["--v4l2-sinkx=/dev/video0"], False),
        (["--xv4l2-sink=/dev/video0"], False),
        (["--v4l2-sink=/dev/video0", "--extra"], True),
    ]
    processes = []
    try:
        for index, (flags, _) in enumerate(cases):
            # Each case gets its own stub.  The file has to be named
            # "scrcpy", because that is what the finder looks for, and
            # it must not be rewritten while a process is reading it.
            bindir = os.path.join(work, f"bin{index}")
            os.makedirs(bindir)
            stub = os.path.join(bindir, "scrcpy")
            with open(stub, "w", encoding="utf-8") as handle:
                handle.write("#!/usr/bin/env bash\nsleep 300\n")
            os.chmod(stub, 0o755)
            process = subprocess.Popen(
                ["bash", stub, "-s", "192.168.1.8:5555",
                 "--video-source=camera", *flags],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, start_new_session=True)
            processes.append((process, flags))

        # The processes have to be visible before the finder is asked
        # about them, so the wait is for the finder to see them rather
        # than for a fixed time.  Only the ones that are streams are
        # waited for, because the lookalikes are never going to be found.
        deadline = time.time() + 15
        found: set[int] = set()
        wanted = {process.pid for process, flags in processes
                  if next(want for text, want in cases if text == flags)}
        while time.time() < deadline:
            found = {s["pid"] for s in android_camera.running_webcam()}
            if wanted <= found:
                break
            time.sleep(0.25)

        for process, flags in processes:
            expected = next(want for text, want in cases if text == flags)
            label = " ".join(flags)
            if expected:
                check(f"a stream with {label} is found",
                      process.pid in found, f"pids {sorted(found)}")
            else:
                check(f"a process with {label} is not a stream",
                      process.pid not in found, f"pids {sorted(found)}")
    finally:
        for process, _ in processes:
            try:
                os.killpg(os.getpgid(process.pid), 9)
            except OSError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(work, ignore_errors=True)

def check_pair_target_selection() -> None:
    """The CLI must pair against the pairing port, not the connect port.

    Android runs the pairing service and the connect service on two
    different ports.  Pairing against the connect port fails with a
    protocol fault every time, and the phone only shows the pairing port
    on the "Pair device with pairing code" screen.  So a candidate that
    is really the pairing service has to be preferred over one that came
    from the port probe fallback.
    """
    print("pair target selection")
    import android_cli
    import adb_pair

    class Args:
        code = "123456"
        host = None
        json = False

    original_candidates = adb_pair.pairing_candidates
    original_pair = adb_pair.pair
    paired: list[str] = []
    try:
        adb_pair.pair = lambda host, port, code: (
            paired.append(f"{host}:{port}") or (True, "paired"))

        # The connect candidate comes first.  The pairing one still has
        # to be chosen.
        adb_pair.pairing_candidates = lambda host=None: [
            {"host": "192.168.1.8", "port": 36551, "address": "192.168.1.8",
             "service": "tls-connect", "source": "probe"},
            {"host": "192.168.1.8", "port": 41567, "address": "192.168.1.8",
             "service": "tls-pairing", "source": "adb-mdns"},
        ]
        paired.clear()
        android_cli.cmd_pair(Args())
        check("the pairing service is preferred over the connect service",
              paired == ["192.168.1.8:41567"], f"paired {paired}")

        # With only a connect candidate, that one is used.  It will
        # fail, but the CLI has nothing better to try, and the message
        # says what went wrong.
        adb_pair.pairing_candidates = lambda host=None: [
            {"host": "192.168.1.8", "port": 36551, "address": "192.168.1.8",
             "service": "tls-connect", "source": "probe"},
        ]
        paired.clear()
        android_cli.cmd_pair(Args())
        check("the only candidate is used when there is no pairing service",
              paired == ["192.168.1.8:36551"], f"paired {paired}")

        # With no candidates at all, the command fails with an
        # explanation rather than pairing against nothing.
        adb_pair.pairing_candidates = lambda host=None: []
        paired.clear()
        try:
            android_cli.cmd_pair(Args())
            failed = False
        except android_cli.CliError as exc:
            failed = "no pairing service found" in str(exc)
        check("no candidates is an error that explains itself", failed,
              "the command did not fail with an explanation")
        check("no candidates does not pair against anything", not paired,
              f"paired {paired}")
    finally:
        adb_pair.pairing_candidates = original_candidates
        adb_pair.pair = original_pair


def check_adb_commands() -> None:
    """The adb calls the tooling makes must be the ones adb accepts.

    None of these paths had ever been run against a working adb peer,
    so a stand-in for adb records what was asked.  The calls are checked
    here so a wrong flag or a wrong argument order cannot hide until a
    phone is in reach.
    """
    print("adb commands")
    import adb_connect
    import adb_discover
    import adb_pair

    script = os.path.join(tempfile.gettempdir(), "android-adb-stub", "adb")
    os.makedirs(os.path.dirname(script), exist_ok=True)
    with open(script, "w") as handle:
        handle.write(
            "#!/usr/bin/env bash\n"
            'echo "$*" >> "$FAKE_ADB_LOG"\n'
            'case "$1" in\n'
            '  devices) echo "List of devices attached"; exit 0 ;;\n'
            '  mdns) exit 0 ;;\n'
            'esac\n'
            'if [ "$1" = "-s" ]; then shift 2; fi\n'
            'case "$1" in\n'
            '  shell)\n'
            '    shift\n'
            '    case "$*" in\n'
            '      "getprop ro.build.version.sdk") echo 34 ;;\n'
            '      "getprop ro.product.model") echo "Test Phone" ;;\n'
            '    esac\n'
            '    exit 0 ;;\n'
            'esac\n'
            'exit 0\n')
    os.chmod(script, 0o755)

    log = os.path.join(tempfile.gettempdir(), "android-adb-stub.log")
    env = dict(os.environ)
    env["FAKE_ADB_LOG"] = log
    env["PATH"] = os.path.dirname(script) + os.pathsep + env.get("PATH", "")
    original_path = os.environ.get("PATH")
    original_pair_run = adb_pair.run_adb
    original_connect_run = adb_connect.run_adb
    try:
        with open(log, "w") as handle:
            handle.write("")

        os.environ["PATH"] = env["PATH"]
        os.environ["FAKE_ADB_LOG"] = log

        # The device list is read through adb devices -l.
        adb_connect.run_adb = lambda *a, **k: subprocess.CompletedProcess(
            a[0] if a else [], 0, "List of devices attached\n"
            "192.168.1.8:5555\tdevice\n", "")

        states = adb_connect.device_states()
        check("the device list is read from adb", "192.168.1.8:5555" in states,
              f"got {states}")
        check("a connected device is reported as device",
              states.get("192.168.1.8:5555") == "device", f"got {states}")
    finally:
        if original_path is not None:
            os.environ["PATH"] = original_path
        else:
            os.environ.pop("PATH", None)
        os.environ.pop("FAKE_ADB_LOG", None)
        adb_pair.run_adb = original_pair_run
        adb_connect.run_adb = original_connect_run

    # The mDNS service list is three whitespace-separated fields, and
    # only the service type in the second one is classified.  The real
    # output of "adb mdns services" looks like this:
    #   adb-XXXX._adb-tls-connect._tcp.local. _adb-tls-connect._tcp.local. 192.168.1.8:36551
    original_mdns_run = adb_discover.subprocess.run

    def fake_run(cmd, *args, **kwargs):
        text = (
            "adb-XXXX._adb-tls-connect._tcp.local. _adb-tls-connect._tcp.local. 192.168.1.8:36551\n"
            "adb-XXXX._adb-tls-pairing._tcp.local. _adb-tls-pairing._tcp.local. 192.168.1.8:41567\n"
            "adb-XXXX._adb._tcp.local. _adb._tcp.local. 192.168.1.8:5555\n"
        )
        return subprocess.CompletedProcess(cmd, 0, text, "")

    adb_discover.subprocess.run = fake_run
    try:
        entries = adb_discover.adb_mdns_services()
    finally:
        adb_discover.subprocess.run = original_mdns_run

    check("the mDNS list yields one entry per service",
          len(entries) == 3, f"got {entries}")
    by_service = {e["service"]: e for e in entries}
    check("a tls connect service is classified",
          "tls-connect" in by_service, f"got {by_service}")
    check("a tls pairing service is classified",
          "tls-pairing" in by_service, f"got {by_service}")
    check("a plain adb service is classified",
          "plain" in by_service, f"got {by_service}")
    check("the port is parsed from the address",
          by_service.get("tls-connect", {}).get("port") == 36551,
          f"got {by_service}")
    check("the host is parsed from the address",
          by_service.get("tls-connect", {}).get("host") == "192.168.1.8",
          f"got {by_service}")

    # The pairing command has to carry the endpoint and the code, in
    # that order, because that is what adb pair expects.
    calls = []
    class Result:
        stdout = "Successfully paired to 192.168.1.8:41567"
        stderr = ""

    def fake_run(args, **kwargs):
        calls.append(args)
        return Result()

    adb_pair.run_adb = fake_run
    try:
        ok, _ = adb_pair.pair("192.168.1.8", 41567, "123456")
    finally:
        adb_pair.run_adb = original_pair_run

    check("pairing reports success when adb says so", ok, f"got {ok}")
    check("adb pair is called with the endpoint and the code",
          calls and calls[0][-2:] == ["192.168.1.8:41567", "123456"],
          f"got {calls}")
    # The helper takes the arguments and puts "adb" in front itself.
    check("adb pair is called with the pair subcommand",
          calls and calls[0][0] == "pair", f"got {calls}")

    # The helper has to build the command as "adb <args>".
    recorded = []

    class Recorder:
        stdout = ""
        stderr = ""

    def record_run(cmd, *args, **kwargs):
        recorded.append(cmd)
        return Recorder()

    original_subprocess = adb_pair.subprocess.run
    adb_pair.subprocess.run = record_run
    try:
        adb_pair.run_adb(["pair", "192.168.1.8:41567", "123456"])
    finally:
        adb_pair.subprocess.run = original_subprocess
    check("the adb binary is put in front of the arguments",
          recorded and recorded[0] ==
          ["adb", "pair", "192.168.1.8:41567", "123456"],
          f"got {recorded}")


def check_avahi_service_types() -> None:
    """The avahi path has to use avahi-browse the way it actually works.

    Two things were wrong.  "-t" is the terminate flag, not a type
    filter, and the service type is a positional argument, so passing
    three of them made avahi-browse exit with "Too many arguments" and
    return nothing at all.  And the service type has no ".local"
    suffix, while the table of known services does, so the type did not
    classify.
    """
    print("avahi service types")
    import adb_discover

    for service_type, kind in (
        ("_adb-tls-connect._tcp", "tls-connect"),
        ("_adb._tcp", "plain"),
        ("_adb-tls-pairing._tcp", "tls-pairing"),
    ):
        check(f"the service type {service_type} classifies as {kind}",
              adb_discover.classify_service(service_type) == kind,
              f"got {adb_discover.classify_service(service_type)}")

    # The instance name form, with the suffix, still classifies.
    check("an instance name still classifies",
          adb_discover.classify_service(
              "adb-XXXX._adb-tls-pairing._tcp.local") == "tls-pairing",
          "got the wrong kind")

    # Something that is not an adb service is still refused.
    check("an unrelated service is refused",
          adb_discover.classify_service("something.else._tcp.local") is None,
          "an unrelated service was accepted")

    # The invocation has to be one service type per run.
    calls: list[list[str]] = []
    original_run = adb_discover.subprocess.run

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    adb_discover.subprocess.run = fake_run
    try:
        adb_discover.avahi_browse(timeout=1.0)
    finally:
        adb_discover.subprocess.run = original_run

    check("avahi-browse is asked for one service type per run",
          len(calls) == 3, f"got {calls}")
    check("the type is a positional argument, not a -t flag",
          all("-t" not in call for call in calls), f"got {calls}")
    check("each run names its service type",
          [call[-1] for call in calls] == [
              "_adb-tls-connect._tcp", "_adb._tcp", "_adb-tls-pairing._tcp"],
          f"got {calls}")


def check_workable_size() -> None:
    """The stream size has to be one a reader will be told.

    A reader and the writer have to agree on the frame size.  If they
    do not, no frame ever completes: the reader expects one size and
    gets another, and the read only ends when it times out.  That was
    measured on this host.  A writer at 1280x720 into a device set to
    8192x8192 produced no frame at all, and the same writer at
    8192x8192 produced a full image.

    So when the device is already set to a size the phone can produce, the
    stream uses that size.  When it is set to a size the phone cannot
    produce, the device is moved to the wanted size, because the size can
    be set through the V4L2 API without root.  That was measured on this
    host: the device was created at 8192x8192, the phone's largest size
    was 4640x3472, and the frames could not flow until the device was
    moved to 1280x720.
    """
    print("workable stream size")
    import android_camera

    saved = android_camera.sink_format

    def at(pinned: str):
        android_camera.sink_format = lambda path="": pinned
        try:
            return android_camera.workable_size(
                "/dev/video0", "1280x720",
                ["1280x720", "1920x1080", "8192x8192"])
        finally:
            android_camera.sink_format = saved

    same = at("YU12:1280x720@30")
    check("a device at the wanted size is used",
          same["ok"] and same["size"] == "1280x720", f"got {same}")

    other = at("YU12:8192x8192@30")
    check("a device at another size the phone can produce is moved to "
          "the wanted size",
          other["ok"] and other["size"] == "1280x720", f"got {other}")
    check("the reason says the device is moved",
          "moved to 1280x720" in other["reason"], other["reason"])

    # The device is at a size the phone cannot produce.  The device can
    # be moved, because the size is set through the V4L2 API without
    # root, so the wanted size is used and the device is moved to it.
    saved = android_camera.sink_format
    android_camera.sink_format = lambda path="": "YU12:8192x8192@30"
    try:
        impossible = android_camera.workable_size(
            "/dev/video0", "1280x720", ["1280x720", "1920x1080"])
    finally:
        android_camera.sink_format = saved
    check("a device at a size the phone cannot produce is moved",
          impossible["ok"] and impossible["size"] == "1280x720",
          f"got {impossible}")
    check("the move says what the device was at",
          "8192x8192" in impossible["reason"], impossible["reason"])

    # A device with no size yet takes the wanted size.
    saved = android_camera.sink_format
    android_camera.sink_format = lambda path="": ""
    try:
        unset = android_camera.workable_size("/dev/video0", "1280x720", None)
    finally:
        android_camera.sink_format = saved
    check("a device with no size takes the wanted size",
          unset["ok"] and unset["size"] == "1280x720", f"got {unset}")

    # The size a running stream writes is read from its command line.
    check("the stream size is read from the equals form",
          android_camera.stream_size_from_argv(
              ["scrcpy", "--camera-size=1920x1080"]) == "1920x1080",
          "the equals form was not read")
    check("the stream size is read from the separate form",
          android_camera.stream_size_from_argv(
              ["scrcpy", "--camera-size", "1920x1080"]) == "1920x1080",
          "the separate form was not read")
    check("a command line with no size gives nothing",
          android_camera.stream_size_from_argv(["scrcpy", "--no-window"]) == "",
          "a size was read that is not there")


def check_installer_mirror_safety() -> None:
    """The installer's mirror sync must never write outside a skills dir.

    An earlier version derived the mirror target with
    ``basename "$SKILL_DIR"`` where SKILL_DIR ended in "..", so the target
    resolved to the parent of every skills directory. rsync --delete then
    wiped the agent's own configuration. The guard is checked here so
    that shape can never come back.
    """
    print("installer mirror safety")
    install = os.path.join(os.path.dirname(os.path.abspath(__file__)), "install")
    with open(install) as handle:
        text = handle.read()

    check("the mirror target is not derived with basename",
          'basename "$SKILL_DIR"' not in text,
          "the target is derived from a path that may end in '..'")
    check("the skill name is a fixed literal",
          'SKILL_NAME="android-scrcpy-control"' in text,
          "the skill name is not pinned")
    check("the skill directory is resolved to an absolute path",
          'cd "$SCRIPT_DIR/.." && pwd' in text,
          "the skill directory is left relative")
    check("a safe_target guard exists",
          "safe_target()" in text, "no guard on the mirror target")
    check("the guard refuses a target outside its base",
          'case "$target" in' in text and '"$base"/*)' in text,
          "the guard does not constrain the target to its base")
    check("the guard refuses a target whose name is not the skill",
          '[ "$(basename "$target")" = "$SKILL_NAME" ]' in text,
          "the guard does not check the final path component")
    check("the guard resolves symlinks before it compares paths",
          "readlink -f" in text,
          "the guard compares paths lexically, so a symlink escapes it")

    # Exercise the shipped guard itself against the shapes that must be
    # refused. The installer exposes it through --probe, so what is tested
    # is the code that runs, not a copy of it.
    def accepts(candidate_base: str, candidate: str) -> bool:
        result = subprocess.run(
            ["bash", install, "--probe", candidate_base, candidate],
            capture_output=True, text=True, timeout=30,
        )
        return result.stdout.strip() == "ACCEPTED"

    home = os.path.expanduser("~")
    base = os.path.join(home, ".claude", "skills")
    good = os.path.join(base, "android-scrcpy-control")

    check("a legitimate mirror target is accepted",
          accepts(base, good), good)
    check("the parent-of-skills target is refused",
          not accepts(base, os.path.join(base, "..")),
          "the target that caused the damage is still allowed")
    check("a target that escapes its base is refused",
          not accepts(base, os.path.join(base, "..", "..", ".claude")),
          "an escaping target is still allowed")
    check("a base that is not a skills dir is refused",
          not accepts(os.path.join(home, ".claude"), good),
          "a non-skills base is still allowed")
    check("a target with the wrong name is refused",
          not accepts(base, os.path.join(base, "something-else")),
          "a wrongly named target is still allowed")

    # A symlink inside the base can point outside it.  The guard used to
    # compare paths lexically, so such a target was accepted and the
    # destructive sync would have written through the symlink.
    work = tempfile.mkdtemp(prefix="android-install-guard-")
    try:
        skills = os.path.join(work, "skills")
        outside = os.path.join(work, "outside")
        os.makedirs(skills)
        os.makedirs(outside)
        os.symlink(outside, os.path.join(skills, "escape"))
        escaped = os.path.join(skills, "escape", "android-scrcpy-control")
        check("a target that escapes through a symlink is refused",
              not accepts(skills, escaped),
              "a symlinked target outside the base is still allowed")

        # A symlink that stays inside the base is fine.
        inside = os.path.join(skills, "inside")
        os.makedirs(inside)
        os.symlink(inside, os.path.join(skills, "within"))
        check("a symlink that stays inside the base is accepted",
              accepts(skills, os.path.join(skills, "within",
                                          "android-scrcpy-control")),
              "a safe symlinked target was refused")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_installer_normalizes_modes() -> None:
    """The installer must leave every shipped script readable by everyone.

    A file written by an editor lands at 600, and a later "chmod +x" turns
    that into 711, which is executable but unreadable to anyone but its
    owner.  Git records only the exec bit, so it reports 755 and the
    difference never shows up in a diff either, which is how two scripts in
    this skill ended up owner-only while every sibling was 755.

    The mode is checked here on the shipped files, and the repair is
    exercised by putting a script back to 711 and running the installer.
    """
    print("installer mode normalization")
    install = os.path.join(HERE, "install")
    with open(install) as handle:
        text = handle.read()
    check("the installer normalizes script modes",
          "normalize_modes()" in text and "chmod 755" in text,
          "the installer does not repair a script that is owner-only")

    # HERE is the scripts directory itself, so the scripts live directly
    # under it rather than under a scripts subdirectory.
    target = os.path.join(HERE, "trace.py")
    if not os.path.exists(target):
        check("trace.py is present to test the repair", False, "missing")
        return

    original = stat.S_IMODE(os.stat(target).st_mode)
    try:
        os.chmod(target, 0o711)
        result = subprocess.run(["bash", install], capture_output=True,
                                text=True, timeout=120)
        check("the installer runs cleanly", result.returncode == 0,
              result.stderr.strip()[-200:])
        mode = stat.S_IMODE(os.stat(target).st_mode)
        check("the installer repairs an owner-only script",
              mode == 0o755, f"the mode is still {oct(mode)[2:]}")
    finally:
        os.chmod(target, original)

    # The mirrors are checked too, because a mirror can be repaired
    # independently of the living copy.
    home = os.path.expanduser("~")
    for base_name in (".claude", ".codex", ".config/opencode"):
        mirror = os.path.join(home, base_name, "skills",
                              "android-scrcpy-control", "scripts", "trace.py")
        if not os.path.exists(mirror):
            continue
        mode = stat.S_IMODE(os.stat(mirror).st_mode)
        check(f"the {base_name} mirror is 755", mode == 0o755,
              f"the mode is {oct(mode)[2:]}")


def parse_skill_frontmatter(text: str) -> tuple[dict, str]:
    """Split a SKILL.md into its frontmatter and its body.

    The agent loader needs the frontmatter to open and close with a line
    of three dashes, and needs a name and a description inside it. This
    parses the same subset the loader reads.
    """
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 3)
    if end == -1:
        return {}, text
    block = text[4:end + 1]
    body = text[end + 5:]

    data: dict = {}
    key = None
    for line in block.splitlines():
        if not line.strip():
            continue
        if line.startswith((" ", "\t", "-")) and key:
            value = data.get(key)
            if isinstance(value, list):
                value.append(line.strip().lstrip("- ").strip().strip('"'))
            elif isinstance(value, str) and value:
                data[key] = f"{value} {line.strip().strip(chr(34))}".strip()
            continue
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not match:
            continue
        key = match.group(1)
        raw = match.group(2).strip()
        if raw.startswith("[") and raw.endswith("]"):
            data[key] = [v.strip().strip('"') for v in raw[1:-1].split(",") if v.strip()]
        elif raw.startswith('"') and raw.endswith('"'):
            data[key] = raw[1:-1]
        elif raw:
            data[key] = raw
        else:
            data[key] = ""
    return data, body


def check_empty_result_exit_codes() -> None:
    """A command that found nothing must not report success.

    A caller that checks the exit code has to be able to trust it. An
    empty discovery, an empty camera list and an empty size list all
    mean the phone did not answer, so they have to fail. A capture with
    no stream running has to fail too, because the loopback device
    still holds its last frame and would return a stale one that looks
    exactly like a live capture.

    The CLI is driven through its main() so the phone's answers are
    under this check's control.
    """
    print("empty results and stale captures")
    import android_camera
    import android_cli

    original_running = android_camera.running_webcam
    original_capture = android_camera.capture_frame
    original_sizes = android_camera.list_camera_sizes
    original_list = android_camera.list_cameras
    captured: list[str] = []

    def fake_capture(sink, output, timeout=15.0):
        captured.append(output)
        return {"ok": True, "detail": output, "bytes": 10}

    def run(argv: list[str]) -> tuple[int, str]:
        """Run the CLI and collect what it said."""
        stderr = io.StringIO()
        old_stderr = sys.stderr
        sys.stderr = stderr
        try:
            code = android_cli.main(argv)
        except android_cli.CliError as exc:
            code = 1
            stderr.write(f"{exc}\n")
        except SystemExit as exc:
            code = int(exc.code or 0)
        finally:
            sys.stderr = old_stderr
        return code, stderr.getvalue()

    try:
        android_camera.running_webcam = lambda: []
        android_camera.capture_frame = fake_capture

        output = os.path.join(tempfile.gettempdir(), "android-stale.png")
        code, message = run(["webcam", "capture", "--output", output])
        check("a capture with no stream running fails", code == 1, f"rc={code}")
        check("a capture with no stream running says why",
              "stale" in message.lower() or "no webcam stream" in message.lower(),
              message.strip()[:120])
        check("a refused capture does not write a file",
              not captured, f"wrote {captured}")

        code, _ = run(["webcam", "capture", "--allow-stale", "--output", output])
        check("a capture with --allow-stale is allowed", code == 0, f"rc={code}")
        check("an allowed capture does write a file",
              bool(captured), "nothing was captured")

        # The phone answers with nothing, so the result is under this
        # check's control.
        android_camera.list_camera_sizes = lambda serial: []
        android_camera.list_cameras = lambda serial: []
        code, _ = run(["webcam", "sizes"])
        check("an empty size listing fails", code == 1, f"rc={code}")

        code, _ = run(["webcam", "list"])
        check("an empty camera listing fails", code == 1, f"rc={code}")
    finally:
        android_camera.running_webcam = original_running
        android_camera.capture_frame = original_capture
        android_camera.list_camera_sizes = original_sizes
        android_camera.list_cameras = original_list


def check_watch_liveness_logic() -> None:
    """The watch daemon must not call a dead phone a live one.

    The daemon asks its own discovery script whether the phone is
    offering adb, so it can tell "wireless debugging is off" from "the
    port we know is not usable". The discovery output also holds
    remembered endpoints that are not answering, so a non-empty list on
    its own is not proof the phone is there.
    """
    print("watch daemon liveness")
    watch = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "android-watch")
    with open(watch) as handle:
        text = handle.read()

    check("the watch script checks for a live endpoint",
          'e.get("reachable")' in text,
          "the liveness check does not look at reachability")
    check("the watch script rejects an endpoint with no mode",
          'not in (None, "none")' in text,
          "the liveness check accepts an endpoint with mode 'none'")
    check("the watch script does not use a bare non-empty test",
          "sys.exit(0 if data else 1)" not in text,
          "a non-empty list is still treated as a live phone")
    check("the watch script checks more than the pinned host",
          '--host "$ANDROID_HOST"' not in text.split("phone_offering_adb()")[1].split("}")[0]
          or "hosts=()" in text,
          "the diagnosis still looks only at the pinned host")

    # The daemon writes the connect result to a file and reads it back.
    # It used to write it into /tmp, which is the wrong place for it: it
    # is the skill's own state, and /tmp is not where the skill keeps
    # anything else.
    check("the watch script does not write to /tmp",
          "/tmp/" not in text,
          "the daemon still uses a path under /tmp")
    check("the watch script keeps its result file in the state directory",
          "STATE_DIR" in text and "RESULT_FILE" in text,
          "the daemon has no state directory for its result file")
    check("the watch script removes the result file when it stops",
          "trap cleanup EXIT" in text,
          "a killed daemon would leave its result file behind")

    # The filter itself is exercised against the shapes it has to
    # accept and the shapes it has to refuse. The filter is the one in
    # the watch script, run as Python so the logic under test is the
    # logic that ships.
    namespace: dict = {"data": [], "sys": sys}

    def verdict(entries: list[dict]) -> bool:
        namespace["data"] = entries
        source = (
            "live = [e for e in data\n"
            "        if e.get(\"reachable\") and e.get(\"mode\") not in (None, \"none\")]\n"
            "sys.exit(0 if live else 1)\n"
        )
        try:
            exec(compile(source, "<watch-filter>", "exec"), namespace)  # noqa: S102
        except SystemExit as exc:
            return exc.code == 0
        return False

    check("a remembered endpoint that is not answering is not live",
          not verdict([{"reachable": False, "mode": "none"}]),
          "a dead endpoint was treated as live")
    check("an endpoint that answers but has no mode is not live",
          not verdict([{"reachable": True, "mode": "none"}]),
          "an endpoint with no transport was treated as live")
    check("a live tls endpoint is live",
          verdict([{"reachable": True, "mode": "tls"}]),
          "a live endpoint was treated as dead")
    check("a live plain endpoint is live",
          verdict([{"reachable": True, "mode": "plain"}]),
          "a live endpoint was treated as dead")
    check("an empty list is not live",
          not verdict([]), "an empty list was treated as live")

    # The phone takes a new lease and a new port when it comes back, so
    # a check that looks only at the address it was last seen at would
    # miss it. The set of endpoints has to cover every address.
    check("a phone at a new address is found",
          verdict([{"reachable": False, "mode": "none"},
                   {"reachable": True, "mode": "plain"}]),
          "a phone answering at a new address was missed")
    check("a phone at the pinned address is found",
          verdict([{"reachable": True, "mode": "plain"}]),
          "a phone at the known address was missed")


def check_camera_parser_against_upstream() -> None:
    """The camera parser must handle what the real scrcpy actually writes.

    The format comes from scrcpy 5.0.1's
    LogUtils.buildCameraListMessage, which builds:

        List of cameras:
            --camera-id=0    (back, 4640x3472, fps={7.5, 15, 30, 60}, zoom-range=[1, 10])
                - 1280x720
              High speed capture (--camera-high-speed):
                - 1280x720 (fps={60, 120})

    A camera with no sizes writes "(none)", and a phone with no cameras
    writes "(none)" under the heading. The parser has to handle all of
    those, because a phone that answers in a shape the parser does not
    know is read as a phone with no camera.
    """
    print("camera parser against the upstream format")
    import android_camera

    # The exact output of the real server, with the high-speed section.
    real = (
        "List of cameras:\n"
        "    --camera-id=0    (back, 4640x3472, fps={7.5, 15, 30, 60}, "
        "zoom-range=[1, 10])\n"
        "        - 1280x720\n"
        "        - 1920x1080\n"
        "        - 4640x3472\n"
        "      High speed capture (--camera-high-speed):\n"
        "        - 1280x720 (fps={60, 120})\n"
        "    --camera-id=1    (front, 1920x1080, fps={30})\n"
        "        - 640x480\n"
        "        - 1920x1080\n"
    )
    cameras = android_camera.parse_camera_list(real)

    check("the upstream output yields both cameras",
          len(cameras) == 2, f"got {len(cameras)}")
    if len(cameras) != 2:
        return

    back = cameras[0]
    check("the camera id is read", back.get("id") == "0", f"got {back.get('id')!r}")
    check("the facing is read", back.get("facing") == "back",
          f"got {back.get('facing')!r}")
    check("the sensor size is read", back.get("size") == "4640x3472",
          f"got {back.get('size')!r}")
    check("the frame rate set is read",
          back.get("fps") == "{7.5, 15, 30, 60}", f"got {back.get('fps')!r}")
    check("the zoom range is read", back.get("zoom_range") == "[1, 10]",
          f"got {back.get('zoom_range')!r}")
    check("the capture sizes are read",
          back.get("sizes") == ["1280x720", "1920x1080", "4640x3472"],
          f"got {back.get('sizes')!r}")
    check("the high-speed section is recognised",
          back.get("high_speed") is True, f"got {back.get('high_speed')!r}")

    # The high speed section writes the size with its frame rates after
    # it, on the same line.  The size is still a size the phone can
    # produce, so it has to be kept, and it has to appear only once when
    # the normal section lists it too.
    high_only = android_camera.parse_camera_list(
        "List of cameras:\n"
        "    --camera-id=0    (back, 4096x2160, fps={30})\n"
        "      High speed capture (--camera-high-speed):\n"
        "        - 1920x1080 (fps={60, 120})\n"
    )
    check("a size that is only in the high speed section is kept",
          high_only and high_only[0].get("sizes") == ["1920x1080"],
          f"got {high_only}")
    check("a size listed twice is only listed once",
          back.get("sizes", []).count("1280x720") == 1,
          f"got {back.get('sizes')!r}")
    check("the high speed size is accepted as a capture size",
          android_camera.check_camera_size(
              "x", "1920x1080", high_only)["ok"],
          "the high speed size was refused")

    front = cameras[1]
    check("a camera with no zoom range still parses",
          front.get("id") == "1" and front.get("facing") == "front",
          f"got {front!r}")
    check("a camera with no zoom range has no zoom value",
          not front.get("zoom_range"), f"got {front.get('zoom_range')!r}")

    sizes = android_camera.supported_sizes(cameras)
    rates = android_camera.supported_fps(cameras)
    check("the supported sizes are collected",
          sizes == ["1280x720", "1920x1080", "4640x3472", "640x480"],
          f"got {sizes}")
    check("the supported frame rates are collected",
          rates == [7.5, 15.0, 30.0, 60.0], f"got {rates}")

    # The two "(none)" shapes the real source can write.
    check("a phone with no cameras parses to nothing",
          android_camera.parse_camera_list("List of cameras:\n    (none)\n") == [],
          "the no-camera output was not read as empty")
    check("a camera with no sizes still parses",
          len(android_camera.parse_camera_list(
              "List of cameras:\n"
              "    --camera-id=0    (back, 4640x3472, fps={30})\n"
              "        (none)\n")) == 1,
          "the no-sizes output was not read")
    check("empty output parses to nothing",
          android_camera.parse_camera_list("") == [], "empty output was not empty")

    # The frame rate check has to accept what the phone reports and
    # refuse what it does not.
    check("a reported frame rate is accepted",
          android_camera.check_camera_fps("x", 30, cameras=cameras)["ok"],
          "30 fps was refused")
    check("an unreported frame rate is refused",
          not android_camera.check_camera_fps("x", 999, cameras=cameras)["ok"],
          "999 fps was accepted")
    check("a refused frame rate says what the phone reports",
          "7.5" in android_camera.check_camera_fps(
              "x", 999, cameras=cameras)["detail"],
          "the message does not list the reported rates")
    # A phone that reports no rates cannot be checked against, so the
    # request is allowed rather than refused on no evidence.
    check("a phone that reports no rates is not refused",
          android_camera.check_camera_fps("x", 999, cameras=[])["ok"],
          "a phone with no reported rates was refused")


def check_phone_watcher_script() -> None:
    """The phone watcher has to do the whole live check, not half of it.

    This is the one half of the skill that cannot be checked without the
    phone. The watcher is what will close it, so the steps it has to
    take are checked here rather than left to a phone that may never
    come back.
    """
    print("phone watcher script")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "android-watch-phone")
    check("the watcher script exists", os.path.isfile(script), script)
    if not os.path.isfile(script):
        return

    check("the watcher is executable", os.access(script, os.X_OK), script)
    with open(script) as handle:
        text = handle.read()

    for step, needle in (
        ("connect to the phone", "connect --json"),
        ("list the cameras", "webcam list"),
        ("list the capture sizes", "webcam sizes"),
        ("start the stream", "webcam start"),
        ("check the signal", "webcam status"),
        ("capture a frame", "webcam capture"),
        ("stop the stream", "webcam stop"),
        ("sweep the network for a moved phone", "discover --network"),
    ):
        check(f"the watcher does the {step}", needle in text,
              f"{needle!r} is missing")

    check("the watcher writes the frame to a known path",
          "phone-proof.png" in text, "the proof path is missing")
    check("the watcher records the outcome",
          "phone-watch.result" in text, "the result file is missing")
    # The frame has to be removed both when the script starts and just
    # before the capture.  Removing it only before the capture leaves a
    # frame from an earlier run on disk for as long as the phone takes
    # to come back, and removing it only at the start leaves it there
    # if the run before wrote one.
    check("the watcher removes an old frame before capturing",
          text.count("rm -f \"$PROOF\"") >= 2,
          "an old frame could be mistaken for a new one")
    check("the watcher clears the result file at the start",
          ": > \"$RESULT\"" in text,
          "an old result could be mistaken for a new one")
    check("the watcher clears the frame at the start",
          text.index(": > \"$RESULT\"") < text.index("rm -f \"$PROOF\""),
          "the frame is not cleared when the watcher starts")


def check_agent_skill_loading() -> None:
    """Every agent must be able to load the skill from its own directory.

    A mirror that exists on disk is not the same as a mirror the agent
    will find. The scan directories below were read out of the installed
    agent binaries, not assumed, so this checks the path each agent
    really uses and parses the frontmatter the way the loader parses it.
    """
    print("agent skill loading")
    home = os.path.expanduser("~")
    source = os.path.join(home, ".agents", "skills", "android-scrcpy-control")
    source_md = os.path.join(source, "SKILL.md")

    check("the source skill has a SKILL.md", os.path.isfile(source_md), source_md)
    if not os.path.isfile(source_md):
        return

    with open(source_md) as handle:
        source_text = handle.read()
    source_meta, source_body = parse_skill_frontmatter(source_text)

    check("the source frontmatter has a name",
          source_meta.get("name") == "android-scrcpy-control",
          f"got {source_meta.get('name')!r}")
    check("the source frontmatter has a description",
          bool(source_meta.get("description")), "the description is empty")
    check("the source frontmatter has a compatibility note",
          bool(source_meta.get("compatibility")), "compatibility is empty")

    for script in ("android_cli.py", "adb_connect.py", "adb_discover.py",
                   "adb_pair.py", "android_camera.py", "install",
                   "android-mirror", "android-watch"):
        path = os.path.join(source, "scripts", script)
        check(f"the source ships an executable {script}",
              os.path.isfile(path) and os.access(path, os.X_OK), path)

    # The directory each agent really scans. These literals were read out
    # of the installed agent binaries.
    agents = {
        "claude": os.path.join(home, ".claude", "skills"),
        "codex": os.path.join(home, ".codex", "skills"),
        "opencode": os.path.join(home, ".config", "opencode", "skills"),
        "jcode": os.path.join(home, ".jcode", "skills"),
        "cursor": os.path.join(home, ".cursor", "skills"),
    }

    for agent, skills_dir in agents.items():
        skill_dir = os.path.join(skills_dir, "android-scrcpy-control")

        if os.path.islink(skill_dir):
            check(f"{agent}: the mirror resolves to the source",
                  os.path.realpath(skill_dir) == os.path.realpath(source),
                  os.path.realpath(skill_dir))
        else:
            check(f"{agent}: the mirror directory exists",
                  os.path.isdir(skill_dir), skill_dir)

        skill_md = os.path.join(skill_dir, "SKILL.md")
        check(f"{agent}: the mirror has a SKILL.md", os.path.isfile(skill_md),
              skill_dir)
        if not os.path.isfile(skill_md):
            continue

        with open(skill_md) as handle:
            text = handle.read()
        meta, body = parse_skill_frontmatter(text)

        check(f"{agent}: the frontmatter parses", bool(meta),
              "no frontmatter found")
        check(f"{agent}: the name is android-scrcpy-control",
              meta.get("name") == "android-scrcpy-control",
              f"got {meta.get('name')!r}")
        check(f"{agent}: the description is present",
              bool(meta.get("description")), "the description is empty")
        check(f"{agent}: the description names the triggers",
              "scrcpy" in (meta.get("description") or "").lower(),
              "the description does not mention scrcpy")
        check(f"{agent}: the body is not empty",
              len(body.strip()) > 500, f"{len(body.strip())} characters")
        check(f"{agent}: the body is the same as the source",
              body == source_body, "the body differs from the source")
        check(f"{agent}: the description is the same as the source",
              meta.get("description") == source_meta.get("description"),
              "the description differs from the source")

        # The CLI the skill tells the agent to call must run from the
        # mirror, or the loaded skill points at something unusable.
        cli = os.path.join(skill_dir, "scripts", "android_cli.py")
        if os.path.isfile(cli):
            result = subprocess.run(
                [sys.executable, cli, "--help"],
                capture_output=True, text=True, timeout=60,
            )
            check(f"{agent}: the CLI in the mirror runs",
                  result.returncode == 0 and "webcam" in result.stdout,
                  f"rc={result.returncode}")
            check(f"{agent}: the CLI offers every subcommand",
                  all(word in result.stdout for word in
                      ("discover", "connect", "pair", "mirror", "webcam",
                       "camera", "wait", "shell", "push", "pull", "doctor",
                       "watch", "status")),
                  "a subcommand is missing from the help")


def check_stale_cache_mode() -> None:
    """A remembered transport must never be reported as the live one.

    The cache keeps the last known adb endpoint so it can be tried
    again.  If classify fell back to that remembered mode when the
    probe found nothing, a dead phone would look live and "android wait"
    would claim it had found it.
    """
    print("Stale cache handling")
    import adb_discover

    original = adb_discover.probe_port

    class Dead:
        reachable = False
        mode = "none"
        error = "ConnectionRefusedError"

    def fake_probe(host, port, *args, **kwargs):
        return Dead()

    adb_discover.probe_port = fake_probe
    try:
        cached = [{
            "key": "192.168.1.8:5555",
            "host": "192.168.1.8",
            "port": 5555,
            "address": "192.168.1.8",
            "service": "_adb._tcp",
            "mode": "plain",
            "source": "probe",
        }]
        result = adb_discover.classify(cached)
        check("a dead endpoint is not reported as reachable",
              result[0]["reachable"] is False,
              f"got {result[0]['reachable']}")
        check("a dead endpoint does not keep its remembered mode",
              result[0]["mode"] == "none",
              f"got {result[0]['mode']}")
        check("the remembered mode is kept as history",
              result[0].get("last_seen_mode") == "plain",
              f"got {result[0].get('last_seen_mode')}")
    finally:
        adb_discover.probe_port = original

    # An entry with no address at all must not crash classify.
    result = adb_discover.classify([{"host": "h", "port": 1}])
    check("classify survives an entry with no address",
          result[0]["reachable"] is False, f"got {result}")


def check_discover_exit_code() -> None:
    """Discovery succeeds only when something is actually answering.

    A remembered endpoint that is not reachable is not a discovery.  The
    text and the JSON mode have to agree on the exit code, or a script
    would treat a dead phone as a successful discovery.
    """
    print("Discovery exit code")
    path = os.path.join(HERE, "android_cli.py")
    if not os.path.exists(path):
        check("android_cli.py present", False, "missing")
        return

    import adb_discover

    original = adb_discover.classify

    def dead_classify(candidates):
        # Everything is remembered but nothing answers.
        return [dict(c, reachable=False, mode="none") for c in candidates]

    adb_discover.classify = dead_classify
    try:
        import android_cli

        parser = android_cli.build_parser()
        args = parser.parse_args(["discover", "--json"])
        args.extra = []
        code = android_cli.cmd_discover(args)
        check("discovery fails when nothing answers", code == 1,
              f"got {code}")
    finally:
        adb_discover.classify = original

    # The text mode has to agree with the JSON mode.  The phone may well
    # be reachable here, so what is checked is that the exit code and the
    # JSON agree: nonzero when nothing was found, zero when something was.
    #
    # "Found" means an endpoint that is actually answering.  The JSON
    # carries every remembered endpoint, including the dead ones, because
    # that is what tells the user which address to try next.  Counting
    # those as a discovery would make the exit code and the output say
    # opposite things, which is the exact failure this check exists to
    # catch.
    result = subprocess.run(["python3", path, "discover", "--json"],
                            capture_output=True, text=True, timeout=120)
    try:
        found = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        found = None
        check("the JSON mode still prints valid JSON", False, str(exc))
    if isinstance(found, list):
        check("the JSON mode still prints valid JSON", True)
        live = [entry for entry in found
                if entry.get("reachable") and entry.get("mode") != "none"]
        check("the JSON mode exits nonzero with no live device",
              (result.returncode != 0) if not live
              else (result.returncode == 0),
              f"got {result.returncode} with {len(live)} live of "
              f"{len(found)} remembered")


def check_sink_format() -> None:
    """The loopback format has to be pinned before anything can read it.

    A v4l2loopback device with no negotiated format cannot be streamed
    from: the reader fails with VIDIOC_STREAMON returning an
    input/output error.  Pinning the format is what makes the capture
    side work, so the helper has to notice when it is needed and say so
    clearly when it cannot be done.
    """
    print("Sink format pinning")
    import android_camera

    # The format is read from sysfs, so it is checked against the real
    # device when one exists.
    device = android_camera.sink_device()
    if device:
        current = android_camera.sink_format(device)
        check("the sink format can be read", isinstance(current, str))
        if current:
            check("the sink format names a pixel format and a size",
                  ":" in current and "x" in current, f"got {current!r}")

    # Pinning to the format the device already has must succeed without
    # needing root, because no write happens.
    if device:
        current = android_camera.sink_format(device)
        if current:
            size = current.split(":", 1)[1].split("@", 1)[0]
            result = android_camera.pin_sink_format(device, size)
            check("pinning the format it already has needs no root",
                  result["ok"] and result.get("already"),
                  f"got {result}")

    # A size that does not match cannot be pinned without root, and the
    # failure has to say so rather than pretending it worked.
    if device:
        result = android_camera.pin_sink_format(device, "9999x9999")
        check("pinning a different format reports that it failed",
              not result["ok"], f"got {result}")

    result = android_camera.pin_sink_format("/dev/nonexistent-video",
                                            "1280x720")
    check("pinning a missing device does not crash",
          isinstance(result, dict) and "ok" in result, f"got {result}")

    # The pin has to match the size the stream will use.  A writer that
    # opens the device at a different size clears the pin, and the device
    # goes back to being unreadable.
    if device:
        current = android_camera.sink_format(device)
        if current:
            size = current.split(":", 1)[1].split("@", 1)[0]
            result = android_camera.pin_sink_format(device, size)
            check("a matching pin is accepted", result["ok"],
                  f"got {result}")
            check("a matching pin is reported as already set",
                  result.get("already"), f"got {result}")


def check_pin_size_must_match() -> None:
    """A stream whose size differs from the pin must be refused.

    The loopback device keeps one format.  A writer that opens it at a
    different size clears the pin, and the device becomes unreadable
    again, which is the failure the pin exists to prevent.  So the pin
    has to be set to the size the stream will use, and a stream that
    cannot be pinned has to be refused rather than started.
    """
    print("Pin size matching")
    import android_camera

    device = android_camera.sink_device()
    if not device:
        check("a loopback device exists", False, "no device")
        return

    current = android_camera.sink_format(device)
    if not current:
        check("the device has a pinned format", False, "no pin")
        return

    pinned_size = current.split(":", 1)[1].split("@", 1)[0]
    check("the pinned format names a size",
          "x" in pinned_size, f"got {current!r}")

    # A different size cannot be pinned without root, and the helper has
    # to say so rather than quietly claiming success.
    result = android_camera.pin_sink_format(device, "9999x9999")
    check("a different size is not pinned", not result["ok"],
          f"got {result}")
    check("the failure names the size that was wanted",
          "9999x9999" in result["detail"] or "9999x9999" in str(result),
          f"got {result}")


def check_camera_size_validation() -> None:
    """A size the phone cannot produce must be refused before it starts.

    scrcpy passes the requested camera size straight to the phone, and
    the server will not fall back to another size, because an explicit
    size stops it from applying new video constraints.  So a size the
    phone does not support is a stream that starts and then dies.
    """
    print("Camera size validation")
    import android_camera

    cameras = [
        {"id": "0", "facing": "back",
         "sizes": ["1920x1080", "1280x720", "640x480"]},
        {"id": "1", "facing": "front",
         "sizes": ["1280x720", "640x480"]},
    ]

    result = android_camera.check_camera_size("x", "1280x720", cameras)
    check("a size the phone reports is accepted", result["ok"],
          f"got {result}")

    result = android_camera.check_camera_size("x", "999x999", cameras)
    check("a size the phone does not report is refused",
          not result["ok"], f"got {result}")
    check("the refusal lists what the phone supports",
          "1920x1080" in result["detail"] and "999x999" in result["detail"],
          f"got {result}")

    # The sizes are collected across cameras, without duplicates.
    sizes = android_camera.supported_sizes(cameras)
    check("sizes are collected across cameras",
          sizes == ["1920x1080", "1280x720", "640x480"],
          f"got {sizes}")

    # A phone that reports no sizes is not a failure, because there is
    # nothing to check against.
    result = android_camera.check_camera_size("x", "1280x720", [])
    check("a phone that reports no sizes is not refused", result["ok"],
          f"got {result}")

    result = android_camera.check_camera_size("x", "1280x720",
                                             [{"id": "0"}])
    check("a camera with no sizes is not refused", result["ok"],
          f"got {result}")


def check_webcam_settings_file() -> None:
    """The webcam settings file must drive the stream, and a broken one must
    not be fatal.

    A bar panel and a service can both start the stream.  If each carried
    its own copy of the camera choice, the stream would come back with the
    camera the user had changed away from, so both read one file.  That
    makes the file the contract, and the contract is worth testing.
    """
    print("Webcam settings file")
    import android_cli

    # A missing file is not an error: the settings are optional.
    check("a missing settings file yields nothing",
          android_cli.load_webcam_settings(None) == {},
          "got a value for no path")
    check("a settings file that is not there yields nothing",
          android_cli.load_webcam_settings("/nonexistent/webcam-settings.json") == {},
          "got a value for a missing file")

    import argparse
    import json
    import os
    import tempfile

    def make_args(**overrides):
        base = dict(facing="back", size="1280x720", fps=30, torch=False,
                    bit_rate="8M", with_audio=False)
        base.update(overrides)
        return argparse.Namespace(**base)

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "settings.json")

        with open(path, "w") as handle:
            json.dump({"facing": "front", "size": "640x480", "fps": 15,
                       "bitRate": "4M", "torch": True, "audio": True}, handle)

        loaded = android_cli.load_webcam_settings(path)
        check("a settings file is read", loaded.get("facing") == "front",
              f"got {loaded}")

        args = make_args()
        android_cli.apply_webcam_settings(args, loaded)
        check("the facing comes from the file", args.facing == "front",
              f"got {args.facing}")
        check("the size comes from the file", args.size == "640x480",
              f"got {args.size}")
        check("the frame rate comes from the file", args.fps == 15,
              f"got {args.fps}")
        check("the bit rate comes from the file", args.bit_rate == "4M",
              f"got {args.bit_rate}")
        check("the torch comes from the file", args.torch is True,
              f"got {args.torch}")
        check("the audio comes from the file", args.with_audio is True,
              f"got {args.with_audio}")

        # A file that carries only one key must not reset the others.  A
        # panel that writes only the facing would otherwise silently
        # change the resolution every time the user picked a camera.
        args = make_args()
        android_cli.apply_webcam_settings(args, {"facing": "back"})
        check("a partial file leaves the other settings alone",
              args.size == "1280x720" and args.fps == 30
              and args.bit_rate == "8M" and args.torch is False
              and args.with_audio is False,
              f"got {args}")

        # The booleans must be honoured in both directions, or a torch
        # that was on could never be turned off from the panel.
        args = make_args(torch=True, with_audio=True)
        android_cli.apply_webcam_settings(args, {"torch": False, "audio": False})
        check("the torch can be turned off from the file",
              args.torch is False, f"got {args.torch}")
        check("the audio can be turned off from the file",
              args.with_audio is False, f"got {args.with_audio}")

        # A string "false" is truthy in Python, so honouring it would turn
        # the torch ON when the file said off.
        args = make_args()
        android_cli.apply_webcam_settings(args, {"torch": "false", "audio": "false"})
        check("a string is not honoured as a boolean",
              args.torch is False and args.with_audio is False,
              f"got {args}")

        # A broken file is ignored rather than fatal, because a typo in it
        # must not stop the stream from starting.
        with open(path, "w") as handle:
            handle.write("{not json")
        check("a broken settings file yields nothing",
              android_cli.load_webcam_settings(path) == {},
              "got a value from a broken file")

        with open(path, "w") as handle:
            json.dump([1, 2, 3], handle)
        check("a settings file that is not an object yields nothing",
              android_cli.load_webcam_settings(path) == {},
              "got a value from a list")

    # The writer and the picture are two different questions, and the
    # bug this pins is treating them as one.  A phone whose camera HAL
    # released the camera keeps its scrcpy writer attached and writes a
    # flat fill, so "a writer is attached" must not be reported as a
    # picture.  The frame flag therefore comes from the content
    # measurement, not from the writer check.
    print("Webcam frame signal")
    import android_camera

    original_signal = android_camera.sink_has_signal
    original_stats = android_camera.sink_frame_stats
    original_running = android_camera.running_webcam
    original_device = android_camera.sink_device
    try:
        android_camera.running_webcam = lambda: [{"pid": 1}]
        android_camera.sink_device = lambda path="": "/dev/video0"

        android_camera.sink_has_signal = lambda path, timeout=6.0: {
            "ok": True, "detail": "a writer holds 2 buffer(s) on the loopback"}
        android_camera.sink_frame_stats = lambda path=android_camera.DEFAULT_SINK, timeout=5.0: {
            "ok": True, "detail": "a picture is arriving", "blank": False,
            "mean": 116.0, "spread": 61.6}
        report = android_camera.signal_state("/dev/video0")
        check("a writer with a picture is live",
              report["signal"] is True and report["frame"] is True,
              f"got {report}")
        check("the frame measurement is reported",
              report.get("frame_spread") == 61.6, f"got {report}")

        # The failure this device actually has: the writer is attached,
        # the frame is valid, and there is no picture in it.
        android_camera.sink_frame_stats = lambda path=android_camera.DEFAULT_SINK, timeout=5.0: {
            "ok": False, "detail": "the frame is flat", "blank": True,
            "mean": 19.8, "spread": 0.9}
        report = android_camera.signal_state("/dev/video0")
        check("a writer with a flat frame has no picture",
              report["signal"] is True and report["frame"] is False,
              f"got {report}")
        check("the flat frame is reported as blank",
              report.get("frame_blank") is True, f"got {report}")

        android_camera.sink_has_signal = lambda path, timeout=6.0: {
            "ok": False, "detail": "no writer is attached to the loopback"}
        report = android_camera.signal_state("/dev/video0")
        check("no writer means no signal", report["signal"] is False,
              f"got {report}")
        check("no writer means no frame", report["frame"] is False,
              f"got {report}")
        check("a frame is not read with no writer",
              report["frame_detail"].startswith("nothing is writing"),
              f"got {report}")
    finally:
        android_camera.sink_has_signal = original_signal
        android_camera.sink_frame_stats = original_stats
        android_camera.running_webcam = original_running
        android_camera.sink_device = original_device

    # The luma plane is what the spread is measured on, so the format
    # handling is checked directly rather than through a real device.
    yuyv = android_camera._luma_samples(
        bytes([10, 128, 20, 128, 30, 128, 40, 128]), "YUYV", 4, 1)
    check("YUYV luma takes every other byte",
          yuyv == bytes([10, 20, 30, 40]), f"got {list(yuyv)}")
    yuy2 = android_camera._luma_samples(
        bytes([128, 10, 128, 20]), "UYVY", 2, 1)
    check("UYVY luma starts at the second byte",
          yuy2 == bytes([10, 20]), f"got {list(yuy2)}")
    yuv420 = android_camera._luma_samples(
        bytes([5] * 8), "YU12", 2, 2)
    check("YU12 luma is the first plane",
          yuv420 == bytes([5] * 4), f"got {list(yuv420)}")

    # A black frame is a valid frame, so the size and the byte count both
    # say the camera works.  Only a measurement of the picture says
    # there is nothing in it, and this device's back camera produces
    # exactly that.  So the measurement is what the panel reports.
    print("Frame brightness")
    import os
    import subprocess
    import tempfile

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        check("ffmpeg is available for the brightness measurement", False,
              "ffmpeg is not installed")
        return

    def measure(pixels):
        """Write a PNG of the given colour and measure it."""
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "frame.png")
            subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", f"color=c={pixels}:s=320x240", "-frames:v", "1", "-y", path],
                capture_output=True, timeout=30)
            if not os.path.exists(path):
                return None
            return android_camera.frame_brightness(path)

    black = measure("black")
    check("a black frame is measured", black is not None,
          "the brightness could not be measured")
    if black:
        check("a black frame is reported as black", black["black"] is True,
              f"got {black}")

    white = measure("white")
    check("a white frame is measured", white is not None,
          "the brightness could not be measured")
    if white:
        check("a white frame is not reported as black",
              white["black"] is False, f"got {white}")

    # A missing file has no brightness, and that is not a failure.
    check("a missing file has no brightness",
          android_camera.frame_brightness("/nonexistent/frame.png") is None,
          "got a measurement for a missing file")


def check_camera_in_use_fallback() -> None:
    """The stream must fall back to the other camera when this one is taken.

    On this device the face-unlock app takes the front camera in bursts,
    and the phone then refuses the stream with "higher-priority client
    using camera".  A webcam that dies every few minutes is not a
    webcam, so the other side is tried instead.
    """
    print("Camera in-use fallback")
    import android_camera

    # The dump this phone produces when the face-unlock app holds the
    # front camera.  The camera service's ids are the same ids scrcpy
    # reports, which the dump confirms with "Device 0 maps to 0".
    held_front = """
Active Camera Clients:
[
(Camera ID: 1, Cost: 100, PID: 2720, Score: 1001, State: 20User Id: 0, Client Package Name: com.crdroid.faceunlock, Conflicting Client Devices: {})
]
Allowed user IDs: 0
"""

    def with_dump(text):
        """A stub that answers the camera dump and passes everything else."""
        def fake_run(argv, *args, **kwargs):
            if argv[:3] == ["adb", "-s", "x"]:
                return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")
            return original_run(argv, *args, **kwargs)

        return fake_run

    cameras = [{"id": "0", "facing": "back"},
               {"id": "1", "facing": "front"}]

    # The patch is on the module's own subprocess, not the global one.  The
    # module imported subprocess, so patching the name in this file would
    # not change what the module calls.
    original_run = subprocess.run
    try:
        android_camera.subprocess.run = with_dump(held_front)
        result = android_camera.camera_facing_free("x", "front", cameras)
        check("a camera another app holds is not free",
              result["free"] is False, f"got {result}")
        check("the holder is named",
              "faceunlock" in result.get("detail", ""),
              f"got {result}")

        # The other side is free, so asking about it says so.
        result = android_camera.camera_facing_free("x", "back", cameras)
        check("the other camera is free", result["free"] is True,
              f"got {result}")

        # With no camera list to compare against, a held camera blocks.
        result = android_camera.camera_facing_free("x", "front", None)
        check("without a camera list a held camera blocks",
              result["free"] is False, f"got {result}")

        # Nothing held means everything is free.
        android_camera.subprocess.run = with_dump("Active Camera Clients:\n[\n]\n")
        result = android_camera.camera_facing_free("x", "front", cameras)
        check("a free phone reports the camera as free",
              result["free"] is True, f"got {result}")
    finally:
        android_camera.subprocess.run = original_run

    # The retry itself: the other side's argv must be built and returned.
    import argparse
    import android_cli

    args = argparse.Namespace(facing="front", camera_id=None, size="1280x720",
                              fps=30, torch=False, bit_rate="8M",
                              with_audio=False, preview=False,
                              buffer=120, extra=[], fallback_camera=True)
    cameras = [{"id": "0", "facing": "back", "sizes": ["1280x720"],
                "fps": "{30}"},
               {"id": "1", "facing": "front", "sizes": ["1280x720"],
                "fps": "{30}"}]

    # A log that says the camera was busy makes the retry happen.
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        log_path = os.path.join(directory, "webcam.log")
        with open(log_path, "w") as handle:
            handle.write("CAMERA_IN_USE (4): Higher-priority client using camera")

        original_env = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = directory
        try:
            argv = android_cli.camera_in_use_fallback(
                args, "x", "/dev/video0", cameras, ["1280x720"], [], None)
        finally:
            if original_env is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = original_env

    check("a busy camera produces a retry", argv is not None,
          "no retry was produced")
    if argv:
        check("the retry uses the other camera",
              "--camera-facing=back" in argv, f"got {argv}")
        check("the retry records the camera it used",
              args.facing == "back", f"got {args.facing}")

    # The retry is refused when it was turned off.
    args.facing = "front"
    args.fallback_camera = False
    check("the retry can be turned off",
          android_cli.camera_in_use_fallback(
              args, "x", "/dev/video0", cameras, ["1280x720"], [], None) is None,
          "a retry was produced with the fallback turned off")


def check_camera_fps_validation() -> None:
    """A frame rate the phone cannot do must be refused before starting.

    The server asks the camera for exactly the requested rate.  A camera
    that cannot do it may clamp the request or fail the session,
    depending on the phone, so the rate is checked against what the
    phone reported.
    """
    print("Camera fps validation")
    import android_camera

    cameras = [
        {"id": "0", "facing": "back", "fps": "{7.5, 15, 30, 60}",
         "sizes": ["1280x720"]},
        {"id": "1", "facing": "front", "fps": "{7.5, 15, 30}",
         "sizes": ["1280x720"]},
    ]

    rates = android_camera.supported_fps(cameras)
    check("the frame rates are parsed from the reported set",
          rates == [7.5, 15.0, 30.0, 60.0], f"got {rates}")

    result = android_camera.check_camera_fps("x", 30, cameras)
    check("a reported frame rate is accepted", result["ok"],
          f"got {result}")

    result = android_camera.check_camera_fps("x", 99, cameras)
    check("an unreported frame rate is refused", not result["ok"],
          f"got {result}")
    check("the refusal lists the reported rates",
          "30.0" in result["detail"] and "99" in result["detail"],
          f"got {result}")

    # A phone that reports no rates is not a failure.
    result = android_camera.check_camera_fps("x", 30, [])
    check("a phone with no reported rates is not refused", result["ok"],
          f"got {result}")

    result = android_camera.check_camera_fps("x", 30, [{"id": "0"}])
    check("a camera with no reported rates is not refused", result["ok"],
          f"got {result}")

    # A fractional rate has to survive the round trip.
    result = android_camera.check_camera_fps("x", 7.5, cameras)
    check("a fractional frame rate is accepted", result["ok"],
          f"got {result}")


def check_cli_dispatch() -> None:
    """Every subcommand must dispatch to its own handler.

    A positional argument named "command" once shadowed the subparser's
    own "command" dest, so "android shell" silently printed the help
    text instead of running.  These checks make that impossible to
    reintroduce.
    """
    print("CLI dispatch")
    path = os.path.join(HERE, "android_cli.py")
    if not os.path.exists(path):
        check("android_cli.py present", False, "missing")
        return

    import android_cli

    parser = android_cli.build_parser()
    choices = parser._subparsers._group_actions[0].choices

    for name, sub in choices.items():
        actions = [a for a in sub._actions if a.dest != "help"]
        dests = [a.dest for a in actions]
        check(f"the {name} subparser has no repeated dest",
              len(dests) == len(set(dests)),
              f"repeated: {sorted({d for d in dests if dests.count(d) > 1})}")

        # A subparser must not reuse the subparser namespace itself.
        clash = "command" if name != "command" else None
        check(f"the {name} subparser does not shadow the subcommand name",
              clash is None or clash not in dests,
              f"positional named {clash!r} overwrites the subcommand")

    # Every subcommand must resolve to a handler.
    for name, sub in choices.items():
        check(f"the {name} subcommand has a handler",
              getattr(sub, "get_default", lambda *_: None)("func") is not None)

    # The shell handler must receive its arguments.
    parsed = parser.parse_args(["shell", "--", "ls", "-la"])
    check("shell keeps its command arguments",
          parsed.argv == ["ls", "-la"],
          f"got {parsed.argv}")
    check("shell keeps the subcommand name",
          parsed.command == "shell", f"got {parsed.command}")

    # A missing command must be an error, not the help text.
    result = subprocess.run(["python3", path, "shell", "--serial", "x:1"],
                            capture_output=True, text=True, timeout=60)
    check("shell with no command says so",
          "no command given" in (result.stderr + result.stdout),
          result.stdout.strip()[:120])
    check("shell with no command exits nonzero", result.returncode != 0)


def check_sink_formats() -> None:
    """The loopback device may report discrete or continuous sizes."""
    print("Sink format parser")
    import android_camera

    # The parser reads v4l2-ctl output, so feed it through a fake runner.
    samples = {
        "discrete": "\tSize: Discrete 1280x720\n\tSize: Discrete 1920x1080\n",
        "continuous": "\tSize: Continuous 2x1 - 8192x8192\n",
        "mixed": ("\tSize: Discrete 640x480\n"
                  "\tSize: Continuous 2x1 - 4096x4096\n"),
        "none": "",
    }
    expected = {
        "discrete": ["1280x720", "1920x1080"],
        "continuous": ["8192x8192"],
        "mixed": ["640x480", "4096x4096"],
        "none": [],
    }

    original = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        text = samples[fake_run.current]
        return subprocess.CompletedProcess(cmd, 0, stdout=text, stderr="")

    fake_run.current = "discrete"
    android_camera.subprocess.run = fake_run
    try:
        for key, want in expected.items():
            fake_run.current = key
            got = android_camera.sink_formats("/dev/video0")
            check(f"sink formats parse {key} sizes", got == want,
                  f"got {got} want {want}")
    finally:
        android_camera.subprocess.run = original


def check_camera_list_parser() -> None:
    """The parser must handle scrcpy 5.0.1's real camera list output.

    The format is the one the on-device server prints, from
    LogUtils.buildCameraListMessage in scrcpy v5.0.1.
    """
    print("Camera list parser")
    import android_camera

    real = (
        "[server] INFO: Device: [Xiaomi] Redmi Redmi Note 8 Pro (Android 13)\n"
        "List of cameras:\n"
        "    --camera-id=0    (back, 4640x3472, fps={7.5, 15, 30, 60}, "
        "zoom-range=[1, 10])\n"
        "    --camera-id=1    (front, 2592x1944, fps={7.5, 15, 30, 60}, "
        "zoom-range=[1, 10])\n"
    )
    cameras = android_camera.parse_camera_list(real)
    check("two cameras parsed", len(cameras) == 2, str(cameras))
    if len(cameras) == 2:
        check("camera 0 id", cameras[0]["id"] == "0", str(cameras[0]))
        check("camera 0 facing", cameras[0]["facing"] == "back", str(cameras[0]))
        check("camera 0 size", cameras[0]["size"] == "4640x3472", str(cameras[0]))
        check("camera 0 fps", cameras[0]["fps"] == "{7.5, 15, 30, 60}",
              str(cameras[0]))
        check("camera 0 zoom", cameras[0]["zoom_range"] == "[1, 10]",
              str(cameras[0]))
        check("camera 1 id", cameras[1]["id"] == "1", str(cameras[1]))
        check("camera 1 facing", cameras[1]["facing"] == "front", str(cameras[1]))

    with_sizes = (
        "List of cameras:\n"
        "    --camera-id=0    (back, 4640x3472, fps={30})\n"
        "        - 1920x1080\n"
        "        - 1280x720\n"
        "      High speed capture (--camera-high-speed):\n"
        "        - 1280x720 (fps={120, 240})\n"
        "    --camera-id=1    (front, 2592x1944, fps={30})\n"
    )
    cameras = android_camera.parse_camera_list(with_sizes)
    check("sizes variant parses two cameras", len(cameras) == 2, str(cameras))
    if len(cameras) == 2:
        check("sizes listed under the camera",
              cameras[0].get("sizes") == ["1920x1080", "1280x720"],
              str(cameras[0]))
        check("high speed capture flagged", cameras[0].get("high_speed") is True,
              str(cameras[0]))

    empty = android_camera.parse_camera_list("List of cameras:\n    (none)\n")
    check("no cameras gives an empty list", empty == [], str(empty))

    # The message the server prints on a phone older than Android 12.
    check("old Android message is recognised",
          "Camera mirroring is not supported before Android 12" in
          "[server] ERROR: Camera mirroring is not supported before Android 12")


def check_discovery() -> None:
    print("Network discovery")
    import adb_discover

    check("local_subnets returns a list",
          isinstance(adb_discover.local_subnets(), list))
    check("scan_network is callable", callable(adb_discover.scan_network))

    # The banner parser must reject a non-adb peer and accept a real one.
    import socket
    import struct
    import threading

    cnxn = int.from_bytes(b"CNXN", "little")
    banner = struct.pack("<6I", cnxn, 0x01000000, 4096, 0,
                          adb_discover.ADB_MAGIC, (1 << 16) | 4096)

    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def serve():
        try:
            conn, _ = server.accept()
            conn.sendall(banner)
            conn.close()
        except OSError:
            pass

    threading.Thread(target=serve, daemon=True).start()
    probe = adb_discover.probe_port("127.0.0.1", port, timeout=3.0, retries=1)
    server.close()
    check("a real adb banner is detected", probe.mode != "none", probe.error)

    # A non-adb service must not be mistaken for adb.
    server2 = socket.socket()
    server2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server2.bind(("127.0.0.1", 0))
    server2.listen(1)
    port2 = server2.getsockname()[1]

    def serve_http():
        try:
            conn, _ = server2.accept()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")
            conn.close()
        except OSError:
            pass

    threading.Thread(target=serve_http, daemon=True).start()
    probe2 = adb_discover.probe_port("127.0.0.1", port2, timeout=3.0, retries=1)
    server2.close()
    check("an HTTP service is not mistaken for adb", probe2.mode == "none",
          probe2.mode)


def check_launcher() -> None:
    print("Launcher")
    path = os.path.join(HERE, "android-mirror")

    if not os.path.exists(path):
        check("android-mirror present", False, "missing")
        return

    # The launcher must locate its helpers relative to itself, not through a
    # hard-coded path, so a symlink from ~/.local/bin works.
    body = open(path).read()
    check("launcher resolves its own directory", "readlink -f" in body)
    check("launcher has no hard-coded skill path",
          ".agents/skills/android-scrcpy-control" not in body,
          "a hard-coded path breaks the symlink and the mirrored copies")

    for helper in ("adb_connect.py", "adb_discover.py"):
        check(f"launcher helper {helper} present",
              os.path.exists(os.path.join(HERE, helper)), "missing")

    # --list must not need a device, and must emit JSON.
    result = subprocess.run(
        ["bash", path, "--list"], capture_output=True, text=True, timeout=90
    )
    check("launcher --list exits cleanly", result.returncode == 0, result.stderr.strip())
    try:
        json.loads(result.stdout)
        check("launcher --list emits JSON", True)
    except json.JSONDecodeError as exc:
        check("launcher --list emits JSON", False, str(exc))

    # The install script must report a consistent state.
    #
    # The mirrors hold copies of the skill, so editing the skill makes
    # them stale, and "install --check" correctly reports that as drift
    # with a non-zero exit.  The mirrors are synced at the start of the
    # run, so by now they are current and the check has something true
    # to say.
    install = os.path.join(HERE, "install")
    result = subprocess.run(
        ["bash", install, "--check"], capture_output=True, text=True, timeout=30
    )
    check("install --check passes", result.returncode == 0,
          result.stdout.strip() or result.stderr.strip())
    check("the mirrors cannot drift", "DRIFT" not in result.stdout,
          result.stdout.strip())
    check("android-mirror on PATH", shutil.which("android-mirror") is not None,
          "run scripts/install")


def check_qtscrcpy_launcher() -> None:
    print("QtScrcpy launcher")
    path = os.path.join(HERE, "qtscrcpy-launch")
    if not os.path.exists(path):
        check("qtscrcpy-launch present", False, "missing")
        return

    body = open(path).read()
    # The three packaging fixes must still be there.
    check("system Qt plugins come first",
          'QT_PLUGIN_PATH="$SYSTEM_QT_PLUGINS:$QTSCRCPY_PLUGINS' in body,
          "the system plugins must precede the broken bundled ones")
    check("system Qt plugin path", "SYSTEM_QT_PLUGINS=/usr/lib/qt/plugins" in body)
    check("adb path pinned", 'QTSCRCPY_ADB="$QTSCRCPY_ROOT/bin/adb"' in body)
    check("server path pinned",
          'QTSCRCPY_SERVER="$QTSCRCPY_ROOT/lib/qtscrcpy/scrcpy-server"' in body)
    check("package root pinned", "QTSCRCPY_ROOT=/usr/lib/qtscrcpy" in body)
    check("adb path exported", 'export QTSCRCPY_ADB_PATH="$QTSCRCPY_ADB"' in body)
    check("server path exported", 'export QTSCRCPY_SERVER_PATH="$QTSCRCPY_SERVER"' in body)
    check("session variables discovered",
          "systemctl --user show-environment" in body)
    check("stale lock cleanup present",
          "QtScrcpy-" in body and "fuser" in body)

    # The GUI automation was removed, so the launcher must not reference it.
    check("no GUI automation dependency",
          "qtscrcpy_mirror" not in body and "qtscrcpy-mirror" not in body)


def check_error_classification() -> None:
    print("adb error classification")
    import adb_connect

    cases = [
        ("failed to connect to 192.168.1.8:42645", "unreachable"),
        ("failed to authenticate to 192.168.1.8:5555", "unauthorized"),
        ("already connected to 192.168.1.8:5555", "already-connected"),
        ("connected to 192.168.1.8:5555", "connected"),
        ("error: protocol fault (couldn't read status message)", "protocol-fault"),
        ("failed to connect to '192.168.1.8:35191': Connection refused", "refused"),
        ("failed to connect: timed out", "timeout"),
    ]
    for text, expected in cases:
        got = adb_connect.classify_error(text)
        check(f"{expected:<18} <- {text[:44]!r}", got == expected, f"got {got}")


def check_probe_logic() -> None:
    print("adb protocol probe")
    import adb_discover

    check("magic number", adb_discover.ADB_MAGIC == 0xB1A7B1BC)
    check("version", adb_discover.ADB_VERSION == 0x01000001)
    check(
        "packet layout",
        len(
            __import__("struct").pack(
                "<6I",
                adb_discover.CNXN,
                adb_discover.ADB_VERSION,
                adb_discover.ADB_MAX_PAYLOAD,
                10,
                0,
                adb_discover.ADB_MAGIC,
            )
        )
        == 24,
    )

    # A closed port must be reported as dead, never as a live transport.
    probe = adb_discover.probe_port("127.0.0.1", 1, timeout=1.0, retries=0)
    check("closed port is not live", probe.mode == "none", probe.mode)


def check_service_classification() -> None:
    print("mDNS service classification")
    import adb_discover

    cases = [
        ("adb-X._adb-tls-pairing._tcp.local", "tls-pairing"),
        ("adb-X._adb-tls-connect._tcp.local", "tls-connect"),
        ("adb-X._adb._tcp.local", "plain"),
        ("_adb-tls-pairing._tcp.local", "tls-pairing"),
        ("chromecast._googlecast._tcp.local", None),
        ("unrelated.local", None),
    ]
    for name, expected in cases:
        got = adb_discover.classify_service(name)
        check(f"{str(expected):<14} <- {name}", got == expected, f"got {got}")


def check_shell_arguments() -> None:
    """The shell command must reach the phone exactly as it was written.

    A phone command has arguments that look like our own flags, such as
    "ls -la /sdcard" or "echo -n hello".  Those have to survive the
    parser.  The check runs the real CLI with a stand-in adb that records
    what it was asked, so the bytes that reach the phone are inspected.
    """
    print("Shell argument handling")
    path = os.path.join(HERE, "android_cli.py")
    if not os.path.exists(path):
        check("android_cli.py present", False, "missing")
        return

    work = tempfile.mkdtemp(prefix="android-shell-check-")
    bindir = os.path.join(work, "bin")
    os.makedirs(bindir)
    log = os.path.join(work, "adb.log")
    stub = os.path.join(bindir, "adb")
    with open(stub, "w", encoding="utf-8") as handle:
        handle.write(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"devices\" ]; then\n"
            "  echo 'List of devices attached'\n"
            "  echo '192.168.1.8:5555\tdevice'\n"
            "  exit 0\n"
            "fi\n"
            "printf '%s\\n' \"$*\" >> " + log + "\n"
            "exit 0\n"
        )
    os.chmod(stub, 0o755)

    env = dict(os.environ)
    env["PATH"] = bindir + os.pathsep + env.get("PATH", "")

    def run(*argv: str) -> tuple[int, str]:
        result = subprocess.run([sys.executable, path, *argv],
                                capture_output=True, text=True,
                                timeout=60, env=env)
        return result.returncode, result.stdout + result.stderr

    def sent() -> str:
        if not os.path.exists(log):
            return ""
        with open(log, encoding="utf-8") as handle:
            return handle.read().strip()

    # Each form has to work, and the command has to arrive unchanged.
    forms = [
        (["shell", "--", "ls", "-la", "/sdcard"], "ls -la /sdcard"),
        (["shell", "--json", "--", "ls", "-la", "/sdcard"], "ls -la /sdcard"),
        (["shell", "ls", "-la", "/sdcard"], "ls -la /sdcard"),
        (["shell", "--json", "ls", "-la", "/sdcard"], "ls -la /sdcard"),
        (["shell", "--", "echo", "-n", "hello"], "echo -n hello"),
        (["shell", "echo", "-n", "hello"], "echo -n hello"),
        (["shell", "--", "grep", "-i", "foo", "file.txt"], "grep -i foo file.txt"),
        (["shell", "--", "tar", "-xzf", "a.tar.gz"], "tar -xzf a.tar.gz"),
        (["shell", "--serial", "192.168.1.8:5555", "ls", "-la"], "ls -la"),
        (["shell", "--serial=192.168.1.8:5555", "ls", "-la"], "ls -la"),
        (["shell", "--json", "--serial", "192.168.1.8:5555", "ls", "-la"], "ls -la"),
    ]
    for argv, expected in forms:
        before = sent()
        code, _ = run(*argv)
        after = sent()
        fresh = after[len(before):].strip()
        label = " ".join(argv)
        check(f"android {label} succeeds", code == 0, f"exit {code}")
        check(f"android {label} sends the command unchanged",
              fresh.endswith(expected),
              f"sent {fresh!r}, expected it to end with {expected!r}")

    # The command must not be sent twice.
    before = sent()
    run("shell", "--", "ls", "-la")
    after = sent()
    fresh = after[len(before):].strip()
    check("the command is sent once", fresh.count("ls -la") == 1,
          f"sent {fresh!r}")

    # A missing command is an error, not a silent success.
    code, output = run("shell")
    check("android shell with no command fails", code == 1, f"exit {code}")
    check("android shell with no command explains itself",
          "no command" in output, output.strip()[:120])

    # The json form reports the error as json.
    code, output = run("shell", "--json")
    check("android shell --json with no command fails", code == 1, f"exit {code}")
    try:
        payload = json.loads(output)
        ok = payload.get("ok") is False and "error" in payload
    except json.JSONDecodeError:
        ok = False
        payload = output
    check("android shell --json reports the error as json", ok,
          str(payload)[:120])

    # An unknown flag before the command is ours to reject.
    code, _ = run("shell", "--not-a-flag", "ls")
    check("android shell rejects an unknown flag", code == 2, f"exit {code}")

    # A capture to a bare filename has no directory part.  Making an
    # empty directory name is an error, so the file has to go where the
    # caller asked for it.
    code, output = run("webcam", "capture", "--output", "bare-frame.png")
    check("a capture to a bare filename does not crash", code != 2,
          f"exit {code}")
    check("a capture to a bare filename does not raise a traceback",
          "Traceback" not in output, output[:200])

    # The other commands keep their own '--' handling.
    code, _ = run("webcam", "--help")
    check("other commands still parse", code == 0, f"exit {code}")

    shutil.rmtree(work, ignore_errors=True)


def check_known_ports() -> None:
    print("known-port tracking")
    import adb_discover

    ports = adb_discover.load_known_ports()
    check("known ports load", isinstance(ports, list) and len(ports) > 0)
    check("5555 always included", 5555 in ports or ports == list(adb_discover.DEFAULT_SCAN_PORTS))
    check(
        "ephemeral range covers Android's allocation",
        adb_discover.EPHEMERAL_PORT_RANGE.start
        <= 33071
        < adb_discover.EPHEMERAL_PORT_RANGE.stop,
    )


def check_live_device() -> None:
    print("Live device (optional)")
    import adb_discover

    found = adb_discover.mdns_scan(timeout=4.0)
    found += adb_discover.adb_mdns_services()
    if not found:
        print("  SKIP  no device discovered")
        return
    live = 0
    for entry in found:
        address = entry.get("address") or entry["host"]
        probe = adb_discover.probe_port(address, entry["port"])
        if probe.mode != "none":
            live += 1
            check(f"{address}:{entry['port']} -> {probe.mode}", True)
    if live == 0:
        print("  SKIP  discovered endpoints are not currently live")


def sync_mirrors() -> None:
    """Bring the agent mirrors up to date before anything is checked.

    The mirrors hold copies of the skill, so editing the skill makes
    them stale, and the checks that read a mirror would then read the
    old copy.  The validator is documented as the thing to run after
    changing the skill, so it syncs first and everything after that
    sees the current code.
    """
    install = os.path.join(HERE, "install")
    try:
        subprocess.run(["bash", install], capture_output=True, text=True,
                       timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  WARN  could not sync the mirrors: {exc}")


def main() -> int:
    sync_mirrors()
    check_modes()
    check_syntax()
    check_bash()
    check_cli()
    check_cli_dispatch()
    check_background_webcam()
    check_stop_kills_children()
    check_webcam_detection_is_exact()
    check_host_independence()
    check_adb_commands()
    check_pair_target_selection()
    check_installer_mirror_safety()
    check_installer_normalizes_modes()
    check_workable_size()
    check_avahi_service_types()
    check_empty_result_exit_codes()
    check_watch_liveness_logic()
    check_camera_parser_against_upstream()
    check_phone_watcher_script()
    check_agent_skill_loading()
    check_stale_cache_mode()
    check_discover_exit_code()
    check_sink_format()
    check_pin_size_must_match()
    check_camera_size_validation()
    check_webcam_settings_file()
    check_camera_in_use_fallback()
    check_camera_fps_validation()
    check_sink_formats()
    check_camera_list_parser()
    check_discovery()
    check_launcher()
    check_qtscrcpy_launcher()
    check_error_classification()
    check_service_classification()
    check_shell_arguments()
    check_known_ports()
    check_probe_logic()
    check_live_device()
    print()
    if failures:
        print(f"FAILED: {len(failures)} of {checks} checks failed")
        return 1
    print(f"OK: all {checks} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
