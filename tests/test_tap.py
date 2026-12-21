import struct
import time
import unittest

from skydive_netem.tap import DOWN, UP, Tap, Taps, mac_filter, run_filter

CLIENT, ROUTER, BRIDGE = "02:00:00:00:00:01", "02:00:00:00:00:fe", "02:00:00:00:00:bb"


def frame(src, dst, proto=17, sport=5000, dport=443, size=100):
    eth = bytes.fromhex(dst.replace(":", "")) + bytes.fromhex(src.replace(":", "")) + b"\x08\x00"
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, size, 0, 0, 64, proto, 0, bytes([192, 168, 1, 2]), bytes([1, 1, 1, 1]))
    return eth + ip + struct.pack("!HH", sport, dport) + b"\0" * 4


class FakeTap(Tap):
    def start(self):
        return self

    @property
    def alive(self):
        return True


class TapTests(unittest.TestCase):
    def test_filter_accepts_only_the_client(self):
        prog = mac_filter(CLIENT)
        self.assertTrue(run_filter(prog, frame(CLIENT, ROUTER)))
        self.assertTrue(run_filter(prog, frame(ROUTER, CLIENT)))
        self.assertFalse(run_filter(prog, frame(ROUTER, BRIDGE)))
        self.assertFalse(run_filter(prog, frame("02:00:00:00:01:01", ROUTER)))  # same low bytes differ

    def test_directions_buckets_and_bridge_traffic(self):
        t = Tap("lan0", CLIENT, skip_mac=BRIDGE)
        t.started = 1000.0
        t.add(frame(CLIENT, ROUTER, size=100), 1001.2)
        t.add(frame(ROUTER, CLIENT, sport=443, dport=5000, size=1500), 1001.5)
        t.add(frame(ROUTER, CLIENT, sport=443, dport=5000, size=1500), 1003.1)
        t.add(frame(BRIDGE, CLIENT, size=60), 1001.6)  # API reply from the middlebox itself
        rows = t.series(1000, now=1004.5)
        self.assertEqual([r["t"] for r in rows], [1001, 1002, 1003])
        self.assertEqual(rows[0], {"t": 1001, "up_bytes": 100, "down_bytes": 1500, "up_packets": 1, "down_packets": 1})
        self.assertEqual(rows[1]["down_packets"], 0)
        self.assertEqual(t.packets[0][1], UP)
        self.assertEqual(t.packets[1][1], DOWN)

    def test_window_counts_selected_ports(self):
        t = Tap("lan0", CLIENT)
        t.started = 1000.0
        t.add(frame(CLIENT, ROUTER, sport=5000), 1001.0)
        t.add(frame(CLIENT, ROUTER, sport=6000), 1001.1)
        t.add(frame(ROUTER, CLIENT, sport=443, dport=5000), 1001.2)
        t.add(frame(ROUTER, CLIENT, sport=443, dport=5000), 1009.0)  # after the window
        w = t.window(1000.5, 1002.0, {("udp", 5000)})
        self.assertEqual(w["all"]["up_packets"], 2)
        self.assertEqual(w["ports"], {"up_packets": 1, "down_packets": 1, "up_bytes": 100, "down_bytes": 100})
        self.assertTrue(w["complete"])

    def test_trim_drops_old_packets(self):
        t = Tap("lan0", CLIENT)
        t.add(frame(CLIENT, ROUTER), time.time() - 1000)
        t.add(frame(CLIENT, ROUTER), time.time())
        t.trim()
        self.assertEqual(len(t.packets), 1)

    def test_taps_reuse_one_tap_per_client(self):
        taps = Taps(FakeTap)
        self.assertIs(taps.get("lan0", CLIENT), taps.get("lan0", CLIENT))
        self.assertIsNot(taps.get("lan0", CLIENT), taps.get("lan1", CLIENT))


if __name__ == "__main__":
    unittest.main()
