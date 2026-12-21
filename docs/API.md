# skydive-netem HTTP API (v1)

Base URL: `http://<middlebox>:8777`. Every endpoint except `/v1/health` needs
`Authorization: Bearer <token>`. The token lives in `/var/lib/skydive-netem/token` (root only), or is
set with the `SKYDIVE_NETEM_TOKEN` environment variable. Bodies are JSON.

Errors return `{"error": "..."}` with these codes: 400 (bad request), 401 (token), 404, 409 (topology
or engine conflict), 413/415 (body), 422 (invalid values), 500.

## `GET /v1/health`
`{"ok": true, "version": "0.2.0"}`. No auth.

## `GET /v1/status`
```json
{
  "active": true,
  "message": "Active",
  "impairment": {"latency_ms": 80.0, "jitter_ms": 20.0, "loss_pct": 1.0, "rate_mbps": 10.0},
  "target": {"ip": "192.168.1.250", "mac": "00:00:5e:00:53:01", "client_port": "wlp3s0",
             "uplink_port": "enp2s0", "bridge_mac": "00:00:5e:00:53:fe"},
  "lease_s": 30.0,
  "lease_remaining_s": 27.4,
  "counters": {"wlp3s0": {"packets": 1200, "bytes": 812000, "drops": 9, "backlog": 0, "qlen": 0}}
}
```
`message` explains the last transition, for example `"Lease expired; restored"`.

## `PUT /v1/impairment`
Applies the impairment, or changes it in place if it is already active.

| Field | Type | Default | Notes |
|---|---|---|---|
| `latency_ms` | number | 0 | 0–1000, round trip |
| `jitter_ms` | number | 0 | 0–400, extra RTT uniform in 0…J |
| `loss_pct` | number | 0 | 0–30, round-trip loss probability |
| `rate_mbps` | number | 0 | 0 = unlimited, else 0.1–1000, per direction |
| `lease_s` | number | 30 | 2–3600. Restored automatically when it runs out |
| `target_ip` | string | caller's IP | Shape another client on the bridge |

Returns the status object. Changing the target IP restores the old target first.

## `POST /v1/lease`
`{"lease_s": 30}` (optional). Renews the lease of the active impairment. Returns the status.

## `DELETE /v1/impairment`
Restores the original qdiscs. Returns the status.

## `GET /v1/limits`
The accepted ranges.

## `GET /v1/flows?seconds=1.5[&ip=...]`
Captures the client's frames for `seconds` (0.2–5) on its bridge port and groups them by flow:
```json
{"target": {...}, "seconds": 1.5, "flows": [
  {"proto": "udp", "local_ip": "192.168.1.250", "local_port": 52344,
   "remote_ip": "203.0.113.9", "remote_port": 3478,
   "packets_out": 75, "packets_in": 90, "bytes_out": 61000, "bytes_in": 98000,
   "pps": 110.0, "kbps": 846.9}
]}
```
Flows are sorted by packet count. `local_*` is the client's side.

## `GET /v1/traffic?since=<unix time>[&ip=...]`
The client's traffic in one-second buckets, counted by a passive tap on the client's bridge port
(started on the first request, stopped after 15 minutes without requests). Frames from the client
are counted as they arrive (before any impairment), frames to the client as they leave (after it).
Frames exchanged with the bridge host itself, and non-IP frames such as ARP, are not counted. While
the tap runs, receive offload (GRO) is off on the client's port, so packets are counted as they were
sent rather than merged. Only completed seconds are returned,
up to one hour back; seconds without traffic are zeros.
```json
{"time": 1797829156.42, "target": {...}, "started": 1797828633.1, "kernel_drops": 0,
 "buckets": [{"t": 1797829155, "up_bytes": 2029, "down_bytes": 4621, "up_packets": 8, "down_packets": 10}]}
```
`time` is the middlebox clock, so a controller can estimate the offset between the two clocks.
`kernel_drops` counts frames the capture socket could not keep up with (the counts are then low).

## `POST /v1/traffic/window`
Packets and bytes in a time window (at most 60 s, within the last five minutes), for all of the
client's traffic and for a set of the client's ports:
```json
{"from": 1797829150.20, "to": 1797829151.05, "ports": [["udp", 52344], ["tcp", 60886]]}
```
```json
{"time": 1797829153.1, "from": 1797829150.2, "to": 1797829151.05, "kernel_drops": 0, "complete": true,
 "all":   {"up_packets": 18, "down_packets": 21, "up_bytes": 2200, "down_bytes": 9800},
 "ports": {"up_packets": 12, "down_packets": 15, "up_bytes": 1500, "down_bytes": 8100}}
```
Times are the middlebox clock. `complete` is false when part of the window is older than the tap.

