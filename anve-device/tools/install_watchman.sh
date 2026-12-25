#!/usr/bin/env bash
# Installs the watchman (anve_device/watchman.py) as a service, or takes it away with --remove.
# Its program is copied to a place only root can write to, as it runs as root.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
UNIT=/etc/systemd/system/anve-watchman.service
PLACE=/usr/local/lib/anve/watchman.py
if [ "${1:-}" = "--remove" ]; then
  sudo systemctl disable --now anve-watchman.service 2>/dev/null || true
  sudo rm -f "$UNIT" "$PLACE"; sudo systemctl daemon-reload; echo "removed"; exit 0
fi
sudo install -D -o root -g root -m 0644 "$HERE/anve_device/watchman.py" "$PLACE"
sed "s|@HOME@/anve-device/anve_device/watchman.py|$PLACE|" "$HERE/systemd/anve-watchman.service" | sudo tee "$UNIT" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now anve-watchman.service
sudo systemctl restart anve-watchman.service
sleep 1; systemctl is-active anve-watchman; sudo python3 -I "$PLACE" --once
