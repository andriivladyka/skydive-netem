"""Impairment values and their translation into per-direction netem arguments.

All user-facing values are *round-trip* quantities, because that is what a
ping (or a person) observes. The shaper applies impairments on both
directions of the bridged path, so each value is split across the two
directions:

* latency   L ms  -> L/2 ms of fixed delay per direction
* jitter    J ms  -> 0..J/2 ms of uniform extra delay per direction,
                     so the round trip gains 0..J ms on top of L
* loss      P %   -> p per direction with 1 - (1 - p)^2 = P,
                     so a round trip is lost with probability P
* bandwidth R Mbps -> R Mbps cap in each direction (0 = unlimited)

Packets are never reordered. netem's own jitter lets a packet that drew a
short delay overtake one that drew a long delay (about half the packets of a
dense stream arrive out of order at 100 ms jitter). Giving netem a ``rate``
switches it to FIFO timing: a packet leaves at the later of its own due time
and the departure of the packet ahead of it, like a real queue. Without a
bandwidth cap a line-rate figure (NO_REORDER_RATE) is used, which adds no
measurable serialisation delay.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

# Inclusive limits for the round-trip values accepted by the API.
LIMITS = {
    "latency_ms": (0.0, 1000.0),
    "jitter_ms": (0.0, 400.0),
    "loss_pct": (0.0, 30.0),
    "rate_mbps": (0.0, 1000.0),
}
MIN_RATE_MBPS = 0.1  # below this netem's rate shaping gets too coarse
# netem's queue when bandwidth is unlimited: large enough to hold the delayed
# packets of a fast link without adding unrequested loss.
NETEM_LIMIT_PACKETS = 100_000
# With a bandwidth cap, the queue holds what is in flight for the configured
# delay plus this much backlog, like a real bottleneck buffer. Without a bound
# a saturated link would queue for minutes instead of dropping.
BOTTLENECK_BUFFER_S = 0.25
MIN_LIMIT_PACKETS = 64
# Rate given to netem when jitter is set without a bandwidth cap, only to keep packets in order.
NO_REORDER_RATE = "10gbit"


class ImpairmentError(ValueError):
    """Raised for invalid impairment values."""


@dataclass(frozen=True)
class Impairment:
    latency_ms: float = 0.0
    jitter_ms: float = 0.0
    loss_pct: float = 0.0
    rate_mbps: float = 0.0  # 0 means unlimited

    @classmethod
    def from_mapping(cls, data: object) -> "Impairment":
        if not isinstance(data, dict):
            raise ImpairmentError("Expected a JSON object")
        values = {}
        for key, (lo, hi) in LIMITS.items():
            raw = data.get(key, 0)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ImpairmentError(f"{key} must be a number")
            value = float(raw)
            if not math.isfinite(value) or not lo <= value <= hi:
                raise ImpairmentError(f"{key} must be between {lo:g} and {hi:g}")
            values[key] = value
        if 0 < values["rate_mbps"] < MIN_RATE_MBPS:
            raise ImpairmentError(f"rate_mbps must be 0 (unlimited) or at least {MIN_RATE_MBPS:g}")
        unknown = set(data) - set(LIMITS) - {"lease_s", "target_ip"}
        if unknown:
            raise ImpairmentError("Unknown fields: " + ", ".join(sorted(unknown)))
        return cls(**values)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def is_neutral(self) -> bool:
        return not any((self.latency_ms, self.jitter_ms, self.loss_pct, self.rate_mbps))

    def per_direction_loss_pct(self) -> float:
        p = self.loss_pct / 100
        return (1 - math.sqrt(1 - p)) * 100

    def queue_limit(self) -> int:
        """netem queue length in packets for one direction."""
        if self.rate_mbps <= 0:
            return NETEM_LIMIT_PACKETS
        held_s = (self.latency_ms + self.jitter_ms) / 2 / 1000 + BOTTLENECK_BUFFER_S
        packets = self.rate_mbps * 1e6 / 8 / 1500 * held_s  # full-size frames
        return max(MIN_LIMIT_PACKETS, math.ceil(packets))

    def netem_args(self) -> list[str]:
        """Arguments after ``tc qdisc ... netem`` for one direction."""
        base = self.latency_ms / 2
        spread = self.jitter_ms / 2
        # netem's jitter is uniform in [mean - j, mean + j]; centre it so the
        # added delay is uniform in [base, base + spread].
        mean = base + spread / 2
        var = spread / 2
        args = ["limit", str(self.queue_limit()), "delay", f"{mean:.3f}ms"]
        if var > 0:
            args.append(f"{var:.3f}ms")
        loss = self.per_direction_loss_pct()
        if loss > 0:
            args += ["loss", f"{loss:.4f}%"]
        if self.rate_mbps > 0:
            args += ["rate", f"{round(self.rate_mbps * 1000)}kbit"]
        elif var > 0:
            args += ["rate", NO_REORDER_RATE]
        return args


def limits_document() -> dict:
    return {
        key: {"min": lo, "max": hi} for key, (lo, hi) in LIMITS.items()
    } | {"rate_mbps_min_nonzero": MIN_RATE_MBPS}
