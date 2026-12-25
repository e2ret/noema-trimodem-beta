#!/bin/bash
# Instant rollback to stock RNode firmware (heltec32_v3 or diy_s3z_e22)
set -euo pipefail
ENV_NAME="${1:-heltec32_v3}"
PORT="${2:-$(ls /dev/cu.usbserial* /dev/cu.SLAB_USBtoUART* /dev/cu.usbmodem* /dev/ttyUSB* /dev/ttyACM* 2>/dev/null | head -n1 || true)}"
[ -n "$PORT" ] || { echo "No USB serial port found. Usage: $0 [heltec32_v3|diy_s3z_e22] /dev/cu.usbserial-XXX"; exit 1; }

RNODE_DIR="/Users/e2ret/Desktop/Noema RNSGate/E22_Reticulum/RNode_Firmware"
PIO_PY="/Users/e2ret/Desktop/Noema RNSGate/E22_Reticulum/venv/bin/python"
[ -x "$PIO_PY" ] || PIO_PY="python3"

cd "$RNODE_DIR"
"$PIO_PY" -m platformio run -e "$ENV_NAME" -t upload --upload-port "$PORT"
