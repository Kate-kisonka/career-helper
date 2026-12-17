#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
umask 077
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
if ! command -v google-chrome-stable && ! command -v chromium && ! command -v chromium-browser; then .venv/bin/python -m playwright install chromium; fi
systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XAUTHORITY || true
.venv/bin/python -m unittest
test -f .env || cp .env.example .env
chmod 600 .env
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/job-agent.service" <<EOF
[Unit]
Description=Job Agent local dashboard
[Service]
WorkingDirectory=$PWD
ExecStart="$PWD/.venv/bin/python" app.py
Restart=on-failure
RestartSec=15
UMask=0077

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable job-agent.service
systemctl --user restart job-agent.service
echo http://127.0.0.1:8787
sleep 1
xdg-open http://127.0.0.1:8787 || true
