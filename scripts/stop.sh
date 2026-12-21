#!/usr/bin/env bash
# Stop skydive-netem. The server restores the original qdiscs and closes the firewall port.
set -euo pipefail
sudo systemctl stop skydive-netem
echo "stopped"
