# skydive-netem

Real-time network impairment for **one client** behind a Linux bridge, driven by a small HTTP API.

Set round-trip **latency**, **jitter**, **packet loss** and **bandwidth** for a single laptop and change
them while traffic flows. Other hosts on the same bridge are not affected. Built for testing how a
real-time, computer-using agent (OpenAI Skydive) reacts to bad networks. It works for any client.

```
 laptop ──Wi-Fi/Ethernet──┐                       ┌── uplink ── router ── internet
                          │  br0 on the middlebox │
                 client port (egress: downstream) │ uplink port (egress: upstream)
                          └── netem on both, matched on the laptop's MAC ──┘
```

- **Per-client.** A `prio` qdisc with a `flower` MAC filter sends only the client's frames through
  `netem`. Everyone else keeps `fq_codel`. Frames from the bridge host itself (API replies, SSH)
  are never delayed.
- **Round-trip semantics.** Values are what a ping sees. They are split across both directions,
  and loss is compounded correctly. See [`shaping.py`](src/skydive_netem/shaping.py).
- **Fail-safe.** Each impairment is held under a lease that the controller must renew. If the
  controller disappears, or the server is killed, a forked watchdog restores the original qdiscs
  exactly.
- **Auto-discovery.** The client's MAC address and bridge port are found from its IP (neighbor and
  FDB tables). The uplink port is the port of the default gateway.
- **No reordering.** Jitter never lets one packet overtake another: netem always runs with a
  `rate` (10 Gbit/s when no cap is set), which makes its queue first-in, first-out. Measured on the
  middlebox at 100 ms jitter: 49 % of a 100 packet/s stream out of order with plain netem, 0 % this
  way.
- **Flow sampling.** `GET /v1/flows` takes a short AF_PACKET capture of the client's traffic, so a
  controller can find the remote host a real-time stream goes to.
- **Real packets.** Generic receive offload (GRO) merges consecutive TCP segments into packets of up
  to 64 KB before the bridge forwards them, so netem would drop or delay a whole burst as one
  packet. GRO is turned off on a port while an impairment or the traffic tap uses it, and put back
  afterwards (also by the watchdog, or at the next start after a crash). See
  [`offloads.py`](src/skydive_netem/offloads.py).
- **Traffic accounting.** A passive tap on the client's bridge port counts every frame to and from
  the client: per-second totals for the last hour (`GET /v1/traffic`), and per-packet records for
  the last five minutes so a controller can count the packets of given ports between two moments
  (`POST /v1/traffic/window`).
- **No dependencies** beyond Python 3.10+, iproute2 and ethtool.

## Quick start (on demand)

On the middlebox (NixOS shown; any Linux with Nix works the same way):

```bash
git clone https://github.com/<you>/skydive-netem && cd skydive-netem
./scripts/start.sh --allow-from 192.168.1.0/24    # transient systemd unit, port 8777
sudo cat /var/lib/skydive-netem/token              # bearer token for clients
./scripts/stop.sh                                  # restores the network, closes the port
```

`start.sh` builds the flake, runs `skydive-netem serve --open-firewall` with `systemd-run`, and adds a
runtime-only iptables rule for the API port. Nothing is written to the system configuration, and the
unit disappears on reboot.

Without Nix, as root:

```bash
PYTHONPATH=src python3 -m skydive_netem serve --open-firewall --allow-from 192.168.1.0/24
```

To run it permanently on NixOS, import `nixosModules.default` and set
`services.skydive-netem = { enable = true; openFirewall = true; };`.

## Using the API

```bash
T=$(sudo cat /var/lib/skydive-netem/token)
# From the client itself: shape *my* traffic. 80 ms RTT, 0-20 ms jitter, 1 % loss, 10 Mbps.
curl -X PUT -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
     -d '{"latency_ms":80,"jitter_ms":20,"loss_pct":1,"rate_mbps":10,"lease_s":30}' \
     http://192.168.1.251:8777/v1/impairment
curl -X POST   -H "Authorization: Bearer $T" http://192.168.1.251:8777/v1/lease    # keep it
curl -X DELETE -H "Authorization: Bearer $T" http://192.168.1.251:8777/v1/impairment
```

The full contract is in [docs/API.md](docs/API.md).

| Value | Range | Meaning (round trip) |
|---|---|---|
| `latency_ms` | 0–1000 | Fixed added delay, split in half per direction |
| `jitter_ms` | 0–400 | Extra delay, uniform in 0…J, on top of latency |
| `loss_pct` | 0–30 | Probability a round trip is lost |
| `rate_mbps` | 0 or 0.1–1000 | Bandwidth cap per direction, 0 = unlimited |

## Command line

```
skydive-netem serve [--listen 0.0.0.0] [--port 8777] [--bridge br0] [--uplink IFACE]
                    [--open-firewall] [--allow-from CIDR] [--token-file PATH]
                    [--state-dir /run/skydive-netem] [--dry-run] [-v]
```

`--dry-run` logs the tc changes instead of applying them, so the API can be developed anywhere,
including macOS.

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v        # unit + API tests, any OS
sudo unshare -n env SKYDIVE_NETEM_INTEGRATION=1 PYTHONPATH=src \
     python3 -m unittest discover -s tests/integration -v       # real bridge in a netns
```

The integration test builds a three-host bridge inside a throwaway network namespace. It checks
latency, jitter and loss with `ping`, checks that other hosts and the bridge host are not delayed,
and checks that the original qdiscs come back exactly.

## Caveats

- With a bandwidth cap, each direction's queue holds the in-flight packets for the configured
  delay plus 250 ms of backlog, as a real bottleneck buffer would. Traffic beyond that is dropped,
  so saturating a slow cap shows up as loss and up to ~250 ms of extra delay, not minutes of queue.

- Starting, changing and stopping can drop packets that are queued at that moment.
- To keep packets in order, a packet that drew a short delay waits for the one ahead of it, as in
  any real queue. With dense traffic the observed delay therefore sits towards the top of the
  L…L+J range rather than averaging L + J/2.
- Only traffic forwarded between the two shaped ports is affected. Traffic between the client and
  the bridge host is not.

## License

MIT
