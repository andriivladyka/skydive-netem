import tempfile
import unittest

from skydive_netem.engine import DryRunBackend, Engine
from skydive_netem.offloads import Offloads
from skydive_netem.shaping import Impairment
from skydive_netem.system import Target

TARGET = Target(ip="10.0.0.2", mac="02:00:00:00:00:01", client_port="lan0", uplink_port="wan0")


class OffloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.backend = DryRunBackend()

    def tearDown(self):
        self.tmp.cleanup()

    def test_last_holder_restores_the_original_setting(self):
        o = Offloads(self.tmp.name, self.backend)
        o.hold("lan0", "tap:x")
        o.hold("lan0", "impairment")
        self.assertFalse(self.backend.gro_state["lan0"])
        o.release("lan0", "impairment")
        self.assertFalse(self.backend.gro_state["lan0"])  # the tap still needs real packets
        o.release("lan0", "tap:x")
        self.assertTrue(self.backend.gro_state["lan0"])
        self.assertEqual(o.holders(), {})

    def test_port_that_had_gro_off_is_left_off(self):
        self.backend.gro_state["lan0"] = False
        o = Offloads(self.tmp.name, self.backend)
        o.hold("lan0", "impairment")
        o.release("lan0", "impairment")
        self.assertFalse(self.backend.gro_state["lan0"])
        self.assertNotIn(("gro", "lan0", True), self.backend.calls)

    def test_a_new_process_can_undo_what_a_crashed_one_left(self):
        Offloads(self.tmp.name, self.backend).hold("wan0", "impairment")
        Offloads(self.tmp.name, self.backend).release_all()  # e.g. the next start-up
        self.assertTrue(self.backend.gro_state["wan0"])

    def test_impairment_holds_both_ports_until_restored(self):
        e = Engine(self.tmp.name, self.backend)
        e.apply(TARGET, Impairment(latency_ms=50), 30)
        self.assertEqual(e.offloads.holders(), {"wan0": ["impairment"], "lan0": ["impairment"]})
        self.assertFalse(self.backend.gro_state["lan0"])
        e.stop()
        self.assertEqual(e.offloads.holders(), {})
        self.assertTrue(self.backend.gro_state["lan0"] and self.backend.gro_state["wan0"])


if __name__ == "__main__":
    unittest.main()
