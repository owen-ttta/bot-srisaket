"""รอรับ webhook จาก LINE แล้วแสดง groupId สำหรับใส่ใน LINE_TO (ใช้ครั้งเดียวแล้วปิดได้)"""
import json
import os
import re
from http.server import BaseHTTPRequestHandler, HTTPServer

from outage_line_alert import http, load_env, need

PORT = 8000
MAC_CERTS = "/etc/ssl/cert.pem"
seen = set()


def show_group(group_id):
    # ถามชื่อกลุ่มจาก LINE เพื่อยืนยันว่าเป็นกลุ่มที่บอทอยู่จริง
    try:
        info = http("GET", f"https://api.line.me/v2/bot/group/{group_id}/summary",
                    {"Authorization": "Bearer " + need("LINE_TOKEN")})
    except Exception as e:
        print(f"ได้รับ {group_id} แต่ยืนยันกับ LINE ไม่ได้: {e}", flush=True)
        return
    seen.add(group_id)
    print(f"\nพบกลุ่ม: {info.get('groupName')}\nใส่บรรทัดนี้ใน .env\nLINE_TO={group_id}\n",
          flush=True)


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size) if 0 < size <= 1_000_000 else b""
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
        try:
            ids = [e.get("source", {}).get("groupId") for e in json.loads(body)["events"]]
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        for group_id in ids:
            if (isinstance(group_id, str) and group_id not in seen
                    and re.fullmatch(r"C[0-9a-f]{32}", group_id)):
                show_group(group_id)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    load_env()
    need("LINE_TOKEN")
    if os.path.exists(MAC_CERTS):
        os.environ.setdefault("SSL_CERT_FILE", MAC_CERTS)
    print(f"รอ webhook ที่พอร์ต {PORT} (กด Ctrl+C เพื่อหยุด)", flush=True)
    try:
        HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
