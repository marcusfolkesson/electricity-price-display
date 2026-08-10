#!/usr/bin/env bash
# install.sh - Install the electricity-price systemd service + timer with
# paths that match *this* machine, instead of a hardcoded guess.
#
# Usage:
#   sudo ./install.sh [--user USER] [--group GROUP] [--python PATH] [--no-enable]
#
# Run this from wherever you cloned/copied the e-Paper repo. It detects the
# actual install directory and python3 binary automatically.
set -euo pipefail

SERVICE_USER="$(logname 2>/dev/null || echo pi)"
SERVICE_GROUP="${SERVICE_USER}"
PYTHON_BIN="$(command -v python3 || true)"
ENABLE_NOW=1

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user) SERVICE_USER="$2"; SERVICE_GROUP="$2"; shift 2 ;;
        --group) SERVICE_GROUP="$2"; shift 2 ;;
        --python) PYTHON_BIN="$2"; shift 2 ;;
        --no-enable) ENABLE_NOW=0; shift ;;
        -h|--help)
            grep '^#' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *) echo "Unknown argument: $1" >&2; exit 1 ;;
    esac
done

if [[ $EUID -ne 0 ]]; then
    echo "This script must be run as root (try: sudo ./install.sh)" >&2
    exit 1
fi

if [[ -z "$PYTHON_BIN" ]]; then
    echo "Could not find python3 on PATH. Pass it explicitly with --python /path/to/python3" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="$SCRIPT_DIR"

if [[ ! -f "$INSTALL_DIR/electricity_price.py" ]]; then
    echo "Could not find electricity_price.py in $INSTALL_DIR - run this script from its own directory." >&2
    exit 1
fi

if [[ ! -f "$INSTALL_DIR/e-Paper/RaspberryPi_JetsonNano/python/lib/waveshare_epd/epdconfig.py" ]]; then
    echo "The e-Paper submodule looks uninitialized. Run:" >&2
    echo "  git submodule update --init --recursive" >&2
    exit 1
fi

echo "Install dir : $INSTALL_DIR"
echo "Python bin  : $PYTHON_BIN"
echo "Run as      : $SERVICE_USER:$SERVICE_GROUP"

sed \
    -e "s#__INSTALL_DIR__#${INSTALL_DIR}#g" \
    -e "s#__PYTHON_BIN__#${PYTHON_BIN}#g" \
    -e "s#__SERVICE_USER__#${SERVICE_USER}#g" \
    -e "s#__SERVICE_GROUP__#${SERVICE_GROUP}#g" \
    "$SCRIPT_DIR/systemd/electricity-price.service.template" \
    > /etc/systemd/system/electricity-price.service

cp "$SCRIPT_DIR/systemd/electricity-price.timer" /etc/systemd/system/electricity-price.timer

if [[ ! -f /etc/electricity-price.env ]]; then
    echo "Creating /etc/electricity-price.env (edit it and add your TIBBER_TOKEN)"
    printf 'TIBBER_TOKEN=\n# Uncomment and set if you are not using the default epd7in5b_V2 panel:\n# ELECTRICITY_PRICE_DISPLAY=epd7in5_V2\n' > /etc/electricity-price.env
    chmod 600 /etc/electricity-price.env
fi

systemctl daemon-reload

if [[ "$ENABLE_NOW" -eq 1 ]]; then
    systemctl enable --now electricity-price.timer
    echo "Installed and enabled electricity-price.timer"
else
    echo "Installed unit files. Enable manually with: systemctl enable --now electricity-price.timer"
fi

echo "Don't forget to set TIBBER_TOKEN in /etc/electricity-price.env"
