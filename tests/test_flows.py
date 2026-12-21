import struct
import unittest

from skydive_netem.flows import aggregate, parse_frame

LAPTOP = bytes.fromhex("00005e005301")
GW = bytes.fromhex("aabbccddeeff")


def ipv4_udp(src_mac, dst_mac, sip, dip, sport, dport, payload=100):
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + 8 + payload, 0, 0, 64, 17, 0,
                     bytes(map(int, sip.split("."))), bytes(map(int, dip.split("."))))
    udp = struct.pack("!HHHH", sport, dport, 8 + payload, 0)
    return dst_mac + src_mac + b"\x08\x00" + ip + udp


def ipv6_udp(src_mac, dst_mac, sip, dip, sport, dport, payload=60):
    import ipaddress
    hdr = struct.pack("!IHBB16s16s", 6 << 28, 8 + payload, 17, 64,
                      ipaddress.IPv6Address(sip).packed, ipaddress.IPv6Address(dip).packed)
    return dst_mac + src_mac + b"\x86\xdd" + hdr + struct.pack("!HHHH", sport, dport, 8 + payload, 0)


class FlowTests(unittest.TestCase):
    def test_parse_ipv4_and_vlan(self):
        f = ipv4_udp(LAPTOP, GW, "192.168.1.250", "203.0.113.9", 50000, 3478)
        self.assertEqual(parse_frame(f)[2:7], ("udp", "192.168.1.250", "203.0.113.9", 50000, 3478))
        tagged = f[:12] + b"\x81\x00\x00\x05" + f[12:]
        self.assertEqual(parse_frame(tagged)[3], "192.168.1.250")

    def test_parse_ipv6(self):
        f = ipv6_udp(LAPTOP, GW, "2001:db8::1", "2001:db8::2", 1, 2)
        self.assertEqual(parse_frame(f)[2:5], ("udp", "2001:db8::1", "2001:db8::2"))

    def test_aggregate_merges_both_directions(self):
        mac = "00:00:5e:00:53:01"
        frames = [ipv4_udp(LAPTOP, GW, "192.168.1.250", "203.0.113.9", 50000, 3478)] * 30
        frames += [ipv4_udp(GW, LAPTOP, "203.0.113.9", "192.168.1.250", 3478, 50000)] * 20
        frames += [ipv4_udp(GW, LAPTOP, "198.51.100.1", "192.168.1.250", 443, 50001)] * 2
        frames += [ipv4_udp(GW, GW, "10.0.0.1", "10.0.0.2", 1, 2)] * 99  # someone else
        flows = aggregate(frames, mac, seconds=2)
        self.assertEqual(len(flows), 2)
        top = flows[0]
        self.assertEqual((top["remote_ip"], top["local_port"], top["remote_port"]), ("203.0.113.9", 50000, 3478))
        self.assertEqual((top["packets_out"], top["packets_in"], top["pps"]), (30, 20, 25.0))

    def test_garbage_is_ignored(self):
        self.assertIsNone(parse_frame(b"\x00" * 10))
        self.assertIsNone(parse_frame(GW + LAPTOP + b"\x08\x06" + b"\x00" * 28))  # ARP


if __name__ == "__main__":
    unittest.main()
