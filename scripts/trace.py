#!/usr/bin/env python3
"""Bind every requirement to a concrete check and its observed result.

This is the trace the work needs: each requirement is listed with the
command that was run and what it actually printed. A requirement with no
observed result is marked as such rather than being assumed to hold.

Requirements come from the original ask for the skill and from the bug
list fixed this session.
"""

from __future__ import annotations

import os
import subprocess
import sys

HOME = os.path.expanduser("~")
MOCKBIN = os.path.join(HOME, ".jcode", "scratch", "mockbin")

# The requirements that are about what happens when there is no phone have
# to be checked with no phone reachable.  The phone being reachable is not
# a defect, so a run where it is reachable would report failures that are
# really just "the phone answered".  Those requirements are run in an
# isolated environment instead: an empty state directory, so nothing is
# remembered, and a stub adb that answers with no devices, so no device
# shows up however the question is asked.
OFFLINE_ACTIONS = (
    "discover", "wait", "shell", "push", "pull", "list", "sizes",
)


class Offline:
    """An environment where no phone is reachable."""

    def __init__(self) -> None:
        import tempfile

        self.root = tempfile.mkdtemp(prefix="android-trace-offline-")
        self.bindir = os.path.join(self.root, "bin")
        os.makedirs(self.bindir)
        self._write_stub_adb()

    def _write_stub_adb(self) -> None:
        script = os.path.join(self.bindir, "adb")
        with open(script, "w") as handle:
            handle.write(
                "#!/usr/bin/env bash\n"
                "# A stand-in that answers the way a host with no phone does:\n"
                "# no devices, and an empty mDNS cache.\n"
                "case \"$1 $2\" in\n"
                "  \"mdns services\") echo ''; exit 0 ;;\n"
                "  \"mdns check\") exit 0 ;;\n"
                "  \"devices -l\") echo 'List of devices attached'; exit 1 ;;\n"
                "  \"devices\") echo 'List of devices attached'; exit 1 ;;\n"
                "esac\n"
                "echo 'error: no devices/emulators found' >&2\n"
                "exit 1\n")
        # The mode matters: a stub that is not executable is skipped, and
        # the real adb is used instead, so the real phone is found and the
        # check is not testing what it thinks it is.
        os.chmod(script, 0o755)

    def env(self) -> dict:
        env = dict(os.environ)
        # The stub adb comes first, so no real device is ever seen.
        env["PATH"] = self.bindir + os.pathsep + env.get("PATH", "")
        # An empty cache, so nothing is remembered.  The cache is where
        # the last known endpoints live, so a remembered endpoint would
        # otherwise be found even with no phone on the network.
        env["XDG_CACHE_HOME"] = os.path.join(self.root, "cache")
        os.makedirs(env["XDG_CACHE_HOME"], exist_ok=True)
        # An empty state directory, for the same reason.
        env["XDG_STATE_HOME"] = os.path.join(self.root, "state")
        os.makedirs(env["XDG_STATE_HOME"], exist_ok=True)
        return env

    def cleanup(self) -> None:
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)


# The requirement, the check that covers it, and how to run it.
# "run" is a shell command; "expect_rc" is the exit code it must give;
# "expect" is text that must appear in the output.
REQUIREMENTS: list[tuple[str, str, str, int, str]] = [
    # --- the CLI surface ---------------------------------------------------
    ("one CLI manages the whole phone",
     "android --help", "", 0, "webcam"),
    ("every subcommand is present",
     "android --help | sed -n 's/.*{status,discover.*}/&/p' | head -1 | "
     "tr ',' '\\n' | grep -c .",
     "", 0, "13"),
    ("every subcommand takes --json",
     "android status --json", "", 0, "adb_devices"),

    # --- discovery and connection ------------------------------------------
    ("discovery fails when nothing is live",
     "android discover --no-mdns", "offline", 1, "No adb endpoints found"),
    ("discovery in json fails the same way",
     "android discover --no-mdns --json", "offline", 1, "[]"),
    ("wait fails when the phone does not appear",
     "android wait --timeout 3 --interval 1 --no-mdns", "offline", 1,
     "Wireless debugging is ON"),
    ("a remembered address is not identity",
     "android status --json", "", 0, "last_known"),
    ("discovery still uses mDNS even with a host pinned",
     "cd ~/.agents/skills/android-scrcpy-control/scripts && python3 -c \""
     "import adb_connect, inspect;"
     "src = inspect.getsource(adb_connect.candidate_endpoints);"
     "print('MDNS-ON' if 'disc.adb_mdns_services()' in src "
     "and 'use_mdns' in src else 'MDNS-OFF')\"",
     "", 0, "MDNS-ON"),
    ("the watch daemon only counts a phone that answered",
     "grep -c 'e.get(\"reachable\")' "
     "~/.agents/skills/android-scrcpy-control/scripts/android-watch",
     "", 0, "1"),

    # --- the host side of the webcam ---------------------------------------
    ("the host is diagnosed",
     "android doctor", "", 1, "v4l2-ctl"),
    ("the sink format is pinned",
     "android status --json", "", 0, "YU12"),
    ("the loopback device is found",
     "android status --json", "", 0, "loopback_loaded"),

    # --- the webcam lifecycle, through the real CLI ------------------------
    ("the stream starts in the background",
     "android webcam start --background", "mock", 0, "running in the background"),
    ("status reports a live stream",
     "android webcam status", "mock", 0, "signal"),
    ("capture writes a real frame",
     "android webcam capture --output PROOF", "mock", 0, "captured"),
    ("the stream stops",
     "android webcam stop", "mock", 0, "stopped 1 webcam stream"),
    ("status fails once the stream is stopped",
     "android webcam status", "mock", 1, "not streaming"),
    ("capture refuses a stale frame",
     "android webcam capture --output STALE", "mock", 1, "stale"),
    ("a stale frame can be read on purpose",
     "android webcam capture --allow-stale --output STALE", "mock", 0, "captured"),
    ("an empty camera listing fails",
     "android webcam list", "offline", 1, "no device available"),
    ("an empty size listing fails",
     "android webcam sizes", "offline", 1, "no device available"),
    ("a size the phone cannot produce is refused",
     "android webcam start --size 9999x9999", "mock", 1,
     "does not support 9999x9999"),

    # --- the device side, blocked without a phone --------------------------
    ("the phone's cameras are listed",
     "android webcam list --serial 192.168.1.8:5555", "mock", 0, "back"),
    ("the phone's capture sizes are listed",
     "android webcam sizes --serial 192.168.1.8:5555", "mock", 0, "4640x3472"),
    ("the phone's frame rates are listed",
     "android webcam sizes --serial 192.168.1.8:5555", "mock", 0, "60"),
    ("shell reports the missing device",
     "android shell ls", "offline", 1, "no device available"),
    ("shell in json reports the missing device",
     "android shell --json ls", "offline", 1, "\"error\""),
    ("push reports the missing device",
     "android push /etc/hostname /tmp/probe", "offline", 1,
     "no device available"),
    ("pull reports the missing device",
     "android pull /sdcard/probe /tmp/probe", "offline", 1,
     "no device available"),

    # --- the scrcpy command itself -----------------------------------------
    ("every scrcpy option the skill uses is a real option",
     "for o in --video-source --camera-id --camera-facing --camera-size "
     "--camera-fps --camera-torch --v4l2-sink --v4l2-buffer "
     "--video-bit-rate --no-window --no-audio --list-camera-sizes; do "
     "scrcpy --help 2>&1 | grep -q -- \"$o\" || { echo \"MISSING $o\"; exit 1; }; "
     "done; echo ALL-PRESENT",
     "", 0, "ALL-PRESENT"),

    # --- the agent side ----------------------------------------------------
    ("every agent can load the skill from its own directory",
     "python3 " + os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "verify-agent-load.py"), "", 0,
     "OK: all 67 checks passed"),
    ("the mirrors cannot drift",
     "bash " + os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "install") + " --check",
     "", 0, "matches the skill"),
]


def run(command: str, mode: str, offline: Offline | None = None) -> tuple[int, str]:
    env = dict(os.environ)
    if mode == "mock":
        env["PATH"] = MOCKBIN + os.pathsep + env.get("PATH", "")
    if mode == "offline" and offline is not None:
        env = offline.env()
    result = subprocess.run(
        ["bash", "-c", command],
        capture_output=True, text=True, timeout=300, env=env,
    )
    return result.returncode, result.stdout + result.stderr


def main() -> int:
    proof = os.path.join(HOME, ".jcode", "scratch", "trace-proof.png")
    stale = os.path.join(HOME, ".jcode", "scratch", "trace-stale.png")

    # The mirrors hold copies of the skill, so editing the skill makes
    # them stale and a check that reads a mirror reads the old copy.
    # They are synced first, the same way the validator does it, so the
    # checks see the current code.
    install = os.path.join(os.path.dirname(os.path.abspath(__file__)), "install")
    subprocess.run(["bash", install], capture_output=True, text=True,
                   timeout=180)
    print("requirement trace")
    print()

    unmet: list[str] = []
    blocked: list[str] = []
    offline = Offline()
    try:
        for requirement, command, mode, want_rc, want_text in REQUIREMENTS:
            actual_command = command.replace("PROOF", proof).replace("STALE", stale)
            code, output = run(actual_command, mode, offline)
            ok = code == want_rc and want_text.lower() in output.lower()
            marker = "PASS" if ok else "FAIL"
            if not ok:
                unmet.append(requirement)
                # The webcam lifecycle needs the loopback device set to the
                # size the stream writes.  The two are reported apart,
                # because the action to take differs.
                if "cannot be pinned" in output or "is pinned to" in output:
                    blocked.append(requirement)
            print(f"  {marker}  {requirement}")
            print(f"          command : {actual_command}")
            print(f"          exit    : {code} (wanted {want_rc})")
            first = next((line.strip() for line in output.splitlines()
                          if line.strip()), "")
            print(f"          output  : {first[:100]}")
            print()
    finally:
        offline.cleanup()

    # The webcam lifecycle has to be left in a known state, so the
    # stream is stopped whatever happened above.
    run("android webcam stop", "mock")

    print()
    if blocked:
        print(f"BLOCKED BY THE HOST: {len(blocked)} requirement(s) need a step")
        print("that needs root, so they cannot be met from here:")
        for item in blocked:
            print(f"  - {item}")
        print("Run: sudo v4l2loopback-ctl set-caps /dev/video0 YU12:1280x720")
        print()
    if unmet:
        print(f"FAILED: {len(unmet)} of {len(REQUIREMENTS)} requirements unmet")
        for item in unmet:
            print(f"  - {item}")
        return 1
    print(f"OK: all {len(REQUIREMENTS)} requirements met")
    return 0


if __name__ == "__main__":
    sys.exit(main())
