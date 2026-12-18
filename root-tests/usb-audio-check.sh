#!/bin/bash
# Read-only: watches the USB packets the kernel sends to the Volt 2 for 30 seconds (usbmon) and
# reports whether the USB host controller dropped or delayed any of them. Changes nothing.
#
#   sudo bash usb-audio-check.sh          run it while audio is playing and crackling
#
# The raw capture can contain audio payload. Keep it private and print its path.

set -u
[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }
SECS=${1:-30}

D=
for d in /sys/bus/usb/devices/*; do
  if [ "$(cat "$d/idVendor" 2>/dev/null)" = 2b5a ] && [ "$(cat "$d/idProduct" 2>/dev/null)" = 0021 ]; then D=$d; break; fi
done
[ -n "$D" ] || { echo "Volt 2 not found on USB."; exit 1; }
BUS=$(cat "$D/busnum"); DEV=$(printf "%03d" "$(cat "$D/devnum")")

mountpoint -q /sys/kernel/debug || mount -t debugfs none /sys/kernel/debug
M=/sys/kernel/debug/usb/usbmon/${BUS}u
[ -e "$M" ] || modprobe usbmon 2>/dev/null
[ -e "$M" ] || { echo "usbmon is not available ($M missing)."; exit 1; }

OUT=$(mktemp /tmp/usbmon-volt.XXXXXXXX) || exit 1
echo "Volt 2 is bus $BUS device $DEV ($(basename "$D")). Capturing ${SECS}s of its isochronous traffic ..."
timeout "$SECS" cat "$M" | grep -E " [SCE] Z[io]:${BUS}:${DEV}:" > "$OUT"
echo "Private capture saved to $OUT"
echo "captured $(wc -l < "$OUT") events, $(du -h "$OUT" | cut -f1)"
python3 -I "$(dirname "$0")/../tools/usbmon-parse.py" "$OUT"
