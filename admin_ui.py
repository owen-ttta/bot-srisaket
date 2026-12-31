"""หน้าเว็บจัดการบอทแจ้งไฟดับ ปกติเปิดได้เฉพาะในเครื่องนี้

python3 admin_ui.py           เปิดหน้าเว็บ แล้วกดเริ่มเฝ้าดูเอง
python3 admin_ui.py --start   เปิดหน้าเว็บและเริ่มเฝ้าดูทันที

เปิดผ่านโดเมน: ใส่ ADMIN_DOMAIN และ ADMIN_PASSWORD ใน .env แล้วให้ HTTPS proxy
(เช่น Cloudflare Tunnel) ส่งต่อมาที่พอร์ตนี้ ชื่อผู้ใช้คือ admin
"""
import base64
import hmac
import json
import os
import sys
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import outage_line_alert as bot

PORT = int(os.environ.get("ADMIN_PORT") or 8080)
ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
MAC_CERTS = "/etc/ssl/cert.pem"
ENV_FILE = bot.HERE / ".env"
PAGE = bot.HERE / "admin_ui.html"

SECRETS = ("TUYA_CLIENT_SECRET", "LINE_TOKEN")  # ไม่ส่งค่ากลับไปที่เบราว์เซอร์
REQUIRED = ("TUYA_ENDPOINT", "TUYA_CLIENT_ID", "TUYA_CLIENT_SECRET", "TUYA_DEVICE_ID",
            "LINE_TOKEN", "LINE_TO")
DEFAULTS = {"PLACE": bot.PLACE, "TUYA_DEVICE_ID2": "", **{"NAME_" + k: v for k, v in bot.CHANNELS.items()},
            "AMP_MIN": "0.1", "OUTAGE_SECONDS": "10", "POLL_SECONDS": "10", "NOTIFY_BACK": "0"}
RANGES = {"AMP_MIN": (0.02, 80), "OUTAGE_SECONDS": (0, 86400), "POLL_SECONDS": (10, 3600)}
KEYS = REQUIRED + tuple(DEFAULTS)

logs = deque(maxlen=100)
busy = threading.Lock()  # ให้คำสั่งเริ่ม/หยุด/บันทึก ทำทีละอย่าง


class BadRequest(Exception):
    pass


def log(msg):
    bot.log(msg)
    logs.append({"time": time.time(), "text": msg})


class Monitor:
    def __init__(self):
        self.thread, self.stop_event, self.status = None, None, {}

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        if self.running():
            return
        missing = [k for k in REQUIRED if not os.environ.get(k)]
        if missing:
            raise BadRequest("ยังไม่ได้ใส่ค่า " + ", ".join(missing))
        bot.lock().close()  # แจ้งทันทีถ้ามีโปรแกรมอื่นเฝ้าดูอยู่
        self.stop_event, self.status = threading.Event(), {}
        self.thread = threading.Thread(target=self._run, args=(self.stop_event, self.status),
                                       daemon=True)
        self.thread.start()

    def _run(self, stop, status):
        try:
            bot.watch(stop, status, log)
        except (Exception, SystemExit) as e:
            status["error"] = str(e)
            log(f"หยุดทำงาน: {e}")

    def stop(self):
        if not self.running():
            return
        self.stop_event.set()
        self.thread.join(60)
        if self.running():
            raise RuntimeError("ยังหยุดไม่สำเร็จ ลองอีกครั้ง")
        log("หยุดเฝ้าดู")


monitor = Monitor()


def clean(values):
    """ตรวจค่าที่ส่งมา คืนเฉพาะค่าที่เปลี่ยนจริง"""
    if not isinstance(values, dict):
        raise BadRequest("ข้อมูลไม่ถูกต้อง")
    out = {}
    for key, value in values.items():
        if key not in KEYS or not isinstance(value, str):
            raise BadRequest(f"ค่า {key} ไม่ถูกต้อง")
        value = value.strip()
        if not value.isprintable() or value != value.strip("\"'"):
            raise BadRequest(f"ค่า {key} มีอักขระที่ใช้ไม่ได้")
        if key in SECRETS and not value:
            continue  # เว้นว่าง = ใช้ค่าเดิม
        if value == (os.environ.get(key) or DEFAULTS.get(key, "")):
            continue
        if not value and key != "TUYA_DEVICE_ID2":
            raise BadRequest(f"{key} ห้ามเว้นว่าง")
        if key in RANGES:
            low, high = RANGES[key]
            try:
                ok = low <= float(value) <= high
            except ValueError:
                ok = False
            if not ok:
                raise BadRequest(f"{key} ต้องเป็นตัวเลข {low} ถึง {high}")
        if key == "NOTIFY_BACK" and value not in ("0", "1"):
            raise BadRequest("NOTIFY_BACK ต้องเป็น 0 หรือ 1")
        if key == "TUYA_ENDPOINT" and not value.startswith("https://"):
            raise BadRequest("TUYA_ENDPOINT ต้องขึ้นต้นด้วย https://")
        out[key] = value
    return out


def write_env(changes):
    """แก้เฉพาะบรรทัดที่เปลี่ยน คอมเมนต์และค่าอื่นใน .env คงเดิม"""
    lines = ENV_FILE.read_text(encoding="utf-8-sig").splitlines() if ENV_FILE.exists() else []
    left = dict(changes)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and key in left:  # load_env ใช้บรรทัดแรกที่เจอ
            lines[i] = f"{key}={left.pop(key)}"
    lines += [f"{k}={v}" for k, v in left.items()]
    # ไฟล์ชั่วคราวจาก mkstemp อ่านได้เฉพาะเจ้าของ เพราะข้างในมีรหัสลับ
    fd, tmp = tempfile.mkstemp(prefix=".env.", dir=bot.HERE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, ENV_FILE)
    except BaseException:
        os.unlink(tmp)
        raise


def save_settings(values):
    changes = clean(values)
    if not changes:
        return "ไม่มีค่าที่เปลี่ยน"
    was_running = monitor.running()
    monitor.stop()
    write_env(changes)
    os.environ.update(changes)
    if {"TUYA_DEVICE_ID", "TUYA_DEVICE_ID2"} & set(changes):
        bot.STATE_FILE.unlink(missing_ok=True)  # สถานะค้างเป็นของอุปกรณ์ตัวเก่า
    log("บันทึกการตั้งค่า: " + ", ".join(changes))
    if was_running:
        monitor.start()
        return "บันทึกแล้ว และเริ่มเฝ้าดูใหม่ด้วยค่าล่าสุด"
    return "บันทึกแล้ว"


def start(_):
    monitor.start()
    return "เริ่มเฝ้าดูแล้ว"


def stop(_):
    monitor.stop()
    return "หยุดเฝ้าดูแล้ว"


def check(_):
    text = bot.check_all().replace("\n", ", ")
    log("เช็กไฟ: " + text)
    return text


def test_line(_):
    bot.send_test()
    log("ส่งข้อความทดสอบไป LINE")
    return "ส่งข้อความทดสอบแล้ว เช็กใน LINE ได้เลย"


ACTIONS = {"/api/settings": save_settings, "/api/start": start, "/api/stop": stop,
           "/api/check": check, "/api/test-line": test_line}


def history():
    try:
        with bot.HISTORY_FILE.open(encoding="utf-8") as f:
            lines = deque(f, maxlen=50)
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass  # บรรทัดที่เขียนไม่ครบ
    return rows[::-1]


def get_status():
    return {"now": time.time(), "running": monitor.running(), **monitor.status,
            "place": bot.place(), "names": {k: bot.channel_name(k) for k in bot.channels()},
            "meters": {m: bot.METERS[m]["name"] for m in bot.METERS}, "faults": bot.FAULTS,
            "volt_min": bot.VOLT_MIN, "small": list(bot.METERS[bot.DEVICE2]["amps"]), "amp_min": bot.num("AMP_MIN", 0.1), "missing": [k for k in REQUIRED if not os.environ.get(k)],
            "history": history(), "logs": list(logs)[::-1]}


def get_settings():
    return {"values": {k: os.environ.get(k) or DEFAULTS.get(k, "")
                       for k in KEYS if k not in SECRETS},
            "secrets": {k: bool(os.environ.get(k)) for k in SECRETS}}


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def reply(self, code, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if code == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="outage-alert", charset="UTF-8"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        # กันเว็บอื่นในเบราว์เซอร์สั่งงานหน้านี้ (CSRF / DNS rebinding)
        host, origin = self.headers.get("Host"), self.headers.get("Origin")
        own = {o for o in ORIGINS if o.split("//")[1] == host}
        if not own or (origin is not None and origin not in own):
            self.reply(403, {"error": "ไม่อนุญาต"})
            return False
        password = os.environ.get("ADMIN_PASSWORD")
        if password:
            want = b"Basic " + base64.b64encode(f"admin:{password}".encode())
            got = (self.headers.get("Authorization") or "").encode("utf-8", "replace")
            if not hmac.compare_digest(got, want):
                self.reply(401, {"error": "ต้องเข้าสู่ระบบ"})
                return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        if self.path == "/":
            self.reply(200, PAGE.read_bytes(), "text/html")
        elif self.path == "/api/status":
            self.reply(200, get_status())
        elif self.path == "/api/settings":
            self.reply(200, get_settings())
        else:
            self.reply(404, {"error": "ไม่พบหน้านี้"})

    def is_agent(self):
        token = os.environ.get("METER_TOKEN", "")
        got = (self.headers.get("Authorization") or "").encode("utf-8", "replace")
        if len(token) >= 32 and hmac.compare_digest(got, b"Bearer " + token.encode()):
            return True
        self.reply(401, {"error": "ไม่อนุญาต"})
        return False

    def do_POST(self):
        from_agent = self.path == "/api/meters"  # IRIV ใช้ token แยก สั่งอย่างอื่นไม่ได้
        if not (self.is_agent() if from_agent else self.allowed()):
            return
        action = ACTIONS.get(self.path)
        if not action and not from_agent:
            return self.reply(404, {"error": "ไม่พบคำสั่งนี้"})
        if self.headers.get("Content-Type") != "application/json":
            return self.reply(415, {"error": "ต้องส่งเป็น JSON"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= 100_000:
                raise ValueError
            data = json.loads(self.rfile.read(size))
        except ValueError:
            return self.reply(400, {"error": "ข้อมูลไม่ถูกต้อง"})
        if from_agent:
            try:
                bot.Agent.receive(data)
            except (ValueError, KeyError, TypeError, AttributeError):
                return self.reply(400, {"error": "ข้อมูลไม่ถูกต้อง"})
            return self.reply(200, {})
        try:
            with busy:
                message = action(data)
        except BadRequest as e:
            return self.reply(400, {"error": str(e)})
        except (Exception, SystemExit) as e:  # need() ใช้ sys.exit
            log(f"ผิดพลาด: {e}")
            return self.reply(502, {"error": str(e)})
        self.reply(200, {"message": message})

    def log_message(self, *args):
        pass


def setup_domain():
    domain = os.environ.get("ADMIN_DOMAIN")
    if not domain:
        return f"http://localhost:{PORT}"
    if len(os.environ.get("ADMIN_PASSWORD", "")) < 16:
        sys.exit("เปิดผ่านโดเมนต้องมี ADMIN_PASSWORD อย่างน้อย 16 ตัวอักษร")
    ORIGINS.add("https://" + domain)
    return "https://" + domain


def main():
    bot.load_env()
    if os.path.exists(MAC_CERTS):
        os.environ.setdefault("SSL_CERT_FILE", MAC_CERTS)
    url = setup_domain()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    if "--start" in sys.argv[1:]:
        try:
            monitor.start()
        except (BadRequest, RuntimeError) as e:
            log(f"เริ่มเฝ้าดูไม่ได้: {e}")
    print(f"เปิด {url} (กด Ctrl+C เพื่อหยุด)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
