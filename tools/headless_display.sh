#!/usr/bin/env bash
# Run a command on a virtual X display (Xvfb) so viewer windows never open on the real desktop.
# Usage: tools/headless_display.sh <command...>
#   e.g. tools/headless_display.sh python3 examples/single_reproducer.py --width 256 --height 256
# Xvfb is unpacked from the distro package into ~/.cache if not installed (no sudo needed).
set -euo pipefail

XVFB=$(command -v Xvfb || true)
if [[ -z "$XVFB" ]]; then
    PREFIX="${XDG_CACHE_HOME:-$HOME/.cache}/plantbraingrid-xvfb"
    XVFB="$PREFIX/usr/bin/Xvfb"
    if [[ ! -x "$XVFB" ]]; then
        mkdir -p "$PREFIX/debs"
        (cd "$PREFIX/debs" && apt-get download xvfb > /dev/null)
        dpkg-deb -x "$PREFIX"/debs/xvfb_*.deb "$PREFIX"
    fi
fi

# First free display number from :99
N=99
while [[ -e /tmp/.X11-unix/X$N || -e /tmp/.X$N-lock ]]; do N=$((N + 1)); done

"$XVFB" ":$N" -screen 0 1920x1080x24 -nolisten tcp > /dev/null 2>&1 &
XVFB_PID=$!
trap 'kill $XVFB_PID 2> /dev/null' EXIT
for _ in $(seq 50); do [[ -e /tmp/.X11-unix/X$N ]] && break; sleep 0.1; done

DISPLAY=":$N" WAYLAND_DISPLAY= "$@"
