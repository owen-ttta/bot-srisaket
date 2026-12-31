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
# คลิปวัดกระแส แก้ชื่อได้ด้วย NAME_A, NAME_B, ... (A-C = PC321, A2-C2 = PC473)
CHANNELS = {"A": "ไฟเข้าตู้จราจร", "B": "ไฟ UPS", "C": "ไฟการไฟฟ้า",
            "A2": "สายหลักตู้ผ่านเบรกเกอร์", "B2": "สายหลักเข้าตู้ผ่าน terminal",
            "C2": "ไฟเข้าจากตู้หลัก"}
MAIN = "A"  # จุดที่บอกว่าไฟจราจรยังมีไฟอยู่ไหม
DEVICE, DEVICE2 = "device", "device2"  # key ใน state สำหรับตัวมิเตอร์เอง
# fresh = เงียบเกินกี่วินาทีจึงสงสัยว่าหลุด (PC321 ส่งทุก 2-3 วินาที, PC473 ทุก 16 วินาที)
METERS = {
    DEVICE: {"name": "มิเตอร์ตัวใหญ่", "id": "TUYA_DEVICE_ID", "fresh": 30,
             "volts": ("VoltageA", "VoltageB", "VoltageC"),
             "amps": {"A": "CurrentA", "B": "CurrentB", "C": "CurrentC"}},
    DEVICE2: {"name": "มิเตอร์ตัวเล็ก", "id": "TUYA_DEVICE_ID2", "fresh": 50,
              "volts": ("voltage_a", "voltage_b", "voltage_c"),
              "amps": {"A2": "current_a", "B2": "current_b", "C2": "current_c"}},
}
# มิเตอร์ตัวเล็กวัดแรงดันตามลำดับ ตู้หลัก -> C2 -> terminal -> B2 -> เบรกเกอร์ -> A2 -> ตู้จราจร
PATH = "path"  # key ใน state สำหรับจุดที่ไฟขาดบนสายนี้
FAULTS = {
    "main": "ไฟไม่มาจากตู้หลัก",
    "terminal": "ไฟขาดที่ terminal",
    "breaker": "ไฟขาดที่เบรกเกอร์ (ทริปหรือสายหลุด)",
    "load": "ไฟขาดหลังเบรกเกอร์ (เบรกเกอร์ยังมีไฟ แต่ไม่มีกระแสเข้าตู้)",
}
VOLT_MIN = 100
AGENT_SECONDS = 20  # IRIV ส่งค่าทุก 2 วินาที เงียบเกินนี้ถือว่าหลุด
AGENT_EVERY = 2
SECOND_EVERY = 5  # เมื่อโควตาจำกัด เช็กมิเตอร์ตัวที่สองทุกกี่รอบ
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


def meters():
    """มิเตอร์ที่ใช้อยู่ ตัวที่สองมีหรือไม่มีก็ได้"""
    return [m for m in METERS if m == DEVICE or os.environ.get(METERS[m]["id"])]


def channels():
    return [key for m in meters() for key in METERS[m]["amps"]]


def channel_name(key):
    return os.environ.get("NAME_" + key) or CHANNELS[key]


def has_power(amps):
    return amps >= num("AMP_MIN", 0.1)


def locate(volts, amps):
    """หาจุดที่ไฟขาดจากจุดวัดที่ไกลที่สุดที่ยังมีไฟ (None = ปกติ)"""
    if volts["A2"] >= VOLT_MIN:
        return None if any(has_power(v) for v in amps.values()) else "load"
    if volts["B2"] >= VOLT_MIN:
        return "breaker"
    return "terminal" if volts["C2"] >= VOLT_MIN else "main"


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


def pace(fastest, now, calls, load=1):
    """เช็กถี่ที่สุดเท่าที่โควตา Tuya ที่เหลือจะพอถึงสิ้นเดือน"""
    quota = num("TUYA_QUOTA", 25000)
    month_end = (now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                 + timedelta(days=32)).replace(day=1)
    left = max(quota - calls, 1)
    return max(fastest, min((month_end - now).total_seconds() / left * load, 600))


class Tuya:
    blind_seconds, blind_text = BLIND_SECONDS, "ติดต่อ Tuya ไม่ได้"

    def __init__(self):
        self.base = need("TUYA_ENDPOINT").rstrip("/")
        self.cid = need("TUYA_CLIENT_ID")
        self.secret = need("TUYA_CLIENT_SECRET")
        need("TUYA_DEVICE_ID")
        self.token, self.expires = "", 0
        self.volts = {}  # แรงดันล่าสุดของแต่ละมิเตอร์
        self.last_report = {}  # เวลาที่มิเตอร์แต่ละตัวส่งค่าล่าสุด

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

    def is_online(self, device):
        info = self.get(f"/v2.0/cloud/thing/{device}")
        online = info.get("is_online", info.get("online"))
        if not isinstance(online, bool):
            raise RuntimeError("Tuya ไม่ได้ส่งสถานะออนไลน์มา")
        return online

    def currents(self, meter=DEVICE):
        """กระแส (A) ของแต่ละคลิป หรือ None ถ้าอุปกรณ์ออฟไลน์"""
        spec = METERS[meter]
        device = need(spec["id"])
        props = self.get(f"/v2.0/cloud/thing/{device}/shadow/properties")["properties"]
        last = self.last_report[meter] = max((p.get("time") or 0 for p in props), default=0) / 1000
        # ข้อมูลใหม่ = ออนไลน์แน่ ไม่ต้องเปลืองโควตา Tuya ถามซ้ำ
        if time.time() - last > spec["fresh"] and not self.is_online(device):
            return None
        values = {p["code"]: p["value"] for p in props}
        try:
            volts = {key: values[code] / 10 for key, code in zip(spec["amps"], spec["volts"])}
            self.volts[meter] = volts
            # ไฟเลี้ยงตัวใหญ่หาย มิเตอร์กำลังจะดับ กระแสที่อ่านได้จึงเชื่อไม่ได้
            if meter == DEVICE and max(volts.values()) < VOLT_MIN:
                return None
            return {key: values[code] / 1000 for key, code in spec["amps"].items()}
        except (KeyError, TypeError):
            raise RuntimeError("Tuya ไม่ได้ส่งค่ากระแสมา") from None


class Agent:
    """ค่าที่ IRIV อ่านจากมิเตอร์ผ่านวงแลนแล้วส่งมา (ไม่ใช้ Tuya Cloud)"""
    blind_seconds, blind_text = 60, "IRIV ขาดการติดต่อ ไฟหรือเน็ตที่ตู้อาจดับ"
    received, readings = 0, {}  # ใช้ร่วมกันทั้งโปรแกรม

    def __init__(self):
        self.volts, self.last_report = {}, {}

    @classmethod
    def receive(cls, data):
        now, readings = time.time(), dict(cls.readings)
        for meter, row in data.items():
            volts, amps = ([float(x) for x in row[k]] for k in ("volts", "amps"))
            age = float(row["age"])
            if meter not in METERS or len(volts) != 3 or len(amps) != 3 or not 0 <= age < 1e9:
                raise ValueError(meter)
            readings[meter] = (now - age, volts, amps)
        cls.readings, cls.received = readings, now

    def currents(self, meter=DEVICE):
        if time.time() - self.received > AGENT_SECONDS:
            raise RuntimeError("IRIV ไม่ได้ส่งค่ามา")
        keys = METERS[meter]["amps"]
        last, volts, amps = self.readings.get(meter, (0, None, None))
        self.last_report[meter] = last
        if time.time() - last > AGENT_SECONDS:
            return None
        self.volts[meter] = dict(zip(keys, volts))
        if meter == DEVICE and max(volts) < VOLT_MIN:  # ไฟเลี้ยงมิเตอร์กำลังจะหมด
            return None
        return dict(zip(keys, amps))


def source():
    """ตั้ง METER_TOKEN ไว้ = รับค่าจาก IRIV ถ้าไม่ตั้ง = อ่านจาก Tuya Cloud"""
    return Agent() if os.environ.get("METER_TOKEN") else Tuya()


def describe(amps, meter=DEVICE, volts=None):
    if amps is None:
        return METERS[meter]["name"] + "ออฟไลน์"
    on = {k: has_power(v) for k, v in amps.items()}
    fault = None
    if meter == DEVICE2:
        on = {k: v >= VOLT_MIN for k, v in volts.items()}
        fault = locate(volts, amps)
    return "\n".join([f"{channel_name(k)}: {'ไฟมา' if v else 'ไฟไม่มา'}" for k, v in on.items()]
                     + ([FAULTS[fault]] if fault else []))


def check_all():
    src = source()
    return "\n".join(describe(src.currents(m), m, src.volts.get(m)) for m in meters())


def send_test():
    send_line(f"✅ ทดสอบระบบแจ้งเตือน ที่แยก {place()}\n{check_all()}")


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
    names = ", ".join(channel_name(k) for k in keys if k not in METERS)
    if names:
        gap = " " if names[-1].isascii() else ""  # "ไฟการไฟฟ้าดับ" แต่ "ไฟ UPS ดับ"
        lines.append(names + gap + ("ดับ" if down else "กลับมาแล้ว") + f" ที่แยก {place()}")
    for key in keys:
        if key in METERS:
            name = METERS[key]["name"]
            lines.append(f"{name}ออฟไลน์ ที่แยก {place()} (ไฟอาจดับหรือเน็ตหลุด)" if down
                         else f"{name}กลับมาออนไลน์แล้ว ที่แยก {place()}")
    if (names or DEVICE2 in keys) and MAIN not in keys and main_on is not None:
        lines.append(f"{channel_name(MAIN)}: {'ยังมีไฟ' if main_on else 'ไฟไม่มา'}")
    return "\n".join(lines + [stamp(when)])


def evaluate(state, amps, now, wait, notify_back, send, record, last_report=0,
             meter=DEVICE, main_on=None):
    """ตัดสินทีละมิเตอร์ state เก็บเฉพาะจุดที่ไฟไม่มา: {key: {"since": ..., "alerted": True}}"""
    ts = now.timestamp()
    down = {meter: amps is None}
    if amps is not None:  # ออฟไลน์ = ไม่รู้ว่าแต่ละช่องมีไฟไหม จึงคงสถานะเดิมไว้
        down.update({key: not has_power(v) for key, v in amps.items()})

    due, back = {}, []
    for key, is_down in down.items():
        if is_down:
            # Tuya รู้ว่าออฟไลน์ช้าหลายนาที จึงนับจากค่าล่าสุดที่อุปกรณ์ส่งมา
            start = min(last_report, ts) if key == meter and last_report else ts
            item = state.setdefault(key, {"since": start})
            limit = max(wait, OFFLINE_WAIT) if key == meter else wait
            if not item.get("alerted") and ts - item["since"] >= limit:
                due.setdefault(item["since"], []).append(key)
        elif key in state:
            back.append(key)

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


def evaluate_path(state, fault, now, wait, notify_back, send, record, main_on=None):
    """แจ้งจุดที่ไฟขาดบนสายเข้าตู้จราจร และแจ้งใหม่ถ้าจุดเปลี่ยน"""
    ts = now.timestamp()
    item = state.get(PATH)
    tail = "" if main_on is None else f"\n{channel_name(MAIN)}: {'ยังมีไฟ' if main_on else 'ไฟไม่มา'}"
    if item and item["where"] != fault:
        told = item.get("told") or item.get("alerted")
        if fault is None and told and notify_back:
            send(f"สายเข้าตู้จราจรกลับมาปกติแล้ว ที่แยก {place()}{tail}\n{stamp(now)}")
        record(item["where"], item["since"], ts, bool(item.get("alerted")))
        del state[PATH]
        if fault:
            state[PATH] = {"since": ts, "where": fault, "told": bool(told)}
    elif fault and not item:
        state[PATH] = {"since": ts, "where": fault}
    item = state.get(PATH)
    if item and not item.get("alerted") and ts - item["since"] >= wait:
        when = datetime.fromtimestamp(item["since"], TH)
        send(f"{FAULTS[fault]} ที่แยก {place()}{tail}\n{stamp(when)}")
        item["alerted"] = True


def blind(since, alerted, now, send, src=Tuya):
    """แจ้งครั้งเดียวเมื่ออ่านค่าไม่ได้นาน ไม่อย่างนั้นกลุ่มจะนึกว่าไฟปกติ"""
    if alerted or now.timestamp() - since < src.blind_seconds:
        return alerted
    send(f"ระบบเช็กไฟไม่ได้ ที่แยก {place()} ({src.blind_text} ระหว่างนี้จะไม่แจ้งไฟดับ)\n"
         + stamp(datetime.fromtimestamp(since, TH)))
    return True


def pending(state, age, meter=DEVICE):
    """ถ้าต้องเช็กถี่ขึ้น คืนจำนวนวินาที (จำกัดเวลาเพื่อไม่ให้เปลืองโควตา Tuya)"""
    if meter in state:
        return None if state[meter].get("alerted") else STALE_SECONDS
    keys = [PATH] if meter == DEVICE2 else METERS[meter]["amps"]
    if any(k in state and not state[k].get("alerted") for k in keys):
        return FAST_SECONDS
    return STALE_SECONDS if METERS[meter]["fresh"] < age < 900 else None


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
        tuya = source()
        local = isinstance(tuya, Agent)
        need("LINE_TOKEN"), need("LINE_TO")
        wait = num("OUTAGE_SECONDS", 10)
        interval = max(10, num("POLL_SECONDS", 10))
        notify_back = num("NOTIFY_BACK", 0) > 0
        state = load_state()
        log("เริ่มเฝ้าดู")
        previous, latest, saved, last_error = {}, {}, None, None
        fail_since, fail_told = None, False
        rounds, everything = 0, True
        while not stop.is_set():
            errors = []
            # โควตาจำกัด: ตัวหลักเช็กทุกรอบ ตัวที่สองเช็กทุกรอบเมื่อโควตาเหลือพอหรือกำลังมีเหตุ
            for meter in meters():
                if meter != DEVICE and not everything and rounds % SECOND_EVERY:
                    continue
                try:
                    try:
                        amps = tuya.currents(meter)
                    except Exception:
                        if meter == DEVICE:
                            now = datetime.now(TH)
                            fail_since = fail_since or now.timestamp()
                            fail_told = blind(fail_since, fail_told, now, send_line, tuya)
                        raise
                    now = datetime.now(TH)
                    if meter == DEVICE:
                        if fail_told:
                            send_line(f"ระบบกลับมาเช็กไฟได้แล้ว ที่แยก {place()}\n{stamp(now)}")
                        fail_since, fail_told = None, False
                    latest[meter] = amps
                    volts = tuya.volts.get(meter)
                    text = describe(amps, meter, volts).replace("\n", ", ")
                    if text != previous.get(meter):
                        log(text)
                        previous[meter] = text
                    status.update(checked=now.timestamp(),
                                  online=any(v is not None for v in latest.values()),
                                  amps={k: v for m in latest.values() if m for k, v in m.items()},
                                  volts={k: v for m in latest if latest[m]
                                         for k, v in tuya.volts[m].items()})
                    main = latest.get(DEVICE)
                    main_on = has_power(main[MAIN]) if main else None
                    try:
                        # ตัวเล็กตัดสินจากแรงดันด้วย evaluate_path ส่วน evaluate ดูแค่ว่าหลุดไหม
                        evaluate(state, {} if meter == DEVICE2 and amps else amps, now, wait,
                                 notify_back, send_line, add_history,
                                 tuya.last_report.get(meter, 0), meter, main_on)
                        if meter == DEVICE2 and amps:
                            evaluate_path(state, locate(volts, amps), now, wait, notify_back,
                                          send_line, add_history, main_on)
                    finally:
                        if state != saved:
                            save(state)
                            saved = json.loads(json.dumps(state))
                        status["down"] = {k: dict(v) for k, v in state.items()}
                except Exception as e:
                    errors.append(str(e))
            status["error"] = " / ".join(dict.fromkeys(errors)) or None
            if status["error"] and status["error"] != last_error:
                log(f"ผิดพลาด: {status['error']}")
            last_error = status["error"]
            if local:
                status["interval"] = AGENT_EVERY
                stop.wait(AGENT_EVERY)
                continue
            rounds += 1
            fast = min(filter(None, (pending(state, time.time() - tuya.last_report.get(m, 0), m)
                                     for m in meters())), default=None)
            load = 1 + (len(meters()) - 1) / SECOND_EVERY
            normal = pace(interval, datetime.now(TH), usage(), load)
            everything = bool(fast) or normal <= interval
            status["interval"] = min(normal, fast or normal)
            stop.wait(status["interval"])


def main():
    load_env()
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "test":
        send_test()
        return print("ส่งแล้ว เช็กใน LINE ได้เลย")
    if command == "check":
        return print(check_all())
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
