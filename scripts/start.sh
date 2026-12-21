#!/usr/bin/env bash
# Start skydive-netem on demand as a transient systemd unit (gone after reboot).
# Extra arguments are passed to `skydive-netem serve`, e.g. --allow-from 192.168.1.0/24
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
unit=skydive-netem

if systemctl is-active --quiet "$unit"; then
  echo "$unit is already running; use scripts/stop.sh first" >&2
  exit 1
fi
nix build "path:$repo" --out-link "$repo/result"
sudo systemctl reset-failed "$unit" 2>/dev/null || true
sudo systemd-run --unit="$unit" --description="skydive-netem impairment API" \
  --property=KillMode=mixed --property=RuntimeDirectory=skydive-netem \
  "$repo/result/bin/skydive-netem" serve --open-firewall "$@"
sleep 1
systemctl --no-pager --lines=5 status "$unit" || true
echo
echo "API token: sudo cat /var/lib/skydive-netem/token"
echo "Logs:      journalctl -fu $unit"
