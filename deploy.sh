#!/bin/sh
# ติดตั้ง/อัปเดตบอทบนเซิร์ฟเวอร์ Linux ให้รันตลอดด้วย systemd (ล็อกอินด้วย SSH key)
# วิธีใช้: ./deploy.sh user@host [ไฟล์ key]
set -eu
[ $# -ge 1 ] || { echo "วิธีใช้: ./deploy.sh user@host [ไฟล์ key]" >&2; exit 1; }
HOST=$1
KEY=${2:-}
PORT=8765  # เปิดเฉพาะ 127.0.0.1 บนเซิร์ฟเวอร์
ssh() { command ssh ${KEY:+-i "$KEY" -o IdentitiesOnly=yes} "$@"; }
scp() { command scp ${KEY:+-i "$KEY" -o IdentitiesOnly=yes} "$@"; }
DIR=outage-alert
cd "$(dirname "$0")"

ssh "$HOST" "set -e
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || { echo 'ต้องมี Python 3.8 ขึ้นไป' >&2; exit 1; }
command -v systemctl >/dev/null || { echo 'เซิร์ฟเวอร์ไม่มี systemd' >&2; exit 1; }
mkdir -p $DIR ~/.config/systemd/user && chmod 700 $DIR"

scp -q outage_line_alert.py admin_ui.py admin_ui.html "$HOST:$DIR/"
# ไม่ทับ .env บนเซิร์ฟเวอร์ เพราะอาจแก้ผ่านหน้าเว็บไปแล้ว
if ! ssh "$HOST" "test -f $DIR/.env"; then
  scp -q .env "$HOST:$DIR/.env"
  ssh "$HOST" "chmod 600 $DIR/.env"
fi

ssh "$HOST" "cat > ~/.config/systemd/user/outage-alert.service" <<UNIT
[Unit]
Description=LINE power outage alert

[Service]
WorkingDirectory=%h/outage-alert
Environment=ADMIN_PORT=$PORT
ExecStart=/usr/bin/env python3 admin_ui.py --start
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT

ssh "$HOST" "export XDG_RUNTIME_DIR=/run/user/\$(id -u)
loginctl enable-linger 2>/dev/null || sudo -n loginctl enable-linger \$(id -un) 2>/dev/null || echo 'คำเตือน: ต้องรัน sudo loginctl enable-linger '\$(id -un)' บนเซิร์ฟเวอร์ ไม่อย่างนั้นบอทหยุดเมื่อออกจากระบบ'
systemctl --user daemon-reload
systemctl --user enable outage-alert
systemctl --user restart outage-alert
sleep 5
systemctl --user --no-pager status outage-alert"
echo "ดู URL ของหน้าเว็บได้ที่บรรทัด เปิด ... ด้านบน"
