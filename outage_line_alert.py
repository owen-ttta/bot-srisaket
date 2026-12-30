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
USAGE_FILE = HERE / "tuya_usage.json"
usage_lock = threading.Lock()
TH = timezone(timedelta(hours=7))
PLACE = "โรงไอติม ศรีสะเกษ"
# คลิปวัดกระแสของ PC321 แก้ชื่อได้ด้วย NAME_A, NAME_B, NAME_C
CHANNELS = {"A": "ไฟเข้าตู้จราจร", "B": "ไฟ UPS", "C": "ไฟการไฟฟ้า"}
MAIN = "A"  # จุดที่บอกว่าไฟจราจรยังมีไฟอยู่ไหม
DEVICE = "device"  # key ใน state สำหรับตัวอุปกรณ์วัดเอง
FRESH_SECONDS = 30  # PC321 ส่งค่าทุก 2-3 วินาที
BLIND_SECONDS = 600  # เช็ก Tuya ไม่ได้นานแค่นี้จึงแจ้งกลุ่ม
FAST_SECONDS = 5  # เช็กถี่ขึ้นระหว่างรอยืนยันว่าไฟดับ
STALE_SECONDS = 15  # เช็กถี่ขึ้นเมื่ออุปกรณ์เงียบไป
OFFLINE_WAIT = 60  # เน็ตหลุดแวบเดียวไม่ต้องแจ้ง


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


def channel_name(key):
    return os.environ.get("NAME_" + key) or CHANNELS[key]


def has_power(amps):
    return amps >= num("AMP_MIN", 0.1)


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


def usage(add=0):
    """จำนวนครั้งที่เรียก Tuya ในเดือนนี้"""
    month = f"{datetime.now(TH):%Y-%m}"
    with usage_lock:
        try:
            data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            calls = int(data["calls"]) if data["month"] == month else 0
        except (OSError, ValueError, KeyError, TypeError):
            calls = 0
        if add:
            calls += add
            tmp = USAGE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"month": month, "calls": calls}), encoding="utf-8")
            tmp.replace(USAGE_FILE)
        return calls


def pace(fastest, now, calls):
    """เช็กถี่ที่สุดเท่าที่โควตา Tuya ที่เหลือจะพอถึงสิ้นเดือน"""
    quota = num("TUYA_QUOTA", 25000)
    month_end = (now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                 + timedelta(days=32)).replace(day=1)
    left = max(quota - calls, 1)
    return max(fastest, min((month_end - now).total_seconds() / left, 600))


class Tuya:
    def __init__(self):
        self.base = need("TUYA_ENDPOINT").rstrip("/")
        self.cid = need("TUYA_CLIENT_ID")
        self.secret = need("TUYA_CLIENT_SECRET")
        self.device = need("TUYA_DEVICE_ID")
        self.token, self.expires = "", 0
        self.last_report = 0  # เวลาที่อุปกรณ์ส่งค่าล่าสุด

    def _call(self, path, token=""):
        t, nonce = str(int(time.time() * 1000)), uuid.uuid4().hex
        to_sign = "\n".join(["GET", hashlib.sha256(b"").hexdigest(), "", path])
        msg = self.cid + token + t + nonce + to_sign
        sign = hmac.new(self.secret.encode(), msg.encode(), hashlib.sha256)
        headers = {"client_id": self.cid, "t": t, "nonce": nonce,
                   "sign_method": "HMAC-SHA256", "sign": sign.hexdigest().upper()}
        if token:
            headers["access_token"] = token
        usage(1)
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

    def currents(self):
        """กระแส (A) ของแต่ละคลิป หรือ None ถ้าอุปกรณ์ออฟไลน์"""
        props = self.get(f"/v2.0/cloud/thing/{self.device}/shadow/properties")["properties"]
        self.last_report = max((p.get("time") or 0 for p in props), default=0) / 1000
        # ข้อมูลใหม่ = ออนไลน์แน่ ไม่ต้องเปลืองโควตา Tuya ถามซ้ำ
        if time.time() - self.last_report > FRESH_SECONDS and not self.is_online():
            return None
        values = {p["code"]: p["value"] for p in props}
        try:
            # ไฟเลี้ยงมิเตอร์หาย มิเตอร์กำลังจะดับ กระแสที่อ่านได้จึงเชื่อไม่ได้
            if max(values["Voltage" + key] for key in CHANNELS) < 1000:  # 100.0 V
                return None
            return {key: values["Current" + key] / 1000 for key in CHANNELS}
        except (KeyError, TypeError):
            raise RuntimeError("Tuya ไม่ได้ส่งค่ากระแสมา") from None


def describe(amps):
    if amps is None:
        return "อุปกรณ์วัดไฟออฟไลน์"
    return "\n".join(f"{channel_name(k)}: {'ไฟมา' if has_power(v) else 'ไฟไม่มา'}"
                     for k, v in amps.items())


def send_test():
    amps = Tuya().currents()
    send_line(f"✅ ทดสอบระบบแจ้งเตือน ที่แยก {place()}\n{describe(amps)}")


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


def compose(keys, down, when, main_on=None):
    lines = []
    names = ", ".join(channel_name(k) for k in keys if k != DEVICE)
    if names:
        gap = " " if names[-1].isascii() else ""  # "ไฟการไฟฟ้าดับ" แต่ "ไฟ UPS ดับ"
        lines.append(names + gap + ("ดับ" if down else "กลับมาแล้ว") + f" ที่แยก {place()}")
    if DEVICE in keys:
        lines.append(f"อุปกรณ์วัดไฟออฟไลน์ ที่แยก {place()} (ไฟอาจดับหรือเน็ตหลุด)" if down
                     else f"อุปกรณ์วัดไฟกลับมาออนไลน์แล้ว ที่แยก {place()}")
    if names and MAIN not in keys and main_on is not None:
        lines.append(f"{channel_name(MAIN)}: {'ยังมีไฟ' if main_on else 'ไฟไม่มา'}")
    return "\n".join(lines + [stamp(when)])


def evaluate(state, amps, now, wait, notify_back, send, record, last_report=0):
    """state เก็บเฉพาะจุดที่ไฟไม่มา: {key: {"since": ..., "alerted": True}}"""
    ts = now.timestamp()
    down = {DEVICE: amps is None}
    if amps is not None:  # ออฟไลน์ = ไม่รู้ว่าแต่ละช่องมีไฟไหม จึงคงสถานะเดิมไว้
        down.update({key: not has_power(v) for key, v in amps.items()})

    due, back = {}, []
    for key, is_down in down.items():
        if is_down:
            # Tuya รู้ว่าออฟไลน์ช้าหลายนาที จึงนับจากค่าล่าสุดที่อุปกรณ์ส่งมา
            start = min(last_report, ts) if key == DEVICE and last_report else ts
            item = state.setdefault(key, {"since": start})
            if not item.get("alerted") and ts - item["since"] >= (max(wait, OFFLINE_WAIT) if key == DEVICE else wait):
                due.setdefault(item["since"], []).append(key)
        elif key in state:
            back.append(key)

    main_on = None if amps is None else has_power(amps[MAIN])
    # จุดที่ดับพร้อมกันรวมเป็นข้อความเดียว
    for since, keys in due.items():
        send(compose(keys, True, datetime.fromtimestamp(since, TH), main_on))
        for key in keys:
            state[key]["alerted"] = True
    told = [key for key in back if state[key].get("alerted")]
    if told and notify_back:
        send(compose(told, False, now, main_on))
    for key in back:
        item = state.pop(key)
        record(key, item["since"], ts, bool(item.get("alerted")))


def blind(since, alerted, now, send):
    """แจ้งครั้งเดียวเมื่อเช็ก Tuya ไม่ได้นาน ไม่อย่างนั้นกลุ่มจะนึกว่าไฟปกติ"""
    if alerted or now.timestamp() - since < BLIND_SECONDS:
        return alerted
    send(f"ระบบเช็กไฟไม่ได้ ที่แยก {place()} (ติดต่อ Tuya ไม่ได้ ระหว่างนี้จะไม่แจ้งไฟดับ)\n"
         + stamp(datetime.fromtimestamp(since, TH)))
    return True


def pending(state, age):
    """ถ้าต้องเช็กถี่ขึ้น คืนจำนวนวินาที (จำกัดเวลาเพื่อไม่ให้เปลืองโควตา Tuya)"""
    if any(not v.get("alerted") for k, v in state.items() if k != DEVICE) and DEVICE not in state:
        return FAST_SECONDS
    if not state.get(DEVICE, {"alerted": True}).get("alerted"):
        return STALE_SECONDS
    return STALE_SECONDS if DEVICE not in state and FRESH_SECONDS < age < 900 else None


def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {k: v for k, v in state.items() if isinstance(v, dict) and "since" in v}
    except (OSError, ValueError, AttributeError):
        return {}


def add_history(key, start, end, alerted):
    row = {"key": key, "start": start, "end": end, "alerted": alerted}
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
        wait = num("OUTAGE_SECONDS", 10)
        interval = max(10, num("POLL_SECONDS", 10))
        notify_back = num("NOTIFY_BACK", 0) > 0
        state = load_state()
        log("เริ่มเฝ้าดู")
        previous = None
        fail_since, fail_told = None, False
        while not stop.is_set():
            try:
                try:
                    amps = tuya.currents()
                except Exception:
                    now = datetime.now(TH)
                    fail_since = fail_since or now.timestamp()
                    fail_told = blind(fail_since, fail_told, now, send_line)
                    raise
                now = datetime.now(TH)
                if fail_told:
                    send_line(f"ระบบกลับมาเช็กไฟได้แล้ว ที่แยก {place()}\n{stamp(now)}")
                fail_since, fail_told = None, False
                text = describe(amps).replace("\n", ", ")
                if text != previous:
                    log(text)
                    previous = text
                status.update(online=amps is not None, amps=amps, checked=now.timestamp())
                try:
                    evaluate(state, amps, now, wait, notify_back, send_line, add_history,
                             tuya.last_report)
                finally:
                    save(state)
                    status["down"] = {k: dict(v) for k, v in state.items()}
                status["error"] = None
            except Exception as e:
                status["error"] = str(e)
                log(f"ผิดพลาด: {e}")
            fast = pending(state, time.time() - tuya.last_report)
            normal = pace(interval, datetime.now(TH), usage())
            status["interval"] = min(normal, fast or normal)
            stop.wait(status["interval"])


def main():
    load_env()
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "test":
        send_test()
        return print("ส่งแล้ว เช็กใน LINE ได้เลย")
    if command == "check":
        return print(describe(Tuya().currents()))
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
