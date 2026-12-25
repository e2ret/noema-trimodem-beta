#!/bin/bash
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q flask pyserial cryptography rns lxmf nomadnet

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

cat > /etc/systemd/system/trimodem-gw.service << EOF
[Unit]
Description=NOEMA TriModem Gateway & Web UI
After=network.target

[Service]
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/.venv/bin/python3 ${APP_DIR}/app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/trimodem-rnsd.service << EOF
[Unit]
Description=Reticulum rnsd (TriModem)
After=trimodem-gw.service

[Service]
ExecStartPre=/bin/sleep 2
ExecStart=${APP_DIR}/.venv/bin/rnsd
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now trimodem-gw trimodem-rnsd
echo "Installed! Open http://$(hostname -I | awk '{print $1}'):8080"
