#!/usr/bin/env python3
"""แจ้งเตือนไฟดับเข้า LINE โดยดูว่าอุปกรณ์ Tuya ที่บ้านออนไลน์อยู่หรือไม่
ต้องรันบนเครื่องนอกบ้าน (เช่น VPS) เพราะไฟดับแล้วเครื่องในบ้านจะส่งข้อความไม่ได้
ใช้ Python 3.9 ขึ้นไป ไม่ต้องติดตั้งไลบรารีเพิ่ม

  python outage_line_alert.py check   ดูว่าอุปกรณ์ออนไลน์อยู่ไหม
  python outage_line_alert.py test    ส่งข้อความทดสอบเข้า LINE
  python outage_line_alert.py         เริ่มเฝ้าดู
"""
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "outage_state.json"
TH = timezone(timedelta(hours=7))


def load_env():
    path = HERE / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def need(key):
    value = os.environ.get(key, "")
    if not value:
        sys.exit(f"ยังไม่ได้ใส่ค่า {key} ในไฟล์ .env")
    return value


def num(key, default):
    return float(os.environ.get(key) or default)


def http(method, url, headers, body=None):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            return json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from None


class Tuya:
    def __init__(self):
        self.base = need("TUYA_ENDPOINT").rstrip("/")
        self.cid = need("TUYA_CLIENT_ID")
        self.secret = need("TUYA_CLIENT_SECRET")
        self.device = need("TUYA_DEVICE_ID")
        self.token, self.expires = "", 0

    def _call(self, path, token=""):
        t, nonce = str(int(time.time() * 1000)), uuid.uuid4().hex
        to_sign = "\n".join(["GET", hashlib.sha256(b"").hexdigest(), "", path])
        msg = self.cid + token + t + nonce + to_sign
        sign = hmac.new(self.secret.encode(), msg.encode(), hashlib.sha256)
        headers = {"client_id": self.cid, "t": t, "nonce": nonce,
                   "sign_method": "HMAC-SHA256", "sign": sign.hexdigest().upper()}
        if token:
            headers["access_token"] = token
        return http("GET", self.base + path, headers)

    def get(self, path):
        for attempt in range(2):
            if time.time() >= self.expires:
                r = self._call("/v1.0/token?grant_type=1")
                if not r.get("success"):
                    raise RuntimeError(f"Tuya token: {r.get('code')} {r.get('msg')}")
                self.token = r["result"]["access_token"]
                self.expires = time.time() + r["result"]["expire_time"] - 60
            r = self._call(path, self.token)
            if r.get("success"):
                return r["result"]
            if r.get("code") in (1010, 1011) and attempt == 0:  # token หมดอายุ
                self.expires = 0
                continue
            raise RuntimeError(f"Tuya: {r.get('code')} {r.get('msg')}")

    def is_online(self):
        info = self.get(f"/v2.0/cloud/thing/{self.device}")
        online = info.get("is_online", info.get("online"))
        if not isinstance(online, bool):
            raise RuntimeError("Tuya ไม่ได้ส่งสถานะออนไลน์มา")
        return online


def send_line(text):
    base = os.environ.get("LINE_API", "https://api.line.me")
    body = json.dumps({"to": need("LINE_TO"),
                       "messages": [{"type": "text", "text": text}]}).encode()
    http("POST", base + "/v2/bot/message/push",
         {"Content-Type": "application/json",
          "Authorization": "Bearer " + need("LINE_TOKEN")}, body)


def log(msg):
    print(f"{datetime.now(TH):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def save(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def evaluate(state, online, now, wait, notify_back, send):
    """เปลี่ยน state หลังส่งสำเร็จเท่านั้น ถ้าส่งพลาดจะลองใหม่รอบหน้า"""
    ts = now.timestamp()
    if online:
        if state.get("alerted") and notify_back:
            send(f"✅ ไฟมาแล้ว {now:%H:%M} น.\n"
                 f"ดับไปประมาณ {(ts - state['since']) / 60:.0f} นาที")
        state.clear()
        return
    since = state.setdefault("since", ts)
    if not state.get("alerted") and ts - since >= wait:
        start = datetime.fromtimestamp(since, TH)
        send(f"⚠️ ไฟที่บ้านน่าจะดับ\nมิเตอร์ขาดการติดต่อตั้งแต่ประมาณ {start:%H:%M} น.\n"
             "(หรืออินเทอร์เน็ตบ้านหลุด)")
        state["alerted"] = True


def main():
    load_env()
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "test":
        send_line("✅ ทดสอบ: เชื่อม LINE สำเร็จ")
        return print("ส่งแล้ว เช็กใน LINE ได้เลย")
    tuya = Tuya()
    if command == "check":
        return print("ออนไลน์" if tuya.is_online() else "ออฟไลน์")
    if command != "run":
        sys.exit(__doc__)

    need("LINE_TOKEN"), need("LINE_TO")
    wait = num("OUTAGE_SECONDS", 60)
    interval = max(10, num("POLL_SECONDS", 30))
    notify_back = num("NOTIFY_BACK", 0) > 0
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    log("เริ่มเฝ้าดู")
    previous = None
    while True:
        try:
            online = tuya.is_online()
            if online != previous:
                log("ออนไลน์" if online else "ออฟไลน์")
                previous = online
            try:
                evaluate(state, online, datetime.now(TH), wait, notify_back, send_line)
            finally:
                save(state)
        except Exception as e:  # เน็ตหลุดหรือ API ล่ม: จดไว้แล้วลองรอบหน้า
            log(f"ผิดพลาด: {e}")
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except RuntimeError as e:
        sys.exit(f"ผิดพลาด: {e}")
