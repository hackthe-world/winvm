#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
dest="$HOME/.local/lib/winvm"
bin="$HOME/.local/bin"
units="$HOME/.config/systemd/user"
for tool in btrfs qemu-system-x86_64 python3 systemctl; do
  command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }
done
python3 -c 'import sys; assert sys.version_info >= (3,10)'
for path in "$units/winvm.service" "$units/winvm-autoscaler.service" "$bin/winvm-ctl" "$bin/winvm-desktop" "$bin/winvm-ssh" "$bin/winvm-tunnel"; do
  if [[ -e "$path" || -L "$path" ]]; then
    echo "Existing installation at $path; move it aside before installing." >&2
    exit 1
  fi
done
mkdir -p "$dest" "$bin" "$units"
install -m 700 launch-qemu.sh winvm_*.py "$dest/"
install -m 600 systemd/*.service "$units/"
ln -s "$dest/winvm_engine.py" "$bin/winvm-ctl"
install -m 700 winvm-desktop winvm-ssh winvm-tunnel "$bin/"
systemctl --user daemon-reload
echo "Installed. Prepare the data directory before starting winvm-ctl."
