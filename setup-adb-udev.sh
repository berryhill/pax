#!/usr/bin/env bash
set -euo pipefail

printf 'SUBSYSTEM=="usb", ATTR{idVendor}=="18d1", MODE="0666", GROUP="plugdev"\n' > /etc/udev/rules.d/51-android.rules
udevadm control --reload-rules
udevadm trigger --attr-match=idVendor=18d1
echo "udev rule installed successfully."
