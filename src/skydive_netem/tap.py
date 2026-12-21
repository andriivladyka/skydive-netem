"""Continuous passive accounting of one client's traffic (Linux AF_PACKET).

A tap listens on the bridge port that faces the client. Frames the client
sends are seen as they arrive (before any impairment); frames sent to the
client are seen as they leave the port (after the impairment), so the
counts match what the client itself sends and receives.

The kernel filters frames by the client's MAC (classic BPF), and only the
first 96 bytes of each frame are copied. The tap keeps:

* per-second totals (bytes and packets in each direction) for an hour, and
* every packet's timestamp, direction, protocol, client port and length for
  the last few minutes, so the client can ask "how many packets did these
  ports send and receive between t0 and t1".

Frames exchanged with the bridge host itself (this API, SSH) are not the
client's network traffic and are skipped.
"""

from __future__ import annotations

import ctypes
import logging
import socket
import struct
import threading
import time
from collections import deque

from .flows import ETH_P_ALL

log = logging.getLogger(__name__)

SNAPLEN = 96
KEEP_PACKETS_S = 300.0
KEEP_BUCKETS_S = 3600
MAX_PACKETS = 1_000_000
IDLE_STOP_S = 900.0  # stop a tap nobody has asked about for this long
SO_ATTACH_FILTER, SO_TIMESTAMPNS, SO_RCVBUFFORCE = 26, 35, 33
SOL_PACKET, PACKET_STATISTICS = 263, 6

UP, DOWN = 0, 1  # client -> network, network -> client
CHECK_EVERY = 256  # packets between housekeeping checks while traffic flows (it also runs when idle)
PROTO_NAMES = {6: "tcp", 17: "udp", 1: "icmp", 58: "icmp6"}


def mac_filter(mac: str) -> list[tuple[int, int, int, int]]:
    """cBPF program accepting frames whose source or destination is ``mac``."""
    b = bytes.fromhex(mac.replace(":", ""))
    hi, lo = int.from_bytes(b[:2], "big"), int.from_bytes(b[2:], "big")
    ld_w, ld_h, jeq, ret = 0x20, 0x28, 0x15, 0x06
    return [
        (ld_w, 0, 0, 2), (jeq, 0, 2, lo),          # dst[2:6] == lo ?
        (ld_h, 0, 0, 0), (jeq, 4, 0, hi),          # dst[0:2] == hi -> accept
        (ld_w, 0, 0, 8), (jeq, 0, 3, lo),          # src[2:6] == lo ?
        (ld_h, 0, 0, 6), (jeq, 0, 1, hi),          # src[0:2] == hi -> accept
        (ret, 0, 0, SNAPLEN), (ret, 0, 0, 0),
    ]


def run_filter(program, frame: bytes) -> bool:
    """Tiny cBPF interpreter for the instructions mac_filter uses (for tests)."""
    pc, acc = 0, 0
    while True:
        code, jt, jf, k = program[pc]
        if code == 0x20:
            acc = int.from_bytes(frame[k:k + 4], "big")
        elif code == 0x28:
            acc = int.from_bytes(frame[k:k + 2], "big")
        elif code == 0x15:
            pc += jt if acc == k else jf
        elif code == 0x06:
            return k > 0
        pc += 1


class Tap:
    def __init__(self, dev: str, mac: str, skip_mac: str = "", offloads=None):
        self.dev, self.mac, self.skip_mac = dev, mac.lower(), skip_mac.lower()
        self.offloads = offloads  # GRO is held off on the port while the tap runs, so packets are counted as sent
        self._mac = bytes.fromhex(self.mac.replace(":", ""))
        self._skip = bytes.fromhex(self.skip_mac.replace(":", "")) if self.skip_mac else b""
        self.started = time.time()
        self.last_used = time.monotonic()
        self.packets: deque[tuple[float, int, str, int | None, int]] = deque()
        self.buckets: dict[int, list[int]] = {}  # second -> [up_bytes, down_bytes, up_packets, down_packets]
        self.kernel_drops = 0
        self.error = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # lifecycle -------------------------------------------------------------------
    def start(self) -> "Tap":
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"tap-{self.dev}")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _open(self) -> socket.socket:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))  # type: ignore[attr-defined]
        prog = mac_filter(self.mac)
        buf = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *i) for i in prog))
        self._filter_buf = buf  # must outlive the setsockopt call
        s.setsockopt(socket.SOL_SOCKET, SO_ATTACH_FILTER, struct.pack("HL", len(prog), ctypes.addressof(buf)))
        try:
            s.setsockopt(socket.SOL_SOCKET, SO_RCVBUFFORCE, 16 << 20)
        except OSError:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 << 20)
        s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
        s.bind((self.dev, 0))
        s.settimeout(0.5)
        return s

    def _run(self) -> None:
        holder = f"tap:{self.mac}"
        if self.offloads:
            try:
                self.offloads.hold(self.dev, holder)
            except Exception as e:
                log.warning("Could not turn GRO off on %s; packet counts may be low: %s", self.dev, e)
        try:
            self._capture()
        finally:
            if self.offloads:
                try:
                    self.offloads.release(self.dev, holder)
                except Exception as e:
                    log.warning("Could not release GRO on %s: %s", self.dev, e)

    def _capture(self) -> None:
        try:
            s = self._open()
        except OSError as e:
            self.error = f"Cannot open a capture on {self.dev}: {e}"
            log.error(self.error)
            return
        log.info("Tap on %s for %s started", self.dev, self.mac)
        # The hot loop is kept minimal: at gigabit rates it sees 80,000+ frames a second.
        last_trim, count = time.monotonic(), 0
        recv, add, unpack, cmsg = s.recvmsg, self.add, struct.Struct("qq").unpack_from, socket.CMSG_SPACE(16)
        try:
            while not self._stop.is_set():
                try:
                    frame, anc, _, _ = recv(SNAPLEN, cmsg)
                except TimeoutError:
                    frame = None
                if frame:
                    if anc:  # the only ancillary data asked for is the kernel's receive time
                        sec, nsec = unpack(anc[0][2])
                        add(frame, sec + nsec * 1e-9)
                    else:
                        add(frame, time.time())
                    count += 1
                    if count % CHECK_EVERY:
                        continue
                if time.monotonic() - last_trim > 1:
                    last_trim = time.monotonic()
                    self._account_drops(s)
                    self.trim()
                    if time.monotonic() - self.last_used > IDLE_STOP_S:
                        log.info("Tap on %s idle; stopping", self.dev)
                        break
        finally:
            s.close()

    def _account_drops(self, s: socket.socket) -> None:
        try:
            _, drops = struct.unpack("II", s.getsockopt(SOL_PACKET, PACKET_STATISTICS, 8))
            self.kernel_drops += drops  # the kernel resets the counters on every read
        except OSError:
            pass

    # accounting ------------------------------------------------------------------
    def add(self, frame: bytes, ts: float) -> None:
        """Account one frame: direction, protocol, the client's port and the IP length.

        Reads the few header bytes it needs directly (no address objects), so it keeps up with
        gigabit traffic.
        """
        if len(frame) < 34:
            return
        if frame[6:12] == self._mac:
            direction, other = UP, frame[0:6]
        elif frame[0:6] == self._mac:
            direction, other = DOWN, frame[6:12]
        else:
            return
        if other == self._skip:
            return
        ethertype, off = (frame[12] << 8) | frame[13], 14
        while ethertype in (0x8100, 0x88A8) and len(frame) >= off + 4:  # VLAN tags
            ethertype, off = (frame[off + 2] << 8) | frame[off + 3], off + 4
        if ethertype == 0x0800 and len(frame) >= off + 20:
            length = (frame[off + 2] << 8) | frame[off + 3]
            proto, l4 = frame[off + 9], off + (frame[off] & 0x0F) * 4
        elif ethertype == 0x86DD and len(frame) >= off + 40:
            length = ((frame[off + 4] << 8) | frame[off + 5]) + 40
            proto, l4 = frame[off + 6], off + 40
        else:
            return
        port = None
        if (proto == 6 or proto == 17) and len(frame) >= l4 + 4:
            i = l4 if direction == UP else l4 + 2  # the client's port: source going up, destination coming down
            port = (frame[i] << 8) | frame[i + 1]
        proto = PROTO_NAMES.get(proto) or str(proto)
        with self._lock:
            self.packets.append((ts, direction, proto, port, length))
            b = self.buckets.setdefault(int(ts), [0, 0, 0, 0])
            b[direction] += length
            b[2 + direction] += 1

    def trim(self, now: float | None = None) -> None:
        now = now or time.time()
        with self._lock:
            while self.packets and (self.packets[0][0] < now - KEEP_PACKETS_S or len(self.packets) > MAX_PACKETS):
                self.packets.popleft()
            for t in [t for t in self.buckets if t < now - KEEP_BUCKETS_S]:
                del self.buckets[t]

    def series(self, since: float, now: float | None = None) -> list[dict]:
        """Completed one-second buckets from ``since`` (seconds with no traffic included as zeros)."""
        self.last_used = time.monotonic()
        now = now or time.time()
        last = int(now - 0.3) - 1  # a second is complete once it has passed (plus capture slack)
        first = max(int(since), int(self.started) + 1, last - KEEP_BUCKETS_S)
        with self._lock:
            rows = []
            for t in range(first, last + 1):
                b = self.buckets.get(t, (0, 0, 0, 0))
                rows.append({"t": t, "up_bytes": b[0], "down_bytes": b[1], "up_packets": b[2], "down_packets": b[3]})
            return rows

    def window(self, start: float, end: float, ports: set[tuple[str, int]] | None = None) -> dict:
        """Packets and bytes in [start, end], for all traffic and for the given client ports."""
        self.last_used = time.monotonic()
        total = {"up_packets": 0, "down_packets": 0, "up_bytes": 0, "down_bytes": 0}
        sel = dict(total)
        with self._lock:
            covered = bool(self.packets) and self.packets[0][0] <= start
            for ts, direction, proto, port, length in self.packets:
                if ts < start:
                    continue
                if ts > end:
                    break
                d = "up" if direction == UP else "down"
                total[d + "_packets"] += 1
                total[d + "_bytes"] += length
                if ports is not None and (proto, port) in ports:
                    sel[d + "_packets"] += 1
                    sel[d + "_bytes"] += length
        return {"all": total, "ports": sel if ports is not None else None,
                "complete": covered or start >= self.started}


class Taps:
    """One tap per (port, client MAC), started on first use."""

    def __init__(self, factory=Tap, offloads=None):
        self.factory = factory
        self.offloads = offloads
        self._taps: dict[tuple[str, str], Tap] = {}
        self._lock = threading.Lock()

    def get(self, dev: str, mac: str, skip_mac: str = "") -> Tap:
        with self._lock:
            tap = self._taps.get((dev, mac))
            if tap is None or not (tap.alive or tap.error):
                tap = self.factory(dev, mac, skip_mac, self.offloads).start()
                self._taps[(dev, mac)] = tap
            tap.last_used = time.monotonic()
            return tap

    def stop_all(self, wait_s: float = 2.0) -> None:
        with self._lock:
            taps = list(self._taps.values())
            self._taps.clear()
        for tap in taps:
            tap.stop()
        for tap in taps:  # let each tap put the port's offloads back before the process exits
            if tap._thread:
                tap._thread.join(wait_s)
