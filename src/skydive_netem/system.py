"""Thin wrappers around iproute2 (``tc``, ``ip``, ``bridge``)."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass


class CommandError(RuntimeError):
    pass


def run(*args: str, timeout: float = 10) -> str:
    exe = shutil.which(args[0]) or args[0]
    proc = subprocess.run([exe, *args[1:]], text=True, capture_output=True, timeout=timeout)
    if proc.returncode:
        raise CommandError(" ".join(args) + ": " + (proc.stderr.strip() or f"exit {proc.returncode}"))
    return proc.stdout


def run_json(*args: str) -> list:
    out = run(*args)
    return json.loads(out) if out.strip() else []


# --- qdiscs --------------------------------------------------------------------

def qdiscs(dev: str) -> list[dict]:
    return run_json("tc", "-j", "-d", "qdisc", "show", "dev", dev)


def root_qdisc(dev: str) -> dict:
    roots = [q for q in qdiscs(dev) if q.get("root")]
    if len(roots) != 1:
        raise CommandError(f"Cannot identify the root qdisc of {dev}")
    return roots[0]


def signature(q: dict) -> dict:
    """The parts of a qdisc that must match for a restore to count as exact."""
    return {"kind": q.get("kind"), "options": q.get("options") or {}}


def gro_enabled(dev: str) -> bool | None:
    """Whether generic receive offload is on for ``dev`` (None if ethtool does not say)."""
    for line in run("ethtool", "-k", dev).splitlines():
        if line.startswith("generic-receive-offload:"):
            return line.split(":", 1)[1].strip().startswith("on")
    return None


def set_gro(dev: str, on: bool) -> None:
    run("ethtool", "-K", dev, "gro", "on" if on else "off")


def qdisc_stats(dev: str) -> list[dict]:
    return run_json("tc", "-j", "-s", "qdisc", "show", "dev", dev)


# --- topology ------------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    """Where and for whom traffic is shaped."""

    ip: str
    mac: str
    client_port: str  # bridge port facing the client (shaped on egress = downstream)
    uplink_port: str  # bridge port facing the network (shaped on egress = upstream)
    bridge_mac: str = ""  # frames the bridge host itself sends (e.g. API replies) stay unshaped

    @property
    def devices(self) -> list[tuple[str, str]]:
        """(device, flower match field) pairs to shape."""
        return [(self.uplink_port, "src_mac"), (self.client_port, "dst_mac")]

    def to_dict(self) -> dict:
        return {"ip": self.ip, "mac": self.mac, "client_port": self.client_port,
                "uplink_port": self.uplink_port, "bridge_mac": self.bridge_mac}


class TopologyError(RuntimeError):
    pass


def neighbor_mac(ip: str, bridge: str) -> str:
    for entry in run_json("ip", "-j", "neigh", "show", "to", ip, "dev", bridge):
        mac = entry.get("lladdr")
        if mac and "FAILED" not in entry.get("state", []):
            return mac.lower()
    raise TopologyError(f"No neighbor entry for {ip} on {bridge}")


def fdb_port(mac: str, bridge: str) -> str:
    for entry in run_json("bridge", "-j", "fdb", "show", "br", bridge):
        if (entry.get("mac") or "").lower() == mac and entry.get("master") == bridge and entry.get("ifname"):
            return entry["ifname"]
    raise TopologyError(f"{mac} is not learned on any port of {bridge}")


def link_mac(dev: str) -> str:
    links = run_json("ip", "-j", "link", "show", "dev", dev)
    return (links[0].get("address") or "").lower() if links else ""


def forwarding_ports(bridge: str) -> set[str]:
    return {
        link["ifname"]
        for link in run_json("bridge", "-j", "link", "show")
        if link.get("master") == bridge and link.get("state") == "forwarding"
    }


def default_gateway(bridge: str) -> str:
    for cmd in (("ip", "-j", "-4", "route", "show", "default"), ("ip", "-j", "-6", "route", "show", "default")):
        for route in run_json(*cmd):
            if route.get("dev") == bridge and route.get("gateway"):
                return route["gateway"]
    raise TopologyError(f"No default route via {bridge}")


def resolve_target(ip: str, bridge: str, uplink: str | None = None) -> Target:
    """Find the client's MAC and port, and the uplink port, for a client IP."""
    mac = neighbor_mac(ip, bridge)
    client_port = fdb_port(mac, bridge)
    if uplink is None:
        uplink = fdb_port(neighbor_mac(default_gateway(bridge), bridge), bridge)
    ports = forwarding_ports(bridge)
    for port in (client_port, uplink):
        if port not in ports:
            raise TopologyError(f"{port} is not a forwarding port of {bridge}")
    if client_port == uplink:
        raise TopologyError(f"{ip} is on the uplink port {uplink}; nothing to shape between them")
    return Target(ip=ip, mac=mac, client_port=client_port, uplink_port=uplink, bridge_mac=link_mac(bridge))
