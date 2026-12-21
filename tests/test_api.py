import json
import tempfile
import threading
import time
import unittest
import urllib.request
from urllib.error import HTTPError

from skydive_netem.api import App, serve
from skydive_netem.engine import DryRunBackend, Engine
from skydive_netem.system import Target, TopologyError
from skydive_netem.tap import Taps

from test_tap import CLIENT, ROUTER, FakeTap, frame

TOKEN = "test-token"


def fake_resolver(ip):
    if ip == "10.9.9.9":
        raise TopologyError("not on the bridge")
    return Target(ip=ip, mac="02:00:00:00:00:01", client_port="lan0", uplink_port="wan0")


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.backend = DryRunBackend()
        self.engine = Engine(self.tmp.name, self.backend)
        self.taps = Taps(FakeTap)
        app = App(self.engine, TOKEN, resolver=fake_resolver, sampler=lambda dev, mac, s: [{"dev": dev, "mac": mac}],
                  taps=self.taps)
        self.server = serve(app, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=TOKEN):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_health_needs_no_token_but_status_does(self):
        self.assertEqual(self.call("GET", "/v1/health", token=None)[0], 200)
        self.assertEqual(self.call("GET", "/v1/status", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/v1/status", token="wrong")[0], 401)

    def test_traffic_series_and_window(self):
        code, d = self.call("GET", f"/v1/traffic?since={time.time() - 60}")
        self.assertEqual(code, 200, d)
        self.assertIn("time", d)
        tap = self.taps.get("lan0", "02:00:00:00:00:01")
        now = time.time()
        tap.add(frame(CLIENT, ROUTER, sport=5000), now - 0.5)
        code, w = self.call("POST", "/v1/traffic/window", {"from": now - 1, "to": now, "ports": [["udp", 5000]]})
        self.assertEqual(code, 200, w)
        self.assertEqual(w["ports"]["up_packets"], 1)
        self.assertEqual(self.call("POST", "/v1/traffic/window", {"from": now - 600, "to": now})[0], 400)
        self.assertEqual(self.call("POST", "/v1/traffic/window", {"from": "x"})[0], 400)

    def test_apply_update_stop(self):
        code, s = self.call("PUT", "/v1/impairment", {"latency_ms": 80, "jitter_ms": 10, "loss_pct": 1, "rate_mbps": 20})
        self.assertEqual(code, 200, s)
        self.assertTrue(s["active"])
        self.assertEqual(s["target"]["ip"], "127.0.0.1")
        self.assertEqual(s["impairment"]["latency_ms"], 80)
        installs = [c for c in self.backend.calls if c[0] == "install"]
        self.assertEqual([c[1:3] for c in installs], [("wan0", "src_mac"), ("lan0", "dst_mac")])

        code, s = self.call("PUT", "/v1/impairment", {"latency_ms": 10})
        self.assertEqual(s["impairment"]["latency_ms"], 10)
        self.assertEqual(len([c for c in self.backend.calls if c[0] == "change"]), 2)

        code, s = self.call("DELETE", "/v1/impairment")
        self.assertFalse(s["active"])
        self.assertEqual(len([c for c in self.backend.calls if c[0] == "restore"]), 2)

    def test_validation_and_topology_errors(self):
        self.assertEqual(self.call("PUT", "/v1/impairment", {"latency_ms": 5000})[0], 422)
        self.assertEqual(self.call("PUT", "/v1/impairment", {"target_ip": "10.9.9.9"})[0], 409)
        self.assertEqual(self.call("PUT", "/v1/impairment", {"target_ip": "nope"})[0], 400)
        self.assertEqual(self.call("GET", "/v1/nothing")[0], 404)

    def test_lease_expires_and_restores(self):
        self.call("PUT", "/v1/impairment", {"latency_ms": 50, "lease_s": 2})
        code, s = self.call("POST", "/v1/lease", {"lease_s": 2})
        self.assertGreater(s["lease_remaining_s"], 1.5)
        time.sleep(2.2)
        self.engine.expire_if_due()
        code, s = self.call("GET", "/v1/status")
        self.assertFalse(s["active"])
        self.assertIn("Lease expired", s["message"])

    def test_flows(self):
        code, f = self.call("GET", "/v1/flows?seconds=0.5")
        self.assertEqual(code, 200)
        self.assertEqual(f["flows"], [{"dev": "lan0", "mac": "02:00:00:00:00:01"}])


if __name__ == "__main__":
    unittest.main()
