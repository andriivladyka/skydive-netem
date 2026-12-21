"""Short passive captures of one client's flows (Linux AF_PACKET, no libpcap).

Used to answer "which remote host is this client streaming to right now?"
without needing tcpdump on the middlebox.
"""

from __future__ import annotations

import ipaddress
import select
import socket
import struct
import time
from collections import defaultdict

ETH_P_ALL = 0x0003
ETH_P_IP, ETH_P_IPV6, ETH_P_8021Q, ETH_P_8021AD = 0x0800, 0x86DD, 0x8100, 0x88A8
PROTOS = {6: "tcp", 17: "udp", 1: "icmp", 58: "icmp6"}
MAX_SECONDS = 5.0


def _mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def parse_frame(frame: bytes):
    """Return (src_mac, dst_mac, proto, src_ip, dst_ip, sport, dport, ip_len) or None."""
    if len(frame) < 14:
        return None
    dst, src = _mac(frame[0:6]), _mac(frame[6:12])
    (ethertype,) = struct.unpack_from("!H", frame, 12)
    off = 14
    while ethertype in (ETH_P_8021Q, ETH_P_8021AD) and len(frame) >= off + 4:
        (ethertype,) = struct.unpack_from("!H", frame, off + 2)
        off += 4
    if ethertype == ETH_P_IP and len(frame) >= off + 20:
        ihl = (frame[off] & 0x0F) * 4
        (total,) = struct.unpack_from("!H", frame, off + 2)
        proto = frame[off + 9]
        sip = str(ipaddress.IPv4Address(frame[off + 12:off + 16]))
        dip = str(ipaddress.IPv4Address(frame[off + 16:off + 20]))
        l4 = off + ihl
        length = total
    elif ethertype == ETH_P_IPV6 and len(frame) >= off + 40:
        (payload,) = struct.unpack_from("!H", frame, off + 4)
        proto = frame[off + 6]
        sip = str(ipaddress.IPv6Address(frame[off + 8:off + 24]))
        dip = str(ipaddress.IPv6Address(frame[off + 24:off + 40]))
        l4 = off + 40
        length = payload + 40
    else:
        return None
    sport = dport = None
    if proto in (6, 17) and len(frame) >= l4 + 4:
        sport, dport = struct.unpack_from("!HH", frame, l4)
    return src, dst, PROTOS.get(proto, str(proto)), sip, dip, sport, dport, length


def aggregate(frames, mac: str, seconds: float) -> list[dict]:
    """Group frames to/from ``mac`` by (proto, local port, remote ip, remote port)."""
    mac = mac.lower()
    flows: dict[tuple, dict] = defaultdict(lambda: {"packets_out": 0, "packets_in": 0, "bytes_out": 0, "bytes_in": 0})
    for frame in frames:
        p = parse_frame(frame)
        if not p:
            continue
        src, dst, proto, sip, dip, sport, dport, length = p
        if src == mac:
            key, direction = (proto, sip, sport, dip, dport), "out"
        elif dst == mac:
            key, direction = (proto, dip, dport, sip, sport), "in"
        else:
            continue
        f = flows[key]
        f["packets_" + direction] += 1
        f["bytes_" + direction] += length
    out = []
    for (proto, lip, lport, rip, rport), f in flows.items():
        packets = f["packets_out"] + f["packets_in"]
        out.append({
            "proto": proto, "local_ip": lip, "local_port": lport, "remote_ip": rip, "remote_port": rport,
            **f, "pps": round(packets / seconds, 1), "kbps": round((f["bytes_out"] + f["bytes_in"]) * 8 / seconds / 1000, 1),
        })
    out.sort(key=lambda f: f["packets_out"] + f["packets_in"], reverse=True)
    return out


def capture(dev: str, seconds: float, max_frames: int = 200_000) -> list[bytes]:
    seconds = max(0.2, min(float(seconds), MAX_SECONDS))
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))  # type: ignore[attr-defined]
    frames: list[bytes] = []
    try:
        s.bind((dev, 0))
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        end = time.monotonic() + seconds
        while len(frames) < max_frames:
            left = end - time.monotonic()
            if left <= 0:
                break
            if select.select([s], [], [], left)[0]:
                frames.append(s.recv(128))  # headers are enough
    finally:
        s.close()
    return frames


def sample(dev: str, mac: str, seconds: float = 1.5, limit: int = 50) -> list[dict]:
    seconds = max(0.2, min(float(seconds), MAX_SECONDS))
    return aggregate(capture(dev, seconds), mac, seconds)[:limit]
