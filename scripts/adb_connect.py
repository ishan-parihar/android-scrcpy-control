#!/usr/bin/env python3
"""Connect to an Android device over adb, finding the live port automatically.

Why this exists
---------------
Android 11+ "Wireless debugging" listens on a randomized TCP port and
re-randomizes it whenever the toggle is switched. Two distinct transports
exist and both are visible on the network:

* `_adb._tcp` / port 5555  - the legacy plaintext transport. It answers with
  an AUTH packet, so adb reports `unauthorized` until the RSA key is accepted.
* `_adb-tls-connect._tcp` - the modern TLS transport on a random port. It
  requires the host to hold the pairing certificate produced by `adb pair`.

A stale port looks exactly like a dead one to `adb connect` ("failed to
connect"), so this script speaks enough of the adb wire protocol to tell a
live adbd from an unrelated open port, then drives the real `adb` binary.

Discovery order (cheapest first):

1. `adb mdns services`          - adb's own mDNS cache, already warm.
2. active mDNS query            - asks the device to answer right now.
3. remembered endpoints         - cached from previous successful runs.
4. targeted port probe          - known hosts on their common ports.
5. full TCP sweep               - last resort, protocol-verified.

Only the adb protocol probe is authoritative: a random open port (SSH, a web
server) is rejected because it never answers the CNXN packet.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import adb_discover as disc  # noqa: E402


def run_adb(args: list[str], timeout: int = 30, check: bool = False) -> subprocess.CompletedProcess:
    """Invoke the system adb binary."""
    return subprocess.run(
        ["adb", *args], capture_output=True, text=True, timeout=timeout, check=check
    )


def adb_devices() -> list[dict]:
    """Parse `adb devices -l` into structured entries."""
    out = run_adb(["devices", "-l"], timeout=15).stdout
    devices = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        entry = {"serial": parts[0], "state": parts[1], "attrs": {}}
        for token in parts[2:]:
            if ":" in token:
                key, _, value = token.partition(":")
                entry["attrs"][key] = value
        devices.append(entry)
    return devices


def authorized_device() -> dict | None:
    """Return the first device in the `device` (fully authorized) state."""
    for device in adb_devices():
        if device["state"] == "device":
            return device
    return None


def device_states() -> dict[str, str]:
    return {d["serial"]: d["state"] for d in adb_devices()}


def classify_error(output: str) -> str:
    """Map adb's error text to a stable reason code.

    The distinction matters: `unauthorized` means the transport is alive and
    only the RSA handshake is pending, while `failed to connect` means the
    port is dead and a different port must be found.
    """
    lowered = output.lower()
    if "unauthorized" in lowered or "failed to authenticate" in lowered:
        return "unauthorized"
    if "already connected" in lowered:
        return "already-connected"
    if "connected to" in lowered:
        return "connected"
    if "connection refused" in lowered:
        return "refused"
    if "protocol fault" in lowered:
        return "protocol-fault"
    if "timed out" in lowered or "timeout" in lowered:
        return "timeout"
    if "failed to connect" in lowered:
        return "unreachable"
    if "cannot connect" in lowered:
        return "unreachable"
    return "unknown"


def try_connect(endpoint: str, timeout: int = 25) -> tuple[bool, str, str]:
    """Attempt `adb connect`. Returns (ok, reason, raw_output)."""
    try:
        result = run_adb(["connect", endpoint], timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "timeout", ""
    output = (result.stdout + result.stderr).strip()
    if "already connected" in output:
        return True, "already-connected", output
    if "connected to" in output:
        return True, "connected", output
    return False, classify_error(output), output


def cooldown_wait(reason: str, attempt: int) -> None:
    """Pause between auth attempts so the phone does not lock adbd out.

    A phone that sees several rejected keys in quick succession stops
    answering the adb banner for a while, which makes a healthy device look
    dead. Backing off keeps a retry loop from digging that hole deeper.
    """
    if reason in ("unauthorized", "unknown"):
        time.sleep(min(30, 5 + attempt * 5))
    elif reason in ("refused", "unreachable"):
        time.sleep(1.5)
    else:
        time.sleep(2.0)


def connect_and_wait(endpoint: str, auth_timeout: int = 25) -> tuple[bool, str, str]:
    """Connect, then wait for the device to leave the `unauthorized` state.

    The RSA dialog only appears once a transport reaches adbd, so the wait is
    what turns a rejected key into a usable session.
    """
    ok, reason, output = try_connect(endpoint)
    if ok and reason == "already-connected":
        ok = True
    elif not ok:
        return False, reason, output

    deadline = time.time() + auth_timeout
    while time.time() < deadline:
        states = device_states()
        state = states.get(endpoint)
        if state == "device":
            return True, "authorized", output
        if state in (None, "offline"):
            # Transport died or never registered.
            return False, reason if reason != "connected" else "unreachable", output
        time.sleep(1.5)
    return False, "unauthorized", output


def candidate_endpoints(
    hosts: list[str],
    use_mdns: bool = True,
    use_cache: bool = True,
    probe_ports: list[int] | None = None,
    full_scan: bool = False,
) -> list[dict]:
    """Build the ordered list of endpoints worth trying."""
    candidates: dict[str, dict] = {}

    def add(entry: dict) -> None:
        key = f"{entry['host']}:{entry['port']}"
        if key not in candidates:
            candidates[key] = entry

    if use_mdns:
        for entry in disc.adb_mdns_services():
            add(entry)
        for entry in disc.mdns_scan(timeout=5.0):
            add(entry)

    if use_cache:
        for entry in disc.recall():
            add(entry)

    # Known hosts get their common ports probed directly, plus every port
    # this host has seen an adb endpoint on before.
    ports = probe_ports if probe_ports is not None else disc.load_known_ports()
    for host in hosts:
        for probe in disc.scan_host(host, ports):
            if probe.mode != "none":
                add(probe.as_dict())

    if full_scan:
        for host in hosts:
            for probe in disc.scan_host_ports(host):
                add(probe.as_dict())

    return list(candidates.values())


def discover_and_connect(
    hosts: list[str] | None = None,
    auth_timeout: int = 25,
    full_scan: bool = False,
    use_mdns: bool = True,
) -> tuple[str | None, dict]:
    """Find a live endpoint and connect to it.

    Returns (serial, detail). `serial` is None when nothing could be reached.
    """
    if not hosts:
        hosts = _known_hosts()

    detail = {"attempted": [], "errors": []}

    # An already-connected device needs no work.
    existing = authorized_device()
    if existing:
        detail["serial"] = existing["serial"]
        detail["method"] = "already-connected"
        return existing["serial"], detail

    candidates = candidate_endpoints(
        hosts, use_mdns=use_mdns, full_scan=full_scan
    )

    # Probe every candidate so only live transports are attempted.
    live = []
    for entry in candidates:
        address = entry.get("address") or entry["host"]
        probe = disc.probe_port(address, entry["port"])
        if probe.mode == "none":
            continue
        endpoint = f"{address}:{entry['port']}"
        live.append((endpoint, probe.mode, entry))

    if not live and full_scan:
        # Nothing known is live: sweep every known host completely.
        for host in hosts:
            for probe in disc.scan_host_ports(host):
                endpoint = f"{host}:{probe.port}"
                live.append((endpoint, probe.mode, probe.as_dict()))
                detail["attempted"].append(endpoint)

    if not live:
        # The port is probably a freshly randomized one. Android draws these
        # from the ephemeral range, so a targeted sweep there is both far
        # faster than scanning all ports and far more likely to hit.
        #
        # Every host that has ever produced an endpoint is swept, not just
        # the ones the caller named: ANDROID_HOST pins one address, and a
        # phone that took a new lease on a different remembered address
        # would otherwise be invisible to the fallback.
        #
        # A host that does not answer a ping is skipped outright.  The
        # sweep is the expensive step (hundreds of threads for tens of
        # thousands of connects), and a host that is off the network
        # cannot have a live adbd on it.
        sweep_hosts = list(dict.fromkeys(hosts + _remembered_hosts()))
        for host in sweep_hosts:
            if not _host_alive(host):
                detail["skipped"] = detail.get("skipped", []) + [host]
                continue
            for probe in disc.scan_host_ports(host, ephemeral_only=True):
                endpoint = f"{host}:{probe.port}"
                live.append((endpoint, probe.mode, probe.as_dict()))
                detail["attempted"].append(endpoint)

    # Prefer the TLS transport: it is the one Android 11+ pairs properly and
    # it survives the legacy 5555 daemon being reset.
    live.sort(key=lambda item: 0 if item[1] == "tls" else 1)

    for attempt, (endpoint, mode, entry) in enumerate(live):
        detail["attempted"].append(endpoint)
        ok, reason, output = connect_and_wait(endpoint, auth_timeout=auth_timeout)
        detail["errors"].append({"endpoint": endpoint, "reason": reason, "output": output})
        if ok:
            serial = authorized_device()
            resolved = serial["serial"] if serial else endpoint
            disc.remember(
                {
                    "key": endpoint,
                    "host": entry.get("host", endpoint.rsplit(":", 1)[0]),
                    "port": entry.get("port", int(endpoint.rsplit(":", 1)[1])),
                    "address": entry.get("address", endpoint.rsplit(":", 1)[0]),
                    "service": entry.get("service", mode),
                    "mode": mode,
                    "source": entry.get("source", "probe"),
                }
            )
            detail["serial"] = resolved
            detail["method"] = f"connected-{mode}"
            detail["endpoint"] = endpoint
            return resolved, detail

        # Another endpoint may still work, but do not hammer a phone that has
        # just rejected the key.
        if attempt < len(live) - 1:
            cooldown_wait(reason, attempt)

    return None, detail


def _remembered_hosts() -> list[str]:
    """Every host the state file has seen an adb endpoint on."""
    hosts: list[str] = []
    for entry in disc.recall():
        address = entry.get("address") or entry.get("host")
        if address and address not in hosts:
            hosts.append(address)
    return hosts


def _host_alive(host: str) -> bool:
    """Cheap liveness check before paying for a port sweep.

    Ping first; when ping is unavailable or blocked, a non-FAILED neighbor
    entry counts as alive, since the kernel only keeps one for a host it
    has recently exchanged traffic with.
    """
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", "1", host],
            capture_output=True, timeout=3)
        if proc.returncode == 0:
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        out = subprocess.run(
            ["ip", "neigh", "show", host],
            capture_output=True, text=True, timeout=5).stdout
        alive_states = {"REACHABLE", "STALE", "DELAY", "PROBE", "PERMANENT"}
        for line in out.splitlines():
            parts = line.split()
            if parts and parts[-1] in alive_states:
                return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _known_hosts() -> list[str]:
    """Hosts to try when the caller does not name one."""
    hosts: list[str] = []
    for entry in disc.recall():
        address = entry.get("address") or entry.get("host")
        if address and address not in hosts:
            hosts.append(address)
    # Also include hosts seen on the local network via the ARP cache, since a
    # phone that changed IP still shows up there.
    try:
        out = subprocess.run(
            ["ip", "neigh", "show"], capture_output=True, text=True, timeout=5
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].count(".") == 3:
                try:
                    addr = parts[0]
                except Exception:
                    continue
                if addr.startswith("192.168.") and addr not in hosts:
                    hosts.append(addr)
    except Exception:
        pass
    return hosts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Find an Android device's live adb port and connect to it."
    )
    parser.add_argument("--host", action="append", default=[], help="Host to try (repeatable)")
    parser.add_argument(
        "--no-mdns", action="store_true", help="Skip mDNS discovery"
    )
    parser.add_argument(
        "--full-scan", action="store_true", help="Sweep all ports on each known host"
    )
    parser.add_argument(
        "--auth-timeout", type=int, default=25, help="Seconds to wait for RSA authorization"
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument(
        "--discover-only", action="store_true", help="List endpoints without connecting"
    )
    args = parser.parse_args(argv)

    if args.discover_only:
        hosts = args.host or _known_hosts()
        candidates = candidate_endpoints(
            hosts, use_mdns=not args.no_mdns, full_scan=args.full_scan
        )
        live = []
        for entry in candidates:
            address = entry.get("address") or entry["host"]
            probe = disc.probe_port(address, entry["port"])
            if probe.mode != "none":
                merged = dict(entry)
                merged["address"] = address
                merged["mode"] = probe.mode
                live.append(merged)
        if args.json:
            print(json.dumps(live, indent=2))
        else:
            if not live:
                print("No live adb endpoints found.")
            for entry in live:
                print(f"{entry['address']}:{entry['port']}  {entry['mode']}  {entry.get('service','?')}")
        return 0 if live else 1

    serial, detail = discover_and_connect(
        hosts=args.host or None,
        auth_timeout=args.auth_timeout,
        full_scan=args.full_scan,
        use_mdns=not args.no_mdns,
    )

    if args.json:
        print(json.dumps({"serial": serial, **detail}, indent=2))
    else:
        if serial:
            print(f"Connected: {serial}")
            print(f"Method:   {detail.get('method')}")
        else:
            print("Could not connect.")
            for attempt in detail.get("errors", []):
                print(f"  {attempt['endpoint']}: {attempt['reason']}")
            if not detail.get("errors"):
                print("  No live adb endpoint was found.")

    return 0 if serial else 1


if __name__ == "__main__":
    sys.exit(main())
