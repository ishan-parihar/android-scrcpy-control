"""Discover Android devices reachable for adb/scrcpy, including randomized
wireless-debugging ports.

Why this exists
---------------
Android 11+ "Wireless debugging" listens on a *randomized* TCP port and
re-randomizes it whenever wireless debugging is toggled. The port is normally
learned through mDNS (`_adb-tls-connect._tcp.local`), but:

* the advertisement is transient (it expires and is only refreshed periodically),
* `adb mdns services` only dumps adb's own cache, it does not actively query,
* Avahi/systemd-resolved mDNS is frequently disabled on Linux desktops, so the
  hostname is not resolvable.

This module therefore implements three independent discovery strategies and
probes candidate ports at the adb wire-protocol level, so a stale port can be
distinguished from a live one without waiting for a connection timeout.

adb wire protocol used for probing (verified against android-tools 37):

    offset  size  field
    0       4     command, e.g. b'CNXN'
    4       4     arg0 (version 0x01000001)
    8       4     arg1 (max payload 0x100000)
    12      4     payload length
    16      4     payload checksum (adb accepts any value in practice)
    20      4     magic, 0xB1A7B1BC
    24      N     payload

The magic number is validated by adbd: a wrong magic produces no reply at all,
which is why a naive probe appears to "time out" on a perfectly healthy port.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import socket
import shutil
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict

ADB_MAGIC = 0xB1A7B1BC
ADB_VERSION = 0x01000001
ADB_MAX_PAYLOAD = 0x100000
CNXN = 0x4E584E43

# Services advertised by an Android device. Order matters: the matcher picks
# the most specific service name, so `_adb-tls-pairing._tcp.local` is never
# mistaken for `_adb._tcp.local`.
ADB_SERVICES = {
    "_adb-tls-connect._tcp.local": "tls-connect",
    "_adb-tls-pairing._tcp.local": "tls-pairing",
    "_adb._tcp.local": "plain",
}


def classify_service(name: str) -> str | None:
    """Return the service kind for an mDNS name, or None if it is not adb.

    The naive `service in name` check is wrong here: the instance name
    `adb-X._adb-tls-pairing._tcp.local` contains the substring
    `_adb._tcp.local` nowhere, but other combinations do collide, and the
    order of the dictionary decides which wins. Matching the longest service
    name first makes the result deterministic and correct.

    The name comes in two forms.  An mDNS instance name carries the
    ".local" suffix, but the service type that avahi-browse is given as
    an argument does not, so both have to be recognised.
    """
    lowered = name.lower().rstrip(".")
    if not lowered.endswith(".local"):
        lowered += ".local"
    best: tuple[int, str] | None = None
    for service, kind in ADB_SERVICES.items():
        if service in lowered:
            if best is None or len(service) > best[0]:
                best = (len(service), kind)
    return best[1] if best else None

# Ports worth probing on a known host even when mDNS is silent.
DEFAULT_SCAN_PORTS = [5555]

STATE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
    "android-scrcpy-control")
STATE_FILE = os.path.join(STATE_DIR, "last-known.json")

# Every port this host has ever seen an adb endpoint on. Android picks these
# randomly in the ephemeral range, so remembering them lets the next lookup
# start from a known-good port instead of a blind sweep.
KNOWN_PORTS_FILE = os.path.join(STATE_DIR, "known-ports.json")

# Android allocates wireless-debugging ports from the ephemeral range, so a
# targeted probe of that range finds a live port quickly without scanning all
# 65535 ports.
EPHEMERAL_PORT_RANGE = range(32768, 60999)


def load_known_ports() -> list[int]:
    """Ports this host has previously seen an adb endpoint on."""
    ports: list[int] = []
    try:
        with open(KNOWN_PORTS_FILE) as fh:
            for value in json.load(fh):
                try:
                    ports.append(int(value))
                except (TypeError, ValueError):
                    continue
    except Exception:
        pass
    if not ports:
        ports = list(DEFAULT_SCAN_PORTS)
    return ports


def remember_port(port: int) -> None:
    """Record a port so future discovery probes it first."""
    ports = set(load_known_ports())
    ports.add(int(port))
    ordered = sorted(ports)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(KNOWN_PORTS_FILE, "w") as fh:
            json.dump(ordered, fh, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------
# mDNS
# --------------------------------------------------------------------------
def _mdns_encode_name(name: str) -> bytes:
    out = b""
    for label in name.split("."):
        if label:
            out += bytes([len(label)]) + label.encode()
    return out + b"\x00"


def _mdns_query(name: str, qtype: int = 12) -> bytes:
    header = struct.pack(">HHHHHH", 0x4A4D, 0, 1, 0, 0, 0)
    return header + _mdns_encode_name(name) + struct.pack(">HH", qtype, 0xFFFF)


def _mdns_parse_name(data: bytes, offset: int) -> tuple[str, int]:
    """Decode a (possibly compressed) DNS name. Returns (name, next_offset)."""
    labels: list[str] = []
    resume = None
    jumps = 0
    while offset < len(data):
        length = data[offset]
        if length == 0:
            offset += 1
            break
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                break
            pointer = struct.unpack(">H", data[offset : offset + 2])[0] & 0x3FFF
            if resume is None:
                resume = offset + 2
            offset = pointer
            jumps += 1
            if jumps > 16:  # malformed packet guard
                break
            continue
        offset += 1
        labels.append(data[offset : offset + length].decode("utf-8", "replace"))
        offset += length
    return ".".join(labels), (resume if resume is not None else offset)


def _mdns_parse(data: bytes) -> list[tuple[str, int, str]]:
    """Return [(name, rrtype, value)] for the records in a DNS message."""
    records: list[tuple[str, int, str]] = []
    try:
        import dns.message
        import dns.rdatatype

        msg = dns.message.from_wire(data)
    except Exception:
        return records

    for rrset in list(msg.answer) + list(msg.authority) + list(msg.additional):
        name = rrset.name.to_text()
        for rdata in rrset:
            rrtype = rrset.rdtype
            value = None
            try:
                if rrtype == dns.rdatatype.PTR:
                    value = rdata.target.to_text()
                elif rrtype == dns.rdatatype.SRV:
                    value = f"{rdata.target.to_text()}:{rdata.port}"
                elif rrtype in (dns.rdatatype.A, dns.rdatatype.AAAA):
                    value = rdata.address
            except AttributeError:
                pass
            if value is None:
                # Some responders (and dnspython's generic parsing) expose the
                # rdata in RFC 1035 wire form: "\\# <len> <hex>". A records
                # then need manual conversion back to dotted-quad, and SRV
                # records need the port recovered from the wire bytes.
                text = rdata.to_text()
                if rrtype == dns.rdatatype.SRV:
                    value = text if ":" in text else _decode_wire_srv(text, data)
                elif rrtype == dns.rdatatype.A:
                    value = _decode_wire_a(text)
                elif rrtype == dns.rdatatype.AAAA:
                    value = text
                else:
                    continue
            if not value:
                continue
            records.append((name, rrtype, value))
    return records


def _decode_wire_a(text: str) -> str | None:
    """Convert dnspython's wire-format A record text into a dotted-quad IP."""
    if not text.startswith("\\#"):
        return text if text and not text.startswith("\\") else None
    parts = text.split()
    if len(parts) < 3:
        return None
    try:
        raw = bytes.fromhex(parts[2])
    except ValueError:
        return None
    if len(raw) != 4:
        return None
    return ".".join(str(b) for b in raw)


def _decode_wire_srv(text: str, packet: bytes) -> str | None:
    """Recover host:port from an SRV record held in wire form.

    dnspython sometimes hands back the rdata as raw bytes with the record
    type unresolved, which happens when a responder sends an unusual record
    layout. The port sits at bytes 4 and 5 of the SRV rdata, and the target
    name follows it, so the port can still be read even when the name is not
    decoded cleanly.
    """
    if not text.startswith("\\#"):
        return None
    parts = text.split()
    if len(parts) < 3:
        return None
    try:
        raw = bytes.fromhex(parts[2])
    except ValueError:
        return None
    if len(raw) < 7:
        return None
    port = struct.unpack(">H", raw[4:6])[0]
    # The target name starts at byte 6 in uncompressed form.
    labels: list[str] = []
    offset = 6
    while offset < len(raw):
        length = raw[offset]
        if length == 0:
            break
        if length & 0xC0 == 0xC0:
            break
        offset += 1
        labels.append(raw[offset : offset + length].decode("utf-8", "replace"))
        offset += length
    host = ".".join(labels) or "unknown"
    return f"{host}:{port}"


def mdns_scan(timeout: float = 6.0) -> list[dict]:
    """Actively query mDNS for adb services. Returns candidate dicts.

    Unlike `adb mdns services` this sends real queries, which causes the
    device to answer immediately instead of waiting for its next scheduled
    announcement.

    Two rounds are needed: the first discovers the instance names via PTR
    records, the second asks for the SRV records that carry the port. Android
    answers the two query types in separate packets.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        # avahi-daemon normally owns port 5353.  SO_REUSEPORT lets a second
        # socket bind the same port, and joining the multicast group is what
        # makes the replies arrive.  Binding an ephemeral port instead
        # silently receives nothing, because the responders answer the
        # multicast group rather than the unicast source address.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    except OSError:
        pass
    try:
        mreq = struct.pack("4s4s", socket.inet_aton("224.0.0.251"),
                           socket.inet_aton("0.0.0.0"))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError:
        pass
    bound = False
    for port in (5353, 0):
        try:
            sock.bind(("", port))
            bound = True
            break
        except OSError:
            continue
    if not bound:
        try:
            sock.close()
        except OSError:
            pass
        return []

    sock.settimeout(0.5)
    found: dict[str, dict] = {}
    instances: set[str] = set()
    addresses: dict[str, str] = {}
    responder: dict[str, str] = {}

    def query(name: str, qtype: int) -> None:
        for _ in range(2):
            try:
                sock.sendto(_mdns_query(name, qtype), ("224.0.0.251", 5353))
            except OSError:
                pass
            time.sleep(0.1)

    def drain(seconds: float) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                return
            for name, rrtype, value in _mdns_parse(data):
                kind = classify_service(name)
                if kind is None:
                    continue
                if rrtype == 12:  # PTR -> instance name
                    instances.add(value.rstrip("."))
                elif rrtype == 33 and ":" in value:  # SRV -> host:port
                    host, _, port_s = value.rpartition(":")
                    try:
                        port = int(port_s)
                    except ValueError:
                        continue
                    host = host.rstrip(".")
                    key = f"{host}:{port}"
                    found[key] = {
                        "host": host,
                        "port": port,
                        "service": kind,
                        "source": "mdns",
                        "address": addresses.get(host),
                    }
                    # The responder's source address is the address the device
                    # is reachable on.  Recording it per-endpoint avoids
                    # confusing the device with this host when the A record
                    # is not part of the reply.
                    if addr and addr[0] and not addr[0].startswith("127."):
                        responder[host] = addr[0]
                elif rrtype in (1, 28):  # A / AAAA
                    addresses[name.rstrip(".")] = value

    # Round 1: PTR queries reveal the service instance names.
    for service in ADB_SERVICES:
        query(service, 12)
    drain(min(3.0, timeout))

    # Round 2: SRV queries on each instance reveal host and port.
    for instance in list(instances):
        query(instance, 33)
    drain(max(1.0, timeout - 3.0))

    sock.close()

    # Resolve hostnames to addresses if the A record was not bundled.
    for entry in found.values():
        host = entry["host"]
        if not entry.get("address"):
            resolved = _resolve_host(host)
            if resolved:
                entry["address"] = resolved
        if not entry.get("address"):
            # The responder's own source address is the address the device is
            # reachable on.  Falling back to a local address here would point
            # at this host instead of the phone.
            source = responder.get(host)
            if source:
                entry["address"] = source
                entry["address_source"] = "responder"
        if not entry.get("address"):
            # Last resort: the reverse-resolved name may carry an address.
            reverse = _reverse_resolve(host)
            if reverse:
                entry["address"] = reverse
                entry["address_source"] = "reverse"
    return list(found.values())


def _local_ips() -> list[str]:
    """Local IPv4 addresses, most-likely-first (the default route source)."""
    ips: list[str] = []
    primary = _local_ip_on_default_route()
    if primary:
        ips.append(primary)
    try:
        out = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=5
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts:
                addr = parts[parts.index("inet") + 1].split("/")[0]
                if addr not in ips:
                    ips.append(addr)
    except Exception:
        pass
    return ips


def avahi_browse(timeout: float = 6.0) -> list[dict]:
    """Read adb services through avahi, which already owns port 5353.

    A raw multicast query cannot bind an ephemeral port when avahi-daemon is
    running, because the replies go to the mDNS multicast group and only a
    socket joined to that group receives them.  avahi is the responder's
    peer and already does this correctly, so asking it is both more reliable
    and cheaper than duplicating the multicast plumbing.

    The resolve step often fails because the phone's mDNS hostname is not
    published as a host record, so the address is recovered from the
    neighbour table by MAC instead.
    """
    if not shutil.which("avahi-browse"):
        return []

    entries: list[dict] = []
    # The service type is a positional argument, one per invocation.
    # Passing more than one is an error, and "-t" is the terminate flag
    # rather than a type filter, so the three adb service types each get
    # their own run.
    for service_type in ("_adb-tls-connect._tcp", "_adb._tcp",
                         "_adb-tls-pairing._tcp"):
        try:
            proc = subprocess.run(
                ["avahi-browse", "-rtpr", service_type],
                capture_output=True, text=True, timeout=timeout + 4,
            )
        except (OSError, subprocess.SubprocessError):
            continue

        kind = classify_service(service_type)
        if kind is None:
            continue
        for line in proc.stdout.splitlines():
            if "=" not in line:
                continue
            # The parsable format is a semicolon separated list of
            # key=value pairs, so the address is read from its own key
            # rather than from the start of the line.
            fields = {}
            for part in line.split(";"):
                if "=" not in part:
                    continue
                key, value = part.split("=", 1)
                fields[key.strip()] = value.strip()
            address = fields.get("address") or fields.get("ip")
            if not address or address.count(".") != 3:
                continue
            try:
                port = int(fields.get("port"))
            except (TypeError, ValueError):
                port = None
            hostname = fields.get("host") or fields.get("hostname") or ""
            entries.append(
                {
                    "host": hostname or address,
                    "port": port,
                    "service": kind,
                    "source": "avahi",
                    "address": address,
                }
            )
    return entries


def adb_mdns_connect_port() -> list[dict]:
    """Ask adb itself to resolve the mDNS service names.

    Modern adb ships a Rust mDNS implementation that resolves the service
    names even when the system resolver cannot, and it already knows the
    randomized port.  It registers the resolved endpoint as a device, so the
    address can be read back from `adb devices`.
    """
    entries: list[dict] = []

    # `adb mdns check` makes adb resolve the names it knows about.
    try:
        subprocess.run(["adb", "mdns", "check"], capture_output=True,
                       text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        out = subprocess.run(["adb", "devices"], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []

    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2:
            continue
        serial = parts[0]
        if "_adb-tls-connect._tcp" not in serial and "_adb._tcp" not in serial:
            continue
        kind = classify_service(serial)
        if kind is None:
            continue
        # The serial is "<instance>._adb-tls-connect._tcp".  adb registered
        # the resolved address separately, so find it by matching the
        # instance name against the known device list.
        instance = serial.rsplit("._adb", 1)[0]
        address = _address_for_instance(instance)
        entries.append(
            {
                "host": instance,
                "port": None,
                "service": kind,
                "source": "adb-mdns-name",
                "address": address,
            }
        )
    return entries


def _address_for_instance(instance: str) -> str | None:
    """Find the IP of an mDNS instance using the neighbour table."""
    if not instance:
        return None
    try:
        proc = subprocess.run(["ip", "neigh", "show"], capture_output=True,
                              text=True, timeout=6)
    except (OSError, subprocess.SubprocessError):
        return None

    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0].count(".") != 3:
            continue
        name = parts[-1].lower()
        if name.startswith(instance.lower()) or instance.lower().startswith(name):
            return parts[0]
    return None


def adb_mdns_services() -> list[dict]:
    """Read adb's own mDNS cache. Cheap, but only populated when the adb
    server happened to observe an announcement."""
    try:
        out = subprocess.run(
            ["adb", "mdns", "services"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except Exception:
        return []
    entries = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3 or "_tcp" not in parts[1]:
            continue
        kind = classify_service(parts[1])
        if kind is None:
            continue
        endpoint = parts[2]
        host, _, port_s = endpoint.rpartition(":")
        try:
            entries.append(
                {
                    "host": host,
                    "port": int(port_s),
                    "service": kind,
                    "source": "adb-mdns",
                    "address": host,
                }
            )
        except ValueError:
            continue
    return entries


def _local_ip_on_default_route() -> str | None:
    try:
        out = subprocess.run(
            ["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5
        ).stdout
        for token in out.split():
            if token == "src":
                idx = out.split().index(token)
                parts = out.split()
                return parts[idx + 1]
    except Exception:
        pass
    return None


def _resolve_host(host: str) -> str | None:
    try:
        info = socket.getaddrinfo(host, None, socket.AF_INET)
        return info[0][4][0]
    except Exception:
        return None


def _reverse_resolve(host: str) -> str | None:
    """Find the IPv4 address of an mDNS hostname without a DNS resolver.

    The responder's own name is often the device's hostname, and the phone
    publishes it in its own mDNS records, so the address can be recovered
    from the neighbour table by matching the reverse name.  avahi's
    reverse lookup is tried first because it understands the .local zone.
    """
    name = host.rstrip(".")
    if not name:
        return None

    if shutil.which("avahi-resolve"):
        try:
            proc = subprocess.run(["avahi-resolve", "-n", name],
                                  timeout=6, capture_output=True, text=True)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].count(".") == 3:
                        return parts[1]
        except (OSError, subprocess.SubprocessError):
            pass

    # Fall back to the neighbour table: the phone's mDNS hostname matches the
    # name in its DHCP/hostname registration.
    try:
        proc = subprocess.run(["ip", "neigh", "show"], timeout=6,
                              capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None

    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[0].count(".") == 3:
            continue
        if parts[-1].lower().startswith(name.lower()) or \
                name.lower().startswith(parts[-1].lower()):
            return parts[0]
    return None


# --------------------------------------------------------------------------
# Protocol probe
# --------------------------------------------------------------------------
@dataclass
class PortProbe:
    host: str
    port: int
    reachable: bool = False
    mode: str = "none"  # "plain" | "tls" | "none"
    service: str = ""
    source: str = "probe"
    error: str = ""
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def probe_port(host: str, port: int, timeout: float = 4.0, retries: int = 2) -> PortProbe:
    """Talk the adb protocol far enough to classify the endpoint.

    A live adbd answers the CNXN packet with either:
      * b'AUTH'  -> plaintext transport, RSA key authentication required
      * b'STLS'  -> TLS transport, certificate trust required (paired device)
    A port that is open but not adbd (or a stale adbd) answers nothing.

    The timeout defaults to 4 seconds rather than 2 because a phone that has
    seen several rejected auth attempts stops answering the banner entirely
    for a short while. Probing too eagerly during that window makes a healthy
    device look dead, so the probe retries once after a short pause before
    declaring the endpoint dead.
    """
    result = PortProbe(host=host, port=port)
    last_error = ""

    for attempt in range(retries + 1):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((host, port))
        except Exception as exc:
            last_error = type(exc).__name__
            sock.close()
            if attempt < retries:
                time.sleep(2.0)
                continue
            result.error = last_error
            return result

        result.reachable = True
        payload = b"host::features=shell_v2,cmd,stat_v2\x00"
        packet = struct.pack(
            "<6I", CNXN, ADB_VERSION, ADB_MAX_PAYLOAD, len(payload), 0, ADB_MAGIC
        ) + payload
        try:
            sock.sendall(packet)
            reply = sock.recv(64)
        except Exception as exc:
            last_error = type(exc).__name__
            sock.close()
            if attempt < retries:
                time.sleep(2.0)
                continue
            result.error = last_error
            return result

        if reply[:4] == b"AUTH":
            result.mode = "plain"
            result.service = "_adb._tcp"
        elif reply[:4] == b"STLS":
            result.mode = "tls"
            result.service = "_adb-tls-connect._tcp"
        elif reply[:4] == b"CNXN":
            result.mode = "plain"
            result.service = "_adb._tcp"
            result.extra["already_connected"] = True
        else:
            result.mode = "none"
            result.error = "no-adb-banner"
        sock.close()
        return result

    result.error = last_error
    return result


def scan_host(host: str, ports: list[int], timeout: float = 2.0) -> list[PortProbe]:
    """Probe many ports on one host concurrently."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(64, max(1, len(ports)))) as pool:
        futures = {pool.submit(probe_port, host, p, timeout): p for p in ports}
        out = []
        for future in concurrent.futures.as_completed(futures):
            try:
                out.append(future.result())
            except Exception:
                continue
    return sorted(out, key=lambda p: p.port)


def scan_host_ports(
    host: str,
    low: int = 1024,
    high: int = 65535,
    timeout: float = 1.0,
    ephemeral_only: bool = False,
) -> list[PortProbe]:
    """Full TCP sweep followed by an adb protocol probe on open ports.

    Only the protocol probe matters: a random open port (SSH, a web server)
    is rejected because it never answers the CNXN packet.

    With `ephemeral_only` the sweep is restricted to the range Android draws
    its randomized wireless-debugging ports from, which covers the realistic
    case in a fraction of the time.
    """
    open_ports: list[int] = []
    live_probes: list[PortProbe] = []

    def tcp_check(port: int) -> int | None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect((host, port))
            return port
        except Exception:
            return None
        finally:
            s.close()

    if ephemeral_only:
        candidates = [p for p in EPHEMERAL_PORT_RANGE if low <= p <= high]
    else:
        candidates = list(range(low, high + 1))

    workers = 256
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(tcp_check, candidates, chunksize=64):
            if result:
                open_ports.append(result)

    for port in open_ports:
        probe = probe_port(host, port, timeout=max(2.0, timeout))
        if probe.mode != "none":
            live_probes.append(probe)
            remember_port(port)
    return sorted(live_probes, key=lambda p: p.port)


def local_subnets() -> list[str]:
    """The /24 prefixes of the subnets the phone could actually be on.

    Only the subnet on the default route is considered.  The docker and
    libvirt bridges also have IPv4 addresses, but a phone is not on them
    and sweeping them wastes most of the scan time.
    """
    prefixes = []
    default = _default_route_prefix()
    if default:
        prefixes.append(default)
    for address in _local_ips():
        parts = address.split(".")
        if len(parts) != 4:
            continue
        try:
            if int(parts[0]) == 127:
                continue
        except ValueError:
            continue
        prefix = ".".join(parts[:3])
        if prefix not in prefixes and prefix == default:
            prefixes.append(prefix)
    return prefixes


def _default_route_prefix() -> str | None:
    """The /24 prefix of the interface that carries the default route."""
    try:
        result = subprocess.run(["ip", "route", "show", "default"],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"default via \S+ dev (\S+)", result.stdout)
    device = match.group(1) if match else None
    if device is None:
        return None
    try:
        result = subprocess.run(["ip", "-4", "addr", "show", "dev", device],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"inet (\d+\.\d+\.\d+)\.\d+", result.stdout)
    return match.group(1) if match else None


def live_hosts(prefixes: list[str], timeout: float = 0.4) -> list[str]:
    """Find the hosts that are up, cheaply.

    Two passes: a TCP connect on the ports Android actually uses, and an
    ICMP echo for the rest.  A phone with wireless debugging on may only
    be listening on one random port, so the TCP pass cannot rely on a
    fixed port being open; ICMP covers that case.

    The ICMP pass uses a raw socket when the process is allowed to open
    one, because spawning 254 `ping` processes takes a minute.  Without
    that privilege it falls back to the system ping, which is correct but
    slow.
    """
    hosts = [f"{prefix}.{last}" for prefix in prefixes for last in range(1, 255)]
    found: set[str] = set()

    def tcp_alive(host: str) -> str | None:
        for port in (5555, 5554, 8008, 9000, 80, 443, 22, 8080, 8022, 7911, 7878):
            try:
                sock = socket.create_connection((host, port), timeout=timeout)
                sock.close()
                return host
            except OSError:
                continue
        return None

    with concurrent.futures.ThreadPoolExecutor(128) as pool:
        for result in pool.map(tcp_alive, hosts):
            if result:
                found.add(result)

    missing = [h for h in hosts if h not in found]
    if not missing:
        return sorted(found)

    pinged = _ping_hosts(missing)
    found.update(pinged)
    return sorted(found)


def _ping_hosts(hosts: list[str]) -> set[str]:
    """Ping every host and return the ones that answered."""
    # The fast path: one raw socket, one echo request per host.
    try:
        raw = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    except (PermissionError, OSError):
        raw = None

    if raw is not None:
        alive: set[str] = set()
        try:
            raw.setblocking(False)
            ident = os.getpid() & 0xFFFF
            # The payload must make the whole packet even, or the checksum
            # loop reads one byte past the end.
            payload = b"android-probe" + b"\0"
            for index, host in enumerate(hosts):
                header = struct.pack("!BBHHH", 8, 0, 0, ident, index & 0xFFFF)
                packet = header + payload
                checksum = 0
                for offset in range(0, len(packet), 2):
                    checksum += (packet[offset] << 8) + packet[offset + 1]
                checksum = (checksum >> 16) + (checksum & 0xFFFF)
                checksum = (checksum & 0xFFFF) + (checksum >> 16)
                checksum = ~checksum & 0xFFFF
                packet = packet[:2] + struct.pack("!H", checksum) + packet[4:]
                try:
                    raw.sendto(packet, (host, 0))
                except OSError:
                    continue

            deadline = time.time() + 2.0
            while time.time() < deadline:
                try:
                    data, address = raw.recvfrom(1024)
                except (BlockingIOError, socket.timeout):
                    continue
                except OSError:
                    break
                if len(data) < 28:
                    continue
                # The ICMP type is at offset 20 in the IPv4 header.  Type 0
                # is an echo reply, which is the answer to our request.
                if data[20] != 0:
                    continue
                alive.add(address[0])
            return alive
        finally:
            raw.close()

    # The slow path: the system ping, one process per host.
    alive = set()

    def ping(host: str) -> str | None:
        try:
            proc = subprocess.run(["ping", "-c", "1", "-W", "1", host],
                                  capture_output=True, timeout=3)
            if proc.returncode == 0:
                return host
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    with concurrent.futures.ThreadPoolExecutor(64) as pool:
        for result in pool.map(ping, hosts):
            if result:
                alive.add(result)
    return alive


def scan_network(
    prefixes: list[str] | None = None,
    low: int = 32768,
    high: int = 60999,
    timeout: float = 0.35,
    progress=None,
    prefilter: bool = True,
) -> list[PortProbe]:
    """Find every adb endpoint on the local network.

    This is the fallback for the case that breaks mDNS: the phone's IP
    changed, or the mDNS responder is unreachable, so nothing is announced
    and nothing is remembered.  A phone with wireless debugging on listens
    on one randomized port in the ephemeral range, so the sweep covers that
    range across every host in the subnet and then speaks the adb protocol
    to whatever answered.

    The protocol probe is what makes this reliable.  A TCP connect only
    proves something is listening; the CNXN exchange proves it is adb.

    With `prefilter` only the hosts that answer ICMP or a common port are
    swept, which turns a multi-minute scan into a few seconds.  It is on by
    default because a phone that blocks pings is rare.  A phone that both
    blocks pings and only listens on a random port would be missed, so
    `android discover --network --full` sweeps every address.
    """
    prefixes = prefixes or local_subnets()
    if not prefixes:
        return []

    if prefilter:
        hosts = live_hosts(prefixes)
        if progress:
            progress(f"{len(hosts)} live host(s) found")
    else:
        hosts = [f"{prefix}.{last}" for prefix in prefixes for last in range(1, 255)]

    candidates = [p for p in EPHEMERAL_PORT_RANGE if low <= p <= high]
    # The fixed ports are cheap to include and cover rooted phones that
    # keep adbd on 5555.
    candidates = sorted(set(candidates) | {5554, 5555, 5556, 5557, 5558})

    total = len(hosts) * len(candidates)
    if progress:
        progress(f"sweeping {len(hosts)} hosts x {len(candidates)} ports "
                 f"({total} probes)")

    def tcp_check(target):
        host, port = target
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect((host, port))
            return port
        except Exception:
            return None
        finally:
            s.close()

    open_by_host: dict[str, list[int]] = {}
    targets = [(host, port) for host in hosts for port in candidates]
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=768) as pool:
        for (host, port), result in zip(targets, pool.map(tcp_check, targets,
                                                          chunksize=128)):
            done += 1
            if result:
                open_by_host.setdefault(host, []).append(port)
            if progress and done % 200000 == 0:
                progress(f"  {done}/{total} probes")

    if progress:
        progress(f"probing {sum(len(v) for v in open_by_host.values())} open ports")

    live: list[PortProbe] = []
    for host, ports in open_by_host.items():
        for probe in scan_host(host, sorted(ports), timeout=max(2.0, timeout)):
            if probe.mode != "none":
                live.append(probe)
                remember_port(probe.port)
    return sorted(live, key=lambda p: (p.host, p.port))


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
def load_state() -> dict:
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(STATE_FILE, "w") as fh:
            json.dump(state, fh, indent=2)
    except Exception:
        pass


def remember(endpoint: dict) -> None:
    state = load_state()
    state[endpoint["key"]] = endpoint
    state["_last"] = endpoint
    save_state(state)


def recall(host: str | None = None) -> list[dict]:
    state = load_state()
    entries = []
    for key, value in state.items():
        if key.startswith("_") or not isinstance(value, dict):
            continue
        if host and value.get("host") != host:
            continue
        entries.append(value)
    return entries


# --------------------------------------------------------------------------
# High level discovery
# --------------------------------------------------------------------------
def discover(
    hosts: list[str] | None = None,
    scan: bool = False,
    mdns_timeout: float = 6.0,
    scan_ports: list[int] | None = None,
    mdns: bool = True,
) -> list[dict]:
    """Return every known adb endpoint, each classified by transport mode.

    The mDNS sources can be turned off, which is what a host with mDNS
    turned off looks like.  The real query sends packets to the multicast
    group, so it finds a phone however adb answers, and a host that must
    not see it needs the query itself to be skipped.
    """
    candidates: dict[str, dict] = {}
    pending: list[dict] = []

    def add(entry: dict) -> None:
        host = entry.get("host")
        port = entry.get("port")
        if not host or port is None:
            # A source that knows the address but not the port cannot form a
            # usable endpoint on its own.  Keep it aside so that a later
            # source can supply the missing half.
            pending.append(entry)
            return
        key = f"{host}:{port}"
        existing = candidates.get(key)
        if existing:
            existing.update({k: v for k, v in entry.items() if v})
            return
        candidates[key] = entry

    if mdns:
        for entry in mdns_scan(mdns_timeout):
            add(entry)
        for entry in adb_mdns_services():
            add(entry)
        for entry in adb_mdns_connect_port():
            add(entry)
        for entry in avahi_browse(mdns_timeout):
            add(entry)
    for entry in recall():
        add(entry)

    if hosts:
        for host in hosts:
            ports = scan_ports if scan_ports is not None else DEFAULT_SCAN_PORTS
            for probe in scan_host(host, ports):
                if probe.mode != "none":
                    add(probe.as_dict())

    # A pending entry carries an address or a service name but no port.
    # Probe the address so the endpoint becomes usable, and use the pending
    # service name to match the result.
    for entry in pending:
        address = entry.get("address")
        if not address:
            continue
        for probe in scan_host(address, DEFAULT_SCAN_PORTS):
            if probe.mode == "none":
                continue
            merged = dict(probe.as_dict())
            merged.setdefault("service", entry.get("service", ""))
            if entry.get("service") and not merged.get("service"):
                merged["service"] = entry["service"]
            merged["mdns_source"] = entry.get("source", "")
            add(merged)

    if scan:
        targets = hosts or []
        if not targets:
            for entry in list(candidates.values()):
                address = entry.get("address")
                if address and address not in targets:
                    targets.append(address)
        for host in targets:
            for probe in scan_host_ports(host):
                add(probe.as_dict())

    results = []
    for key, entry in candidates.items():
        entry["key"] = key
        address = entry.get("address") or entry["host"]
        # A hostname needs an address to probe; a literal IP is its own address.
        entry["address"] = address
        results.append(entry)
    return results


def classify(candidates: list[dict]) -> list[dict]:
    """Probe every candidate so the caller knows whether it is live."""
    out = []
    for entry in candidates:
        address = entry.get("address") or entry.get("host")
        if not address:
            # Nothing to probe means nothing was actually verified now.
            merged = dict(entry)
            merged["reachable"] = False
            merged["probe_error"] = "no address to probe"
            out.append(merged)
            continue
        probe = probe_port(address, entry["port"])
        merged = dict(entry)
        merged.update(
            {
                "address": address,
                "reachable": probe.reachable,
                # The transport is what the probe just saw, never what a
                # stale cache remembered.  A remembered mode would make a
                # dead endpoint look live, which is worse than "unknown".
                "mode": probe.mode,
                "probe_error": probe.error,
                "key": f"{entry['host']}:{entry['port']}",
            }
        )
        # A remembered mode is still useful context, but it is history and
        # must be kept under a name that cannot be mistaken for the live
        # transport.
        if probe.mode == "none" and entry.get("mode") not in (None, "none", "unknown"):
            merged["last_seen_mode"] = entry["mode"]
        out.append(merged)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Discover Android adb endpoints and their randomized ports."
    )
    parser.add_argument("--host", action="append", default=[], help="Host to probe (repeatable)")
    parser.add_argument("--scan", action="store_true", help="Full TCP sweep of each host")
    parser.add_argument(
        "--mdns-timeout", type=float, default=6.0, help="Seconds to listen for mDNS replies"
    )
    parser.add_argument("--port", action="append", type=int, default=[], help="Port to probe")
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    parser.add_argument("--no-probe", action="store_true", help="Skip protocol probing")
    args = parser.parse_args(argv)

    candidates = discover(
        hosts=args.host,
        scan=args.scan,
        mdns_timeout=args.mdns_timeout,
        scan_ports=args.port or None,
    )
    if not args.no_probe:
        candidates = classify(candidates)

    if args.json:
        print(json.dumps(candidates, indent=2))
    else:
        if not candidates:
            print("No adb endpoints discovered.")
        for entry in candidates:
            flags = []
            if entry.get("reachable"):
                flags.append("live")
            if entry.get("mode") in ("plain", "tls"):
                flags.append(entry["mode"])
            print(
                f"{entry['key']:<32} {entry.get('address',''):<16} "
                f"{entry.get('service','?'):<24} source={entry.get('source','?'):<10} "
                f"{' '.join(flags)}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
