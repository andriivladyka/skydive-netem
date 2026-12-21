import math
import unittest

from skydive_netem.shaping import Impairment, ImpairmentError


class ShapingTests(unittest.TestCase):
    def test_round_trip_values_are_split_per_direction(self):
        args = Impairment(latency_ms=100, jitter_ms=40, loss_pct=0, rate_mbps=0).netem_args()
        # 50 ms base per direction plus 0..20 ms uniform: mean 60 ms, +/- 10 ms
        # jitter without a cap gets a line-rate "rate" so netem keeps packets in order
        self.assertEqual(args, ["limit", "100000", "delay", "60.000ms", "10.000ms", "rate", "10gbit"])

    def test_no_reorder_rate_only_when_needed(self):
        self.assertNotIn("rate", Impairment(latency_ms=50).netem_args())
        self.assertEqual(Impairment(jitter_ms=10, rate_mbps=5).netem_args().count("rate"), 1)

    def test_loss_compounds_to_requested_round_trip_loss(self):
        imp = Impairment(loss_pct=19)
        p = imp.per_direction_loss_pct() / 100
        self.assertAlmostEqual(1 - (1 - p) ** 2, 0.19, places=9)
        self.assertIn("loss", imp.netem_args())

    def test_rate_in_kbit_and_unlimited_is_omitted(self):
        self.assertIn("2500kbit", Impairment(rate_mbps=2.5).netem_args())
        self.assertNotIn("rate", Impairment().netem_args())

    def test_queue_is_bounded_when_bandwidth_is_capped(self):
        self.assertEqual(Impairment(latency_ms=500).queue_limit(), 100000)
        # 10 Mbps holding 50 ms one-way + 250 ms backlog of 1500-byte frames
        self.assertEqual(Impairment(latency_ms=100, rate_mbps=10).queue_limit(), 250)
        self.assertEqual(Impairment(rate_mbps=0.1).queue_limit(), 64)
        self.assertIn("250", Impairment(latency_ms=100, rate_mbps=10).netem_args())

    def test_neutral(self):
        self.assertTrue(Impairment().is_neutral)
        self.assertEqual(Impairment().netem_args(), ["limit", "100000", "delay", "0.000ms"])

    def test_validation(self):
        ok = Impairment.from_mapping({"latency_ms": 20, "jitter_ms": 5, "loss_pct": 1, "rate_mbps": 10})
        self.assertEqual(ok.latency_ms, 20)
        bad = [
            {"latency_ms": -1}, {"latency_ms": 1001}, {"jitter_ms": "5"}, {"loss_pct": math.nan},
            {"rate_mbps": 0.05}, {"rate_mbps": True}, {"bogus": 1}, [],
        ]
        for body in bad:
            with self.subTest(body=body), self.assertRaises(ImpairmentError):
                Impairment.from_mapping(body)


if __name__ == "__main__":
    unittest.main()
