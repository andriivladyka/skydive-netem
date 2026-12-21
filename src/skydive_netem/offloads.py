"""Receive offload (GRO) on the shaped bridge ports.

With GRO on, the kernel merges consecutive TCP segments arriving on a port
into one large packet (up to 64 KB) before the bridge forwards it. netem then
delays, drops and rate-limits that merged packet as one unit: at 1 % loss a
bulk transfer loses bursts of dozens of segments at a time instead of single
packets, and a passive capture counts one packet where the wire carried 40.

So GRO is switched off on a port for as long as something needs real packets
there ("holders": the impairment on both ports, the traffic tap on the
client's port) and put back to its original setting when the last holder lets
go. The original settings and the holders are kept in ``offloads.json`` in the
state directory, so the watchdog process, or the next start after a crash,
restores them too.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger(__name__)


class Offloads:
    def __init__(self, state_dir: str | os.PathLike, backend):
        self.dir = Path(state_dir)
        self.backend = backend
        self._mutex = threading.Lock()

    @contextlib.contextmanager
    def _locked(self):
        with self._mutex, open(self.dir / "offloads.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def _read(self) -> dict:
        try:
            return json.loads((self.dir / "offloads.json").read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _write(self, data: dict) -> None:
        tmp = self.dir / "offloads.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.dir / "offloads.json")

    def hold(self, dev: str, holder: str) -> None:
        """Make sure GRO is off on ``dev`` until ``holder`` releases it."""
        with self._locked():
            data = self._read()
            entry = data.get(dev)
            if entry is None:
                original = self.backend.gro(dev)
                entry = data[dev] = {"gro": original, "holders": []}
                self._write(data)  # recorded before the change, so a crash right after still restores it
                if original:
                    self.backend.set_gro(dev, False)
                    log.info("Turned GRO off on %s", dev)
            if holder not in entry["holders"]:
                entry["holders"].append(holder)
            self._write(data)

    def release(self, dev: str, holder: str) -> None:
        """Drop ``holder``; restore the original setting when nobody needs real packets any more."""
        with self._locked():
            data = self._read()
            entry = data.get(dev)
            if entry is None:
                return
            if holder in entry["holders"]:
                entry["holders"].remove(holder)
            if not entry["holders"]:
                self._restore(dev, entry)
                del data[dev]
            self._write(data)

    def release_all(self, keep: set[str] = frozenset()) -> None:
        """Release every holder except those in ``keep`` (used at start-up after a crash)."""
        with self._locked():
            data = self._read()
            for dev in list(data):
                entry = data[dev]
                entry["holders"] = [h for h in entry["holders"] if h in keep]
                if not entry["holders"]:
                    self._restore(dev, entry)
                    del data[dev]
            self._write(data)

    def holders(self) -> dict:
        with self._locked():
            return {dev: list(e["holders"]) for dev, e in self._read().items()}

    def _restore(self, dev: str, entry: dict) -> None:
        if entry.get("gro"):
            try:
                self.backend.set_gro(dev, True)
                log.info("Turned GRO back on on %s", dev)
            except Exception as e:  # a port that has gone away has nothing to restore
                log.warning("Could not restore GRO on %s: %s", dev, e)
