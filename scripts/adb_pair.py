#!/usr/bin/env python3
"""Pair with an Android device's wireless-debugging TLS transport.

Why this exists
---------------
Android 11+ splits wireless debugging into two separate services on two
separate randomized ports:

* `_adb-tls-connect._tcp` - the connect port, used by `adb connect`.
* `_adb-tls-pairing._tcp` - the pairing port, used by `adb pair`.

Both rotate independently, and the pairing port is frequently the one the
user cannot see because the phone shows it only on the "Pair device with
pairing code" screen.

The pairing handshake itself (SPAKE2 key agreement, AES-128-GCM session
keys, X509 certificate exchange) is implemented correctly by the `adb pair`
binary, so this script's job is to find the right port and hand it over.
Re-implementing the crypto here would only create a second, worse version of
it.

The pairing certificate lands in the adb known-hosts store, not in
`~/.android/adbkey`. Once it exists, `adb connect` to the connect port needs
no dialog at all.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import adb_discover as disc  # noqa: E402

PAIRING_SERVICE = "_adb-tls-pairing._tcp.local"
CONNECT_SERVICE = "_adb-tls-connect._tcp.local"

# The pairing certificate is written to a protobuf file keyed by the device's
# mDNS GUID. It is NOT stored in ~/.android/adbkey and NOT in a file literally
# named adb_known_hosts.
KNOWN_HOSTS = os.path.expanduser("~/.android/adb_known_hosts.pb")


def run_adb(args: list[str], timeout: int = 40) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["adb", *args], capture_output=True, text=True, timeout=timeout
    )


def pairing_candidates(host: str | None = None) -> list[dict]:
    """Find ports that look like a pairing endpoint.

    mDNS is the primary source. The phone answers `_adb-tls-pairing._tcp`
    queries with an SRV record carrying the pairing port, and also with a
    PTR record naming the service instance.
    """
    found: dict[str, dict] = {}

    def add(entry: dict) -> None:
        key = f"{entry.get('address') or entry['host']}:{entry['port']}"
        if key not in found:
            found[key] = entry

    for entry in disc.mdns_scan(timeout=8.0):
        if entry.get("service") == "tls-pairing":
            add(entry)

    for entry in disc.adb_mdns_services():
        if entry.get("service") == "tls-pairing":
            add(entry)

    # Fall back to probing remembered and default ports for a TLS endpoint.
    # The pairing port cannot be told apart from the connect port by protocol
    # alone, so it is offered as a candidate rather than asserted. Trying the
    # connect port by mistake is harmless: the handshake fails with a
    # protocol fault and the script says so.
    hosts = [host] if host else []
    if not hosts:
        for entry in disc.recall():
            address = entry.get("address")
            if address and address not in hosts:
                hosts.append(address)

    ports = disc.load_known_ports()
    for address in hosts:
        for probe in disc.scan_host(address, ports):
            if probe.mode == "tls":
                add(
                    {
                        "host": address,
                        "port": probe.port,
                        "address": address,
                        "service": "tls-connect",
                        "source": "probe",
                    }
                )

    return list(found.values())


def connect_port_candidates(host: str) -> list[int]:
    """Ports that could be the TLS connect port on this device."""
    ports: list[int] = []
    for entry in disc.mdns_scan(timeout=6.0) + disc.adb_mdns_services():
        if entry.get("service") == "tls-connect":
            address = entry.get("address") or entry["host"]
            if address == host and entry["port"] not in ports:
                ports.append(entry["port"])
    return ports


def known_hosts_exists() -> bool:
    return os.path.exists(KNOWN_HOSTS)


def known_hosts_size() -> int:
    try:
        return os.path.getsize(KNOWN_HOSTS)
    except OSError:
        return 0


def pair(host: str, port: int, code: str) -> tuple[bool, str]:
    """Run `adb pair` and report the outcome."""
    endpoint = f"{host}:{port}"
    try:
        result = run_adb(["pair", endpoint, code], timeout=60)
    except subprocess.TimeoutExpired:
        return False, "timeout: adb pair did not finish"

    output = (result.stdout + result.stderr).strip()
    lowered = output.lower()

    if "successfully paired" in lowered or "paired to" in lowered:
        return True, output
    if "protocol fault" in lowered:
        return False, f"protocol fault: the port did not speak the pairing protocol ({output})"
    if "invalid pairing code" in lowered or "incorrect pairing code" in lowered:
        return False, f"the pairing code was rejected ({output})"
    if "connection refused" in lowered:
        return False, f"connection refused: {port} is not listening ({output})"
    if "failed to connect" in lowered:
        return False, f"could not reach {endpoint} ({output})"
    if "timed out" in lowered or "timeout" in lowered:
        return False, f"timed out reaching {endpoint} ({output})"
    return False, output or "adb pair failed without a message"


def parse_code(text: str) -> str | None:
    """Extract a six-digit pairing code from free-form text."""
    match = re.search(r"\b(\d{6})\b", text or "")
    return match.group(1) if match else None


def prompt_code() -> str:
    """Ask for the pairing code shown on the phone."""
    try:
        return input("Pairing code shown on the phone: ").strip()
    except EOFError:
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pair with an Android device's wireless-debugging transport."
    )
    parser.add_argument("--host", help="Device address (default: discovered automatically)")
    parser.add_argument("--port", type=int, help="Pairing port (default: discovered automatically)")
    parser.add_argument("--code", help="Six-digit pairing code from the phone")
    parser.add_argument(
        "--connect-port",
        type=int,
        help="Also try this connect port after pairing succeeds",
    )
    parser.add_argument(
        "--list", action="store_true", help="List pairing candidates and exit"
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    args = parser.parse_args(argv)

    if args.list:
        candidates = pairing_candidates(args.host)
        if args.json:
            print(json.dumps(candidates, indent=2))
        else:
            if not candidates:
                print("No pairing candidates found.")
                print("Turn on Wireless debugging on the phone and retry.")
            for entry in candidates:
                print(
                    f"{entry.get('address') or entry['host']}:{entry['port']}  "
                    f"{entry.get('service','?')}  source={entry.get('source','?')}"
                )
        return 0 if candidates else 1

    host = args.host
    port = args.port
    code = args.code or parse_code(os.environ.get("ADB_PAIRING_CODE", ""))

    # Resolve the device address when it was not given.
    if not host:
        candidates = pairing_candidates(None)
        if candidates:
            host = candidates[0].get("address") or candidates[0]["host"]
        else:
            print(
                "Could not determine the device address.\n"
                "Pass --host, or turn on Wireless debugging and retry.",
                file=sys.stderr,
            )
            return 1

    if not port:
        candidates = pairing_candidates(host)
        pairing_ports = [
            c for c in candidates if c.get("service") == "tls-pairing"
        ]
        if pairing_ports:
            port = pairing_ports[0]["port"]
        else:
            print(
                "Could not determine the pairing port.\n"
                "On the phone open Developer options -> Wireless debugging ->\n"
                "'Pair device with pairing code' and read the port from that screen,\n"
                "then pass it with --port.",
                file=sys.stderr,
            )
            return 1

    if not code:
        print(f"Pairing with {host}:{port}", file=sys.stderr)
        print(
            "On the phone: Developer options -> Wireless debugging ->\n"
            "'Pair device with pairing code'. The six-digit code appears there.",
            file=sys.stderr,
        )
        code = prompt_code()

    if not code or not re.fullmatch(r"\d{6}", code):
        print("A six-digit pairing code is required.", file=sys.stderr)
        return 1

    before = known_hosts_size()
    ok, message = pair(host, port, code)
    after = known_hosts_size()

    result = {
        "host": host,
        "port": port,
        "paired": ok,
        "message": message,
        "known_hosts": known_hosts_exists(),
        "known_hosts_bytes": after,
    }

    # After pairing, Android closes the pairing port and expects the connect
    # on a different one. Discover it and connect so the device is usable
    # straight away.
    if ok:
        connect_ports: list[int] = []
        if args.connect_port:
            connect_ports.append(args.connect_port)
        for candidate in connect_port_candidates(host):
            if candidate not in connect_ports:
                connect_ports.append(candidate)

        connect_output = ""
        connected = False
        for connect_port in connect_ports:
            connect_result = run_adb(
                ["connect", f"{host}:{connect_port}"], timeout=30
            )
            connect_output = (connect_result.stdout + connect_result.stderr).strip()
            if "connected to" in connect_output or "already connected" in connect_output:
                connected = True
                result["connect_port"] = connect_port
                break

        result["connect_output"] = connect_output
        result["connected"] = connected
        if connected:
            disc.remember_port(result["connect_port"])
        elif not connect_ports:
            result["connect_output"] = (
                "no connect port was advertised; read it from the phone's "
                "Wireless debugging screen"
            )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if ok:
            print(f"Paired successfully with {host}:{port}")
            if after > before:
                print(f"Pairing certificate stored ({after} bytes) in {KNOWN_HOSTS}")
            if result.get("connected"):
                print(f"Connected on port {result.get('connect_port')}")
            elif result.get("connect_output"):
                print(f"Connect: {result['connect_output']}")
        else:
            print(f"Pairing failed: {message}")
            if "protocol fault" in message:
                print(
                    "That port is probably the connect port, not the pairing port.\n"
                    "Read the port from 'Pair device with pairing code' on the phone.",
                    file=sys.stderr,
                )

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
