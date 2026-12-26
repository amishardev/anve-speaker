#!/usr/bin/env bash
# Installs the small Linux (anve-lab.service), or takes it away with --remove (its disk goes too).
#
#   tools/install_lab.sh FOLDER     FOLDER holds the finished image: anve-lab.qcow2, vmlinuz, initrd.img, sums.txt
#                                   (ANVE Box tools/lab/make_image.sh makes it)
#   tools/install_lab.sh            only our own part again; the image stays as it is
#   CLOUD=http://...                before it: another cloud, for trying it out
#
# It gets a copy of its own in /opt/anve-lab, owned by root: its user can't read the speaker's folder, and the
# speaker's user can't change what it runs.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
UNIT=/etc/systemd/system/anve-lab.service
PLACE=/opt/anve-lab; IMAGE=/opt/anve-lab-image
if [ "${1:-}" = "--remove" ]; then
  sudo systemctl disable --now anve-lab.service 2>/dev/null || true
  sudo rm -rf "$UNIT" "$PLACE" "$IMAGE" /var/lib/anve-lab; sudo systemctl daemon-reload
  echo "removed"; exit 0
fi
[ -e /dev/kvm ] || { echo "this computer can't run a virtual machine (/dev/kvm is missing)"; exit 1; }
for one in qemu-system-aarch64 qemu-img bwrap; do
  command -v "$one" >/dev/null || sudo DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=8 install -y --no-install-recommends qemu-system-arm qemu-utils bubblewrap
done
if [ -n "${1:-}" ]; then
  sudo sh -c "cd '$1' && sha256sum --quiet -c sums.txt" || { echo "the image is damaged"; exit 1; }
  # Each image has a folder of its own: a disk is a layer over the one it was made from, and stays on it.
  NAME="$(sudo cat "$1/made.txt")-$(sudo sha256sum "$1/sums.txt" | cut -c1-8)"; ON="$(sudo cat /var/lib/anve-lab/image 2>/dev/null || true)"
  sudo mkdir -p "$IMAGE"
  if [ ! -d "$IMAGE/$NAME" ]; then
    NEW="$(sudo mktemp -d "$IMAGE/.new.XXXXXX")"
    for one in anve-lab.qcow2 vmlinuz initrd.img sums.txt made.txt; do sudo cp --reflink=auto "$1/$one" "$NEW/"; done
    sudo chown -R root:root "$NEW"; sudo chmod -R a+rX,go-w "$NEW"; sudo mv "$NEW" "$IMAGE/$NAME"
    sudo sync -f "$IMAGE/$NAME/anve-lab.qcow2"  # else the first start waits until it is on the card
  fi
  sudo ln -sfn "$NAME" "$IMAGE/current"
  for one in "$IMAGE"/* "$IMAGE"/.new.*; do  # an older one goes once no disk lies on it
    case "$one" in "$IMAGE/current" | "$IMAGE/$NAME" | "$ON" | *'*') ;; *) sudo rm -rf "$one" ;; esac
  done
fi
[ -f "$IMAGE/current/anve-lab.qcow2" ] || { echo "there is no image yet: name its folder"; exit 1; }
CLOUD="${CLOUD:-$("$HERE/.venv/bin/python" -c "
import sys; sys.path.insert(0, '$HERE')
from anve_device import config; print(config.load()['boxlink']['cloud'])" 2>/dev/null || echo https://box.anveai.com)}"
id anve-lab >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin --groups kvm anve-lab
SITE="$("$HERE/.venv/bin/python" -c "import websockets, pathlib; print(pathlib.Path(websockets.__file__).parent.parent)")"
NEW="$(sudo mktemp -d /opt/anve-lab.XXXXXX)"
sudo mkdir -p "$NEW/lib"
for one in websockets cryptography cffi pycparser; do [ -d "$SITE/$one" ] && sudo cp -r "$SITE/$one" "$NEW/lib/"; done
sudo cp "$SITE"/_cffi_backend*.so "$NEW/lib/" 2>/dev/null || true
sudo cp -r "$HERE/anvebox_agent" "$NEW/"
sudo find "$NEW" -name __pycache__ -type d -prune -exec rm -rf {} +
sudo chown -R root:root "$NEW"; sudo chmod -R a+rX,go-w "$NEW"
(cd / && sudo env PYTHONPATH="$NEW/lib:$NEW" PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -c "import anvebox_agent.cloud.lab") || { sudo rm -rf "$NEW"; echo "it doesn't start here; nothing was changed"; exit 1; }
sudo systemctl stop anve-lab.service 2>/dev/null || true
sudo rm -rf "$PLACE"; sudo mv "$NEW" "$PLACE"
sed "s|@CLOUD@|$CLOUD|" "$HERE/systemd/anve-lab.service" | sudo tee "$UNIT" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable anve-lab.service >/dev/null 2>&1
sudo systemctl restart anve-lab.service
sleep 4
echo "the small Linux: $(systemctl is-active anve-lab), towards $CLOUD"
journalctl -u anve-lab -n 3 --no-pager -o cat | sed 's/^/  /'
