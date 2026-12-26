#!/usr/bin/env bash
# Installs the keeper of the person's small apps (anve-apps.service), or takes it away with --remove (their
# files in /var/lib/anve-apps stay; --remove --files deletes them too).
#
# It gets a copy of its own in /opt/anve-apps, owned by root: its user can't read the speaker's folder, and
# the speaker's user can't change what it runs.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
UNIT=/etc/systemd/system/anve-apps.service
PLACE=/opt/anve-apps
if [ "${1:-}" = "--remove" ]; then
  sudo systemctl disable --now anve-apps.service 2>/dev/null || true
  sudo rm -rf "$UNIT" "$PLACE"; sudo systemctl daemon-reload
  [ "${2:-}" = "--files" ] && sudo rm -rf /var/lib/anve-apps
  echo "removed"; exit 0
fi
CLOUD="$("$HERE/.venv/bin/python" -c "
import sys; sys.path.insert(0, '$HERE')
from anve_device import config; print(config.load()['boxlink']['cloud'])" 2>/dev/null || echo https://box.anveai.com)"
id anve-apps >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin anve-apps
SITE="$("$HERE/.venv/bin/python" -c "import websockets, pathlib; print(pathlib.Path(websockets.__file__).parent.parent)")"
NEW="$(sudo mktemp -d /opt/anve-apps.XXXXXX)"
sudo mkdir -p "$NEW/lib"
for one in websockets cryptography cffi pycparser; do [ -d "$SITE/$one" ] && sudo cp -r "$SITE/$one" "$NEW/lib/"; done
sudo cp "$SITE"/_cffi_backend*.so "$NEW/lib/" 2>/dev/null || true
sudo cp -r "$HERE/anvebox_agent" "$NEW/"
sudo find "$NEW" -name __pycache__ -type d -prune -exec rm -rf {} +
sudo chown -R root:root "$NEW"; sudo chmod -R a+rX,go-w "$NEW"
(cd / && sudo env PYTHONPATH="$NEW/lib:$NEW" PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -c "import anvebox_agent.cloud.apps") || { sudo rm -rf "$NEW"; echo "it doesn't start here; nothing was changed"; exit 1; }
sudo systemctl stop anve-apps.service 2>/dev/null || true
sudo rm -rf "$PLACE"; sudo mv "$NEW" "$PLACE"
sed "s|@CLOUD@|$CLOUD|" "$HERE/systemd/anve-apps.service" | sudo tee "$UNIT" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable anve-apps.service >/dev/null 2>&1
sudo systemctl restart anve-apps.service
sleep 4
echo "the apps' keeper: $(systemctl is-active anve-apps), towards $CLOUD"
journalctl -u anve-apps -n 3 --no-pager -o cat | sed 's/^/  /'
