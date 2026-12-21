"""HTTP/JSON API. See docs/API.md for the contract."""

from __future__ import annotations

import ipaddress
import json
import logging
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__, flows, system, tap
from .engine import DEFAULT_LEASE_S, Engine, EngineError
from .shaping import Impairment, ImpairmentError, limits_document
from .system import Target, TopologyError

log = logging.getLogger(__name__)
MAX_BODY = 65536
MAX_WINDOW_S = 60.0


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class App:
    """Everything the request handler needs, so it can be built for tests."""

    def __init__(self, engine: Engine, token: str, bridge: str = "br0", uplink: str | None = None,
                 resolver=None, sampler=None, taps=None):
        self.engine = engine
        self.token = token
        self.bridge = bridge
        self.uplink = uplink
        self.resolve = resolver or (lambda ip: system.resolve_target(ip, bridge, uplink))
        self.sample = sampler or flows.sample
        self.taps = taps or tap.Taps(offloads=getattr(engine, "offloads", None))
        self._resolve_lock = threading.Lock()

    def target_for(self, client_ip: str, body: dict | None = None) -> Target:
        ip = (body or {}).get("target_ip") or client_ip
        try:
            ip = str(ipaddress.ip_address(ip))
        except ValueError:
            raise ApiError(400, "target_ip is not an IP address") from None
        try:
            with self._resolve_lock:
                return self.resolve(ip)
        except (TopologyError, system.CommandError) as e:
            raise ApiError(409, str(e)) from None


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"skydive-netem/{__version__}"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        # plumbing ------------------------------------------------------------------
        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _client_ip(self) -> str:
            ip = self.client_address[0]
            return ip[7:] if ip.startswith("::ffff:") else ip

        def _authorize(self) -> None:
            header = self.headers.get("Authorization", "")
            scheme, _, token = header.partition(" ")
            if scheme.lower() != "bearer" or not secrets.compare_digest(token.strip(), app.token):
                raise ApiError(401, "Missing or invalid bearer token")

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length == 0:
                return {}
            if length > MAX_BODY:
                raise ApiError(413, "Request body too large")
            if "json" not in (self.headers.get("Content-Type") or ""):
                raise ApiError(415, "Use Content-Type: application/json")
            try:
                data = json.loads(self.rfile.read(length))
            except json.JSONDecodeError:
                raise ApiError(400, "Body is not valid JSON") from None
            if not isinstance(data, dict):
                raise ApiError(400, "Body must be a JSON object")
            return data

        def _dispatch(self, method: str) -> None:
            url = urlsplit(self.path)
            try:
                if method == "GET" and url.path == "/v1/health":
                    return self._send(200, {"ok": True, "version": __version__, "time": time.time()})
                self._authorize()
                route = ROUTES.get((method, url.path))
                if route is None:
                    raise ApiError(404, f"No route for {method} {url.path}")
                status, payload = route(self, url)
                self._send(status, payload)
            except ApiError as e:
                self._send(e.status, {"error": str(e)})
            except (ImpairmentError, EngineError) as e:
                self._send(422 if isinstance(e, ImpairmentError) else 409, {"error": str(e)})
            except Exception as e:  # never leak a traceback to the client
                log.exception("Request failed")
                self._send(500, {"error": f"Internal error: {e}"})

        def do_GET(self):
            self._dispatch("GET")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_POST(self):
            self._dispatch("POST")

        def do_DELETE(self):
            self._dispatch("DELETE")

        # routes ----------------------------------------------------------------------
        def status(self, url):
            return 200, app.engine.status()

        def limits(self, url):
            return 200, limits_document()

        def put_impairment(self, url):
            body = self._body()
            imp = Impairment.from_mapping(body)
            target = app.target_for(self._client_ip(), body)
            return 200, app.engine.apply(target, imp, body.get("lease_s", DEFAULT_LEASE_S))

        def renew(self, url):
            body = self._body()
            return 200, app.engine.renew(body.get("lease_s", DEFAULT_LEASE_S))

        def delete_impairment(self, url):
            return 200, app.engine.stop("Stopped by client")

        def get_flows(self, url):
            q = parse_qs(url.query)
            seconds = float(q.get("seconds", ["1.5"])[0])
            target = app.target_for(q.get("ip", [self._client_ip()])[0])
            found = app.sample(target.client_port, target.mac, seconds)
            return 200, {"target": target.to_dict(), "seconds": seconds, "flows": found}

        def _tap(self, ip: str):
            target = app.target_for(ip)
            t = app.taps.get(target.client_port, target.mac, target.bridge_mac)
            if t.error:
                raise ApiError(503, t.error)
            return target, t

        def get_traffic(self, url):
            q = parse_qs(url.query)
            try:
                since = float(q.get("since", ["0"])[0])
            except ValueError:
                raise ApiError(400, "since must be a Unix time in seconds") from None
            target, t = self._tap(q.get("ip", [self._client_ip()])[0])
            return 200, {"time": time.time(), "target": target.to_dict(), "started": t.started,
                         "kernel_drops": t.kernel_drops, "buckets": t.series(since)}

        def post_traffic_window(self, url):
            body = self._body()
            try:
                start, end = float(body["from"]), float(body["to"])
                ports = body.get("ports")
                ports = None if ports is None else {(str(p), int(n)) for p, n in ports}
            except (KeyError, TypeError, ValueError):
                raise ApiError(400, 'Expected {"from": t0, "to": t1, "ports": [["udp", 5000], ...]}') from None
            if not 0 <= end - start <= MAX_WINDOW_S:
                raise ApiError(400, f"The window must be 0 to {MAX_WINDOW_S:g} s long")
            target, t = self._tap(body.get("target_ip") or self._client_ip())
            return 200, {"time": time.time(), "from": start, "to": end, "kernel_drops": t.kernel_drops,
                         **t.window(start, end, ports)}

    ROUTES = {
        ("GET", "/v1/status"): Handler.status,
        ("GET", "/v1/limits"): Handler.limits,
        ("PUT", "/v1/impairment"): Handler.put_impairment,
        ("DELETE", "/v1/impairment"): Handler.delete_impairment,
        ("POST", "/v1/lease"): Handler.renew,
        ("GET", "/v1/flows"): Handler.get_flows,
        ("GET", "/v1/traffic"): Handler.get_traffic,
        ("POST", "/v1/traffic/window"): Handler.post_traffic_window,
    }
    return Handler


class DualStackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(app: App, host: str, port: int) -> DualStackServer:
    import socket

    DualStackServer.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
    return DualStackServer((host, port), make_handler(app))
