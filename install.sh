#!/bin/bash
set -euo pipefail

# NOEMA TriModem (Beta) — Installer for Armbian / Debian / Ubuntu / Raspberry Pi OS
# Usage:
#   sudo bash install.sh
#   sudo bash install.sh --flash   # also flash Heltec V3 via USB

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="/opt/noema-trimodem"
GW_DIR="$INSTALL_DIR/gateway"
FLASH_BOARD=0

for arg in "$@"; do
  case "$arg" in
    --flash) FLASH_BOARD=1 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root: sudo bash install.sh"
  exit 1
fi

echo "[1/5] Installing system dependencies..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git

echo "[2/5] Copying NOEMA TriModem to $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR"
cp -r "$REPO_DIR/gateway" "$INSTALL_DIR/"
[ -f "$REPO_DIR/heltec_v3_trimodem.bin" ] && cp "$REPO_DIR/heltec_v3_trimodem.bin" "$INSTALL_DIR/"

echo "[3/5] Setting up Python virtualenv..."
python3 -m venv "$GW_DIR/.venv"
"$GW_DIR/.venv/bin/pip" install -q --upgrade pip
"$GW_DIR/.venv/bin/pip" install -q -r "$GW_DIR/requirements.txt"

echo "[4/5] Configuring Reticulum (/root/.reticulum/config)..."
mkdir -p /root/.reticulum
if [ ! -f /root/.reticulum/config ]; then
  cat > /root/.reticulum/config << 'EOF'
[reticulum]
  enable_transport = Yes
  share_instance = Yes

[interfaces]
  [[TriModem KISS]]
    type = TCPClientInterface
    enabled = Yes
    target_host = 127.0.0.1
    target_port = 7634
    kiss_framing = True
EOF
fi

if [ "$FLASH_BOARD" -eq 1 ] && [ -f "$INSTALL_DIR/heltec_v3_trimodem.bin" ]; then
  PORT="$(ls /dev/ttyUSB* /dev/ttyACM* 2>/dev/null | head -n1 || true)"
  if [ -n "$PORT" ]; then
    echo "[*] Flashing Heltec V3 on $PORT..."
    systemctl stop trimodem-gw 2>/dev/null || true
    "$GW_DIR/.venv/bin/esptool" --chip esp32s3 --port "$PORT" --baud 921600 write-flash 0x10000 "$INSTALL_DIR/heltec_v3_trimodem.bin"
  else
    echo "[!] No USB serial port found for --flash, skipping."
  fi
fi

echo "[5/5] Installing systemd service (trimodem-gw)..."
systemctl disable --now trimodem-rnsd 2>/dev/null || true
cat > /etc/systemd/system/trimodem-gw.service << EOF
[Unit]
Description=NOEMA TriModem Gateway & Web UI (Beta)
After=network.target

[Service]
WorkingDirectory=${GW_DIR}
ExecStart=${GW_DIR}/.venv/bin/python3 ${GW_DIR}/app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now trimodem-gw

IP_ADDR="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo ""
echo "NOEMA TriModem (Beta) installed!"
echo "Web UI: http://${IP_ADDR:-127.0.0.1}:8080"
echo "Logs:   journalctl -u trimodem-gw -f"
