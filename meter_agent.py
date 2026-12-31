"""อ่านมิเตอร์ PC321/PC473 ผ่านวงแลน แล้วส่งค่าไปเซิร์ฟเวอร์ (รันบน IRIV)

ไม่ใช้ Tuya Cloud และไม่ตัดสินหรือส่ง LINE เอง ดูวิธีติดตั้งใน SETUP_IRIV.md
"""
import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import tinytuya

CONFIG = json.loads(Path(__file__).with_name("agent.json").read_text(encoding="utf-8"))
EVERY = 2  # อ่านและส่งทุกกี่วินาที
# หมายเลข dps ของแรงดันและกระแส เรียงตามช่อง A, B, C
DPS = {"device": {"volts": ("101", "111", "121"), "amps": ("102", "112", "122")},
       "device2": {"volts": ("101", "107", "113"), "amps": ("102", "108", "114")}}


def log(msg):
    print(msg, flush=True)


def add_route(ip):
    """วงแลนของตู้ใช้เลขซ้ำกับวงมิเตอร์ จึงต้องบอกทางไปมิเตอร์ทีละ IP (หายเองเมื่อรีบูต)"""
    if CONFIG.get("via"):
        subprocess.run(["ip", "route", "replace", ip + "/32", "via", CONFIG["via"], "dev", CONFIG["dev"]],
                       check=False, timeout=5)


class Meter(threading.Thread):
    def __init__(self, name, conf):
        super().__init__(daemon=True)
        self.key, self.conf, self.codes = name, conf, DPS[name]
        self.reading, self.seen, self.error = None, 0, None

    def update(self, reply, cache):
        """รวมค่าที่ได้ คืน True เมื่อข้อความนี้มีแรงดันและกระแสครบทุกช่อง"""
        dps = (reply or {}).get("dps") or {}
        cache.update(dps)
        if not all(c in dps for c in self.codes["volts"] + self.codes["amps"]):
            return False
        self.reading = {"volts": [cache[c] / 10 for c in self.codes["volts"]],
                        "amps": [cache[c] / 1000 for c in self.codes["amps"]]}
        self.seen = time.monotonic()
        return True

    def session(self):
        device = tinytuya.Device(self.conf["id"], self.conf["ip"], self.conf["key"],
                                 version=self.conf["version"])
        device.set_socketTimeout(3)
        device.set_socketRetryLimit(1)
        device.set_socketPersistent(True)
        cache = {}
        try:
            while True:
                start = time.monotonic()
                reply = device.status()
                # มิเตอร์ส่งค่าที่เปลี่ยนแทรกมาได้ จึงรับต่อจนกว่าจะได้ชุดเต็ม
                while not self.update(reply, cache):
                    if (reply and "Error" in reply) or time.monotonic() - start > 4:
                        raise RuntimeError((reply or {}).get("Error") or "ไม่ได้ค่าครบทุกช่อง")
                    reply = device.receive()
                if self.error:
                    log(f"{self.key}: อ่านได้แล้ว")
                    self.error = None
                time.sleep(max(0, EVERY - (time.monotonic() - start)))
        finally:
            device.close()

    def run(self):
        while True:
            try:
                add_route(self.conf["ip"])
                self.session()
            except Exception as e:
                if str(e) != self.error:
                    log(f"{self.key}: {e}")
                self.error = str(e) or type(e).__name__
            time.sleep(EVERY)


def push(meters):
    now = time.monotonic()
    body = {m.key: {"age": round(now - m.seen, 1), **m.reading} for m in meters if m.reading}
    req = urllib.request.Request(CONFIG["url"], json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + CONFIG["token"],
        "User-Agent": "meter-agent"})
    with urllib.request.urlopen(req, timeout=8) as res:
        res.read()


def main():
    meters = [Meter(name, conf) for name, conf in CONFIG["meters"].items()]
    for m in meters:
        m.start()
    failed = True
    while True:
        start = time.monotonic()
        try:
            push(meters)
            if failed:
                log("ส่งค่าไปเซิร์ฟเวอร์ได้")
            failed = False
        except Exception as e:
            if not failed:
                log(f"ส่งค่าไม่ได้: {e}")
            failed = True
        time.sleep(max(0.2, EVERY - (time.monotonic() - start)))


if __name__ == "__main__":
    main()
