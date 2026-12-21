"""Install, update and remove the impairment on a bridge's ports.

Layout installed on each shaped port (egress)::

    prio cafe: (all traffic -> band 1 by default)
    ├── cafe:1  fq_codel b001:   everyone else, unchanged behaviour
    └── cafe:3  netem    b003:   the client's frames (flower match on MAC)
                └── pfifo b004:  netem's child queue

netem itself keeps packets in order (see shaping.py: it always runs with a rate).

Only the client's frames take the netem path, so other hosts on the
bridge are not delayed. Frames the bridge host itself sends to the client
(API replies, SSH) are matched first and stay on the fast path. Each impairment is held under a *lease*: if the
controller stops renewing it (crash, closed laptop, lost Wi-Fi) the
original qdiscs are restored automatically. A separate watchdog process
performs the same restore if this server itself dies.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import threading
import time
from pathlib import Path

from . import system
from .offloads import Offloads
from .shaping import Impairment
from .system import CommandError, Target, run

log = logging.getLogger(__name__)

ROOT = "cafe:"
DEFAULT_LEASE_S = 30.0
MAX_LEASE_S = 3600.0


class EngineError(RuntimeError):
    pass


# --- tc backends -----------------------------------------------------------------

class TcBackend:
    """Applies changes with ``tc``."""

    def baseline(self, dev: str) -> dict:
        root = system.root_qdisc(dev)
        if root.get("handle") == ROOT:
            raise EngineError(f"{dev} already carries a skydive-netem qdisc; stop the earlier run first")
        return system.signature(root)

    def install(self, dev: str, field: str, mac: str, imp: Impairment, exclude_src: str = "") -> None:
        run("tc", "qdisc", "replace", "dev", dev, "root", "handle", ROOT, "prio", "bands", "3", "priomap", *(["0"] * 16))
        run("tc", "qdisc", "add", "dev", dev, "parent", "cafe:1", "handle", "b001:", "fq_codel")
        run("tc", "qdisc", "add", "dev", dev, "parent", "cafe:3", "handle", "b003:", "netem", *imp.netem_args())
        run("tc", "qdisc", "add", "dev", dev, "parent", "b003:1", "handle", "b004:", "pfifo", "limit", "10000")
        if exclude_src:
            run("tc", "filter", "add", "dev", dev, "parent", ROOT, "protocol", "all", "pref", "5",
                "flower", "src_mac", exclude_src, "flowid", "cafe:1")
        run("tc", "filter", "add", "dev", dev, "parent", ROOT, "protocol", "all", "pref", "10",
            "flower", field, mac, "flowid", "cafe:3")

    def change(self, dev: str, imp: Impairment) -> None:
        root = system.root_qdisc(dev)
        if root.get("kind") != "prio" or root.get("handle") != ROOT:
            raise EngineError(f"The skydive-netem qdisc on {dev} was changed by someone else")
        run("tc", "qdisc", "change", "dev", dev, "parent", "cafe:3", "handle", "b003:", "netem", *imp.netem_args())

    def restore(self, dev: str, baseline: dict) -> None:
        root = system.root_qdisc(dev)
        if root.get("handle") == ROOT:
            # Deleting the root makes the kernel attach the default qdisc again.
            run("tc", "qdisc", "del", "dev", dev, "root")
            root = system.root_qdisc(dev)
        if system.signature(root) == baseline:
            return
        if baseline["kind"] == "fq_codel":
            o = baseline["options"]
            # tc reports target/interval rounded down by 1 us (5 ms -> 4999 us).
            run("tc", "qdisc", "replace", "dev", dev, "root", "fq_codel",
                "limit", str(o["limit"]), "flows", str(o["flows"]), "quantum", str(o["quantum"]),
                "target", f"{o['target'] + 1}us", "interval", f"{o['interval'] + 1}us",
                "memory_limit", str(o["memory_limit"]), "ecn" if o.get("ecn") else "noecn",
                "drop_batch", str(o["drop_batch"]))
            root = system.root_qdisc(dev)
        if system.signature(root) != baseline:
            raise EngineError(f"Could not restore the original qdisc on {dev}")

    def gro(self, dev: str) -> bool | None:
        return system.gro_enabled(dev)

    def set_gro(self, dev: str, on: bool) -> None:
        system.set_gro(dev, on)

    def counters(self, dev: str) -> dict | None:
        for q in system.qdisc_stats(dev):
            if q.get("handle") == "b003:":
                return {k: q.get(k) for k in ("packets", "bytes", "drops", "backlog", "qlen")}
        return None


class DryRunBackend:
    """Records what would be done; for development away from a Linux bridge."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.gro_state: dict[str, bool] = {}

    def gro(self, dev):
        return self.gro_state.get(dev, True)

    def set_gro(self, dev, on):
        self.calls.append(("gro", dev, on))
        self.gro_state[dev] = on

    def baseline(self, dev):
        self.calls.append(("baseline", dev))
        return {"kind": "fq_codel", "options": {}}

    def install(self, dev, field, mac, imp, exclude_src=""):
        self.calls.append(("install", dev, field, mac, tuple(imp.netem_args())))

    def change(self, dev, imp):
        self.calls.append(("change", dev, tuple(imp.netem_args())))

    def restore(self, dev, baseline):
        self.calls.append(("restore", dev))

    def counters(self, dev):
        return None


# --- engine ----------------------------------------------------------------------

class Engine:
    def __init__(self, state_dir: str | os.PathLike, backend=None):
        self.dir = Path(state_dir)
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.backend = backend or TcBackend()
        self.offloads = Offloads(self.dir, self.backend)
        self._mutex = threading.RLock()

    # state file shared with the watchdog process ----------------------------------
    @contextlib.contextmanager
    def locked(self):
        with self._mutex, open(self.dir / "lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def read(self) -> dict:
        try:
            return json.loads((self.dir / "state.json").read_text())
        except FileNotFoundError:
            return {"active": False, "message": "Ready"}

    def write(self, state: dict) -> None:
        tmp = self.dir / "state.tmp"
        tmp.write_text(json.dumps(state))
        os.replace(tmp, self.dir / "state.json")

    # operations ---------------------------------------------------------------------
    def apply(self, target: Target, imp: Impairment, lease_s: float = DEFAULT_LEASE_S) -> dict:
        lease_s = clamp_lease(lease_s)
        with self.locked():
            s = self._expire_locked(self.read())
            if s.get("active") and s.get("target") != target.to_dict():
                self._restore_locked(s, "Target changed")
                s = self.read()
            if s.get("active"):
                try:
                    for dev, _ in target.devices:
                        self.backend.change(dev, imp)
                except Exception:
                    self._restore_locked(s, "Update failed; restored")
                    raise
            else:
                baselines = {dev: self.backend.baseline(dev) for dev, _ in target.devices}
                s = {"active": True, "target": target.to_dict(), "baselines": baselines,
                     "devices": target.devices, "started": time.time()}
                self.write(s)  # written first so a crash mid-install is still restored
                try:
                    for dev, field in target.devices:
                        exclude = target.bridge_mac if field == "dst_mac" else ""
                        self.backend.install(dev, field, target.mac, imp, exclude)
                    for dev, _ in target.devices:  # shape real packets, not GRO-merged bursts
                        try:
                            self.offloads.hold(dev, "impairment")
                        except Exception as e:
                            log.warning("Could not turn GRO off on %s; loss may hit merged bursts: %s", dev, e)
                except Exception:
                    self._restore_locked(s, "Install failed; restored")
                    raise
            s.update(impairment=imp.to_dict(), lease_s=lease_s,
                     deadline=time.monotonic() + lease_s, updated=time.time(), message="Active")
            self.write(s)
            return self._status_locked(s)

    def renew(self, lease_s: float = DEFAULT_LEASE_S) -> dict:
        lease_s = clamp_lease(lease_s)
        with self.locked():
            s = self._expire_locked(self.read())
            if s.get("active"):
                s.update(lease_s=lease_s, deadline=time.monotonic() + lease_s)
                self.write(s)
            return self._status_locked(s)

    def stop(self, reason: str = "Stopped") -> dict:
        with self.locked():
            s = self.read()
            if s.get("active"):
                self._restore_locked(s, reason)
            return self._status_locked(self.read())

    def status(self) -> dict:
        with self.locked():
            return self._status_locked(self._expire_locked(self.read()))

    def expire_if_due(self) -> None:
        with self.locked():
            self._expire_locked(self.read())

    # internals ------------------------------------------------------------------------
    def _expire_locked(self, s: dict) -> dict:
        if s.get("active") and time.monotonic() >= s.get("deadline", 0):
            try:
                self._restore_locked(s, "Lease expired; restored")
            except Exception:
                log.exception("Restore after lease expiry failed")
            return self.read()
        return s

    def _restore_locked(self, s: dict, reason: str) -> None:
        errors = []
        for dev, baseline in s.get("baselines", {}).items():
            try:
                self.backend.restore(dev, baseline)
            except Exception as e:  # keep going so every port gets a chance
                errors.append(f"{dev}: {e}")
        for dev in s.get("baselines", {}):
            try:
                self.offloads.release(dev, "impairment")
            except Exception as e:
                log.warning("Could not release offloads on %s: %s", dev, e)
        if errors:
            s["message"] = "Restore failed: " + "; ".join(errors)
            self.write(s)
            raise EngineError(s["message"])
        log.info("Restored original qdiscs (%s)", reason)
        self.write({"active": False, "message": reason, "stopped": time.time()})

    def _status_locked(self, s: dict) -> dict:
        active = bool(s.get("active"))
        out = {
            "active": active,
            "message": s.get("message", "Ready"),
            "impairment": s.get("impairment") if active else None,
            "target": s.get("target") if active else None,
            "lease_s": s.get("lease_s") if active else None,
            "lease_remaining_s": round(max(0.0, s.get("deadline", 0) - time.monotonic()), 1) if active else 0,
        }
        if active:
            counters = {}
            for dev, _ in s.get("devices", []):
                with contextlib.suppress(Exception):
                    counters[dev] = self.backend.counters(dev)
            out["counters"] = counters
        return out


def clamp_lease(lease_s) -> float:
    try:
        lease = float(lease_s)
    except (TypeError, ValueError):
        raise EngineError("lease_s must be a number") from None
    if not 2 <= lease <= MAX_LEASE_S:
        raise EngineError(f"lease_s must be between 2 and {MAX_LEASE_S:g}")
    return lease


# --- watchdog process ---------------------------------------------------------------

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def watchdog(state_dir: str, server_pid: int, interval: float = 0.5) -> None:
    """Restore the network if the lease runs out or the server process dies."""
    engine = Engine(state_dir)
    while True:
        server_alive = _alive(server_pid)
        with engine.locked():
            s = engine.read()
            if s.get("active") and (not server_alive or time.monotonic() >= s.get("deadline", 0)):
                with contextlib.suppress(Exception):
                    engine._restore_locked(s, "Server stopped; restored" if not server_alive else "Lease expired; restored")
                s = engine.read()
        if not server_alive and not s.get("active"):
            return
        time.sleep(interval)
