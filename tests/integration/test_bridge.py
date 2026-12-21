"""End-to-end test on a real Linux bridge inside a throwaway network namespace.

Run as root, isolated from the host network:

    sudo unshare -n env SKYDIVE_NETEM_INTEGRATION=1 PYTHONPATH=src \
        python3 -m unittest discover -s tests/integration -v

Topology (all in the unshared namespace)::

    [lap ns 10.78.0.1] --lap-- brx --upl-- [upl ns 10.78.0.2, default gateway]
                                  \\-other-- [other ns 10.78.0.3]
"""

import os
import re
import statistics
import subprocess as sp
import sys
import tempfile
import unittest

from skydive_netem import system
from skydive_netem.engine import Engine
from skydive_netem.shaping import Impairment

ENABLED = os.environ.get("SKYDIVE_NETEM_INTEGRATION") == "1" and sys.platform == "linux"
HOSTS = {"lap": ("10.78.0.1", "02:00:00:00:00:01"), "upl": ("10.78.0.2", "02:00:00:00:00:02"),
         "other": ("10.78.0.3", "02:00:00:00:00:03")}


def sh(*cmd):
    return sp.run(cmd, check=True, text=True, capture_output=True).stdout


@unittest.skipUnless(ENABLED, "set SKYDIVE_NETEM_INTEGRATION=1 and run as root inside `unshare -n`")
class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert os.readlink("/proc/self/ns/net") != os.readlink("/proc/1/ns/net"), "run inside `unshare -n`"
        cls.children, cls.ns = [], {}
        sh("ip", "link", "set", "lo", "up")
        sh("ip", "link", "add", "brx", "type", "bridge")
        sh("ip", "link", "set", "brx", "up")
        sh("ip", "addr", "add", "10.78.0.254/24", "dev", "brx")
        for name, (ip, mac) in HOSTS.items():
            child = sp.Popen(["unshare", "-n", "sleep", "300"])
            cls.children.append(child)
            ns = ["nsenter", "-t", str(child.pid), "-n"]
            cls.ns[name] = ns
            sh("ip", "link", "add", name, "type", "veth", "peer", "name", name + "p")
            sh("ip", "link", "set", name, "master", "brx")
            sh("ip", "link", "set", name, "up")
            sh("ip", "link", "set", name + "p", "netns", str(child.pid))
            sh(*ns, "ip", "link", "set", name + "p", "address", mac)
            sh(*ns, "ip", "addr", "add", ip + "/24", "dev", name + "p")
            sh(*ns, "ip", "link", "set", name + "p", "up")
        sh("ip", "route", "add", "default", "via", "10.78.0.2")
        # A non-default root on the uplink exercises the fq_codel restore path.
        sh("tc", "qdisc", "replace", "dev", "upl", "root", "fq_codel", "target", "7ms")
        for name in HOSTS:  # populate neighbor and fdb tables
            sh("ping", "-c", "2", "-i", "0.2", "-W", "1", HOSTS[name][0])

    @classmethod
    def tearDownClass(cls):
        for child in cls.children:
            child.terminate()
            child.wait()

    def ping(self, src, dst, count=20):
        out = sh(*self.ns[src], "ping", "-c", str(count), "-i", "0.05", "-W", "2", HOSTS[dst][0])
        rtts = [float(x) for x in re.findall(r"time=([\d.]+)", out)]
        return rtts, 100 * (1 - len(rtts) / count)

    def test_end_to_end(self):
        target = system.resolve_target("10.78.0.1", "brx")
        self.assertEqual((target.mac, target.client_port, target.uplink_port), ("02:00:00:00:00:01", "lap", "upl"))
        before = {dev: system.signature(system.root_qdisc(dev)) for dev in ("lap", "upl")}

        with tempfile.TemporaryDirectory() as d:
            engine = Engine(d)
            engine.apply(target, Impairment(latency_ms=100), lease_s=60)
            rtts, _ = self.ping("lap", "upl")
            self.assertTrue(95 <= statistics.median(rtts) <= 130, rtts)
            other, _ = self.ping("other", "upl")
            self.assertLess(statistics.median(other), 10, "other hosts must not be delayed")
            local = sh("ping", "-c", "10", "-i", "0.05", "-W", "2", HOSTS["lap"][0])
            local_rtts = [float(x) for x in re.findall(r"time=([\d.]+)", local)]
            self.assertLess(statistics.median(local_rtts), 10, "traffic from the bridge host must not be delayed")

            engine.apply(target, Impairment(latency_ms=40, jitter_ms=40), lease_s=60)
            rtts, _ = self.ping("lap", "upl", 40)
            self.assertTrue(38 <= min(rtts) and max(rtts) <= 95, rtts)

            engine.apply(target, Impairment(loss_pct=30), lease_s=60)
            _, loss = self.ping("lap", "upl", 200)
            self.assertTrue(15 <= loss <= 45, loss)

            engine.stop()
            after = {dev: system.signature(system.root_qdisc(dev)) for dev in ("lap", "upl")}
            self.assertEqual(before, after)
            rtts, _ = self.ping("lap", "upl")
            self.assertLess(statistics.median(rtts), 10)


if __name__ == "__main__":
    unittest.main()
