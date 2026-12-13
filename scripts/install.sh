#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
install -m 0755 "$ROOT/sysmon.py" /usr/local/bin/sysmon.py
install -m 0755 "$ROOT/sysmon-tty.py" /usr/local/bin/sysmon-tty.py
install -m 0644 "$ROOT/deploy/sysmon.service" /etc/systemd/system/sysmon.service

systemctl daemon-reload
systemctl enable --now sysmon.service
systemctl status sysmon.service --no-pager -n 5
