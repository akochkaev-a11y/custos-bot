#!/usr/bin/env bash
set -euo pipefail
test "$(id -u)" -eq 0
cd -- "$(dirname -- "$0")"
python3 -m unittest discover -s tests -v
python3 -m py_compile relay.py configure.py
id connect-line >/dev/null 2>&1 || useradd --system --home /var/lib/connect-line --shell /usr/sbin/nologin connect-line
install -d -m 750 -o root -g connect-line /etc/connect-line
install -d -m 700 -o connect-line -g connect-line /var/lib/connect-line
install -d -m 755 /opt/connect-line
systemctl stop connect-line.service 2>/dev/null || true
install -m 644 relay.py configure.py /opt/connect-line/
install -m 644 connect-line.service /etc/systemd/system/connect-line.service
systemctl daemon-reload
echo 'CONNECT_LINE_STAGED: separate service; Custos files and service unchanged'
