#!/bin/bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_NAME="${1:-heltec_v3}"
PORT="${2:-$(ls /dev/cu.usbserial* /dev/cu.SLAB_USBtoUART* /dev/cu.usbmodem* /dev/ttyUSB* /dev/ttyACM* 2>/dev/null | head -n1 || true)}"
[ -n "$PORT" ] || { echo "No USB serial port found. Usage: $0 [heltec_v3|diy_s3z_e22] /dev/cu.usbserial-XXX"; exit 1; }

PIO_PY="/Users/e2ret/Desktop/Noema RNSGate/E22_Reticulum/venv/bin/python"
[ -x "$PIO_PY" ] || PIO_PY="python3"

cd "$DIR/firmware"
"$PIO_PY" -m platformio run -e "$ENV_NAME" -t upload --upload-port "$PORT"
