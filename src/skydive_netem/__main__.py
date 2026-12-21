"""Command line entry point: ``skydive-netem serve`` and helpers."""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import signal
import sys
import threading
from pathlib import Path

from . import __version__
from .api import App, serve
from .engine import DryRunBackend, Engine, watchdog
from .system import Target, run

log = logging.getLogger("skydive_netem")
FW_COMMENT = "skydive-netem"


def load_token(path: Path) -> str:
    if env := os.environ.get("SKYDIVE_NETEM_TOKEN"):
        return env.strip()
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    log.info("Created a new API token in %s", path)
    return token


def firewall(action: str, port: int, source: str | None) -> None:
    """Insert/remove a runtime-only iptables ACCEPT rule for the API port."""
    rule = ["INPUT", "-p", "tcp", "--dport", str(port)]
    if source:
        rule += ["-s", source]
    rule += ["-m", "comment", "--comment", FW_COMMENT, "-j", "ACCEPT"]
    if action == "open":
        run("iptables", "-I", *rule[:1], "1", *rule[1:])
    else:
        while True:  # remove every copy, e.g. after an unclean stop
            try:
                run("iptables", "-D", *rule)
            except Exception:
                break


def cmd_serve(args) -> int:
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.dry_run:
        engine = Engine(args.state_dir, DryRunBackend())
        resolver = lambda ip: Target(ip=ip, mac="02:00:00:00:00:01", client_port="dry-client", uplink_port="dry-uplink")
        sampler = lambda dev, mac, seconds: []
    else:
        if os.geteuid() != 0:
            print("skydive-netem must run as root to change qdiscs (or use --dry-run)", file=sys.stderr)
            return 2
        engine, resolver, sampler = Engine(args.state_dir), None, None

    if engine.status()["active"]:
        log.warning("Found an impairment left by an earlier run; restoring it")
        engine.stop("Restored at startup")
    engine.offloads.release_all()  # no tap or impairment runs yet: undo whatever a crash left behind

    token = load_token(Path(args.token_file))

    if not args.dry_run:
        # A forked watchdog restores the network even if this process is killed
        # (SIGKILL, OOM). Fork before any thread or listening socket exists.
        server_pid = os.getpid()
        if os.fork() == 0:
            os.setsid()
            try:
                watchdog(args.state_dir, server_pid)
            finally:
                os._exit(0)

    app = App(engine, token, bridge=args.bridge, uplink=args.uplink, resolver=resolver, sampler=sampler)
    server = serve(app, args.listen, args.port)
    if args.open_firewall:
        firewall("open", args.port, args.allow_from)
        log.info("Opened tcp/%d in iptables (runtime only)%s", args.port,
                 f" for {args.allow_from}" if args.allow_from else "")

    stop = threading.Event()

    def expire_loop():
        while not stop.wait(0.5):
            try:
                engine.expire_if_due()
            except Exception:
                log.exception("Lease check failed")

    threading.Thread(target=expire_loop, daemon=True).start()

    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log.info("skydive-netem %s listening on http://%s:%d (bridge %s%s)", __version__, args.listen, args.port,
             args.bridge, ", DRY RUN" if args.dry_run else "")
    try:
        server.serve_forever()
    finally:
        stop.set()
        app.taps.stop_all()
        try:
            engine.stop("Server stopped; restored")
        finally:
            if args.open_firewall:
                firewall("close", args.port, args.allow_from)
            server.server_close()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="skydive-netem", description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="run the HTTP API")
    s.add_argument("--listen", default="0.0.0.0", help="address to bind (default 0.0.0.0)")
    s.add_argument("--port", type=int, default=8777)
    s.add_argument("--bridge", default="br0", help="Linux bridge carrying the client (default br0)")
    s.add_argument("--uplink", help="bridge port towards the network (default: the port of the default gateway)")
    s.add_argument("--state-dir", default="/run/skydive-netem")
    s.add_argument("--token-file", default="/var/lib/skydive-netem/token")
    s.add_argument("--open-firewall", action="store_true", help="add a runtime iptables ACCEPT rule for --port")
    s.add_argument("--allow-from", help="restrict --open-firewall to this source, e.g. 192.168.1.0/24")
    s.add_argument("--dry-run", action="store_true", help="log tc changes instead of applying them")
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(func=cmd_serve)

    w = sub.add_parser("watchdog", help=argparse.SUPPRESS)
    w.add_argument("--state-dir", required=True)
    w.add_argument("--server-pid", type=int, required=True)
    w.set_defaults(func=lambda a: watchdog(a.state_dir, a.server_pid) or 0)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
