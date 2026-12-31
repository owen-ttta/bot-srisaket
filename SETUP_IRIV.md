# อ่านมิเตอร์ผ่านวงแลนด้วย IRIV (ไม่ใช้ Tuya Cloud)

```
PC321, PC473 ──(แลน)── IRIV: meter_agent.py ──(HTTPS ทุก 2 วินาที)── เซิร์ฟเวอร์: บอท + หน้าเว็บ ── LINE
```

IRIV แค่อ่านค่าและส่งต่อ การตัดสินว่าไฟดับและการส่ง LINE อยู่บนเซิร์ฟเวอร์

> **เครื่อง IRIV เป็นตัวควบคุมไฟจราจรสำรอง** ห้ามแก้หรือรีสตาร์ต service `iriv-*`, `mosquitto` และการตั้งค่าเน็ตเดิม
> ของเรามีแค่ `~/outage-agent` และ `outage-agent.service`

## เงื่อนไขของเครือข่าย

- วงแลนของตู้กับวงของมิเตอร์ใช้เลข `192.168.1.x` ซ้ำกัน agent จึงเพิ่มเส้นทางเฉพาะ IP ของมิเตอร์ผ่านเราเตอร์ตู้ (`via`) เอง เส้นทางนี้หายเมื่อรีบูต แล้ว agent จะเพิ่มใหม่ตอนเริ่ม
- ต้องตั้ง **DHCP reservation** ให้มิเตอร์ทั้ง 2 ตัวที่เราเตอร์เน็ต ถ้า IP เปลี่ยนจะอ่านไม่ได้
- IP ของมิเตอร์ต้องไม่ซ้ำกับอุปกรณ์ในวงของตู้
- เราเตอร์ทั้ง 2 ตัวและ IRIV ต้องใช้ไฟจากอินเวอร์เตอร์/UPS

## ติดตั้ง

1. สร้าง token บนเซิร์ฟเวอร์ แล้วใส่ใน `.env` เป็น `METER_TOKEN=...` (อย่างน้อย 32 ตัวอักษร) แล้วรีสตาร์ตบอท

   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(36))"
   ```

2. บน IRIV

   ```bash
   umask 077 && mkdir ~/outage-agent && cd ~/outage-agent    # คัดลอก meter_agent.py มาไว้ที่นี่
   python3 -m venv venv && ./venv/bin/pip install tinytuya==1.22.1
   ```

3. สร้าง `~/outage-agent/agent.json` (เป็นความลับ ห้ามขึ้น GitHub)

   ```json
   {
     "url": "https://โดเมนของบอท/api/meters",
     "token": "ค่าเดียวกับ METER_TOKEN",
     "via": "IP เราเตอร์ตู้",
     "dev": "eth0",
     "meters": {
       "device":  {"id": "Device ID", "key": "Local Key", "ip": "IP ของ PC321", "version": 3.5},
       "device2": {"id": "Device ID", "key": "Local Key", "ip": "IP ของ PC473", "version": 3.4}
     }
   }
   ```

   Local Key ดูได้จาก `python -m tinytuya wizard` **ถ้าลบมิเตอร์แล้วจับคู่ใหม่ Local Key จะเปลี่ยน** ต้องแก้ไฟล์นี้

4. ติดตั้ง service

   ```bash
   sudo cp outage-agent.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now outage-agent
   ```

## ตรวจสอบ

```bash
systemctl status outage-agent
journalctl -u outage-agent -n 20
```

| อาการ | สาเหตุที่เป็นไปได้ |
|---|---|
| กลุ่มได้ "ระบบเช็กไฟไม่ได้ (IRIV ขาดการติดต่อ...)" | IRIV ดับ หรือเน็ตที่ตู้หลุด |
| "มิเตอร์ตัวใหญ่/ตัวเล็กออฟไลน์" | มิเตอร์ไม่มีไฟ, WiFi หลุด หรือ IP เปลี่ยน |
| log ขึ้น `Check device key or version` | Local Key เปลี่ยน |
| log ขึ้น `ส่งค่าไม่ได้: HTTP Error 401` | token ไม่ตรงกับ `METER_TOKEN` |

## ถอนออก / กลับไปใช้ Tuya Cloud

```bash
# บน IRIV
sudo systemctl disable --now outage-agent
sudo rm /etc/systemd/system/outage-agent.service && sudo systemctl daemon-reload
sudo ip route del IP_PC321/32; sudo ip route del IP_PC473/32
```

แล้วลบบรรทัด `METER_TOKEN` ใน `.env` บนเซิร์ฟเวอร์และรีสตาร์ตบอท
