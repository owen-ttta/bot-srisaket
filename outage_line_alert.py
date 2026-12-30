import hashlib
import hmac
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "outage_state.json"
HISTORY_FILE = HERE / "outage_history.jsonl"
LOCK_FILE = HERE / "outage.lock"
TH = timezone(timedelta(hours=7))
PLACE = "โรงไอติม ศรีสะเกษ"


def load_env():
    path = HERE / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def place():
    return os.environ.get("PLACE") or PLACE


def need(key):
    value = os.environ.get(key, "")
    if not value:
        sys.exit(f"ยังไม่ได้ใส่ค่า {key}")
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
            if r.get("code") in (1010, 1011) and attempt == 0:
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


def stamp(dt):
    return f"วันที่ {dt:%d/%m}/{dt.year + 543}\nเวลา {dt:%H:%M:%S}"


def evaluate(state, online, now, wait, notify_back, send):
    ts = now.timestamp()
    if online:
        if state.get("alerted") and notify_back:
            send(f"ไฟการไฟฟ้า ทำงานปกติแล้ว ที่แยก {place()}\n{stamp(now)}")
        state.clear()
        return
    since = state.setdefault("since", ts)
    if not state.get("alerted") and ts - since >= wait:
        start = datetime.fromtimestamp(since, TH)
        send(f"ไฟการไฟฟ้าดับ ที่แยก {place()}\n{stamp(start)}")
        state["alerted"] = True


def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def add_history(start, end, alerted):
    row = {"start": start, "end": end, "alerted": alerted}
    with HISTORY_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def lock():
    """กันไม่ให้เฝ้าดูซ้อนกันสองโปรแกรม (จะแจ้ง LINE ซ้ำ)"""
    f = LOCK_FILE.open("a")
    try:
        import fcntl
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:  # Windows ไม่มี fcntl
        pass
    except OSError:
        f.close()
        raise RuntimeError("มีโปรแกรมเฝ้าดูทำงานอยู่แล้ว") from None
    return f


def watch(stop, status, log=log):
    """เฝ้าดูจนกว่า stop จะถูก set และอัปเดตผลล่าสุดลงใน status"""
    with lock():
        tuya = Tuya()
        need("LINE_TOKEN"), need("LINE_TO")
        wait = num("OUTAGE_SECONDS", 60)
        interval = max(10, num("POLL_SECONDS", 30))
        notify_back = num("NOTIFY_BACK", 0) > 0
        state = load_state()
        log("เริ่มเฝ้าดู")
        previous = None
        while not stop.is_set():
            try:
                online = tuya.is_online()
                now = datetime.now(TH)
                if online != previous:
                    log("ออนไลน์" if online else "ออฟไลน์")
                    previous = online
                status.update(online=online, checked=now.timestamp())
                before = dict(state)
                try:
                    evaluate(state, online, now, wait, notify_back, send_line)
                finally:
                    save(state)
                    status.update(since=state.get("since"), alerted=bool(state.get("alerted")))
                if online and "since" in before:
                    add_history(before["since"], now.timestamp(), bool(before.get("alerted")))
                status["error"] = None
            except Exception as e:
                status["error"] = str(e)
                log(f"ผิดพลาด: {e}")
            stop.wait(interval)


def main():
    load_env()
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "test":
        send_line("✅ ทดสอบ: เชื่อม LINE สำเร็จ")
        return print("ส่งแล้ว เช็กใน LINE ได้เลย")
    if command == "check":
        return print("ออนไลน์" if Tuya().is_online() else "ออฟไลน์")
    if command != "run":
        sys.exit("วิธีใช้: python3 outage_line_alert.py [run|test|check]")
    watch(threading.Event(), {})


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except RuntimeError as e:
        sys.exit(f"ผิดพลาด: {e}")
