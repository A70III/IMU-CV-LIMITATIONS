# ORPHE CORE — สองเครื่องบนโต๊ะทดลอง

บันทึกผลจากการต่อ ORPHE CORE 2 เครื่องพร้อมกัน (MacBook, macOS, 2026-11-04)
ใช้คู่กับ `active/connect_two_devices.py`

---

## 1. สรุปสั้น

| เรื่อง | ผล |
|---|---|
| ต่อ 2 เครื่องพร้อมกัน | **ได้** — GATT link ขนานกันทั้งคู่ ไม่ต้องสลับ |
| ชื่อที่ advertise | `CR-3` (ทั้งสองเครื่องชื่อเหมือนกัน) |
| ตัวระบุเครื่อง | address ของ macOS (UUID) + ค่า `LR` ใน device information |
| MTU | 127 ทั้งคู่ |
| Service UUID ที่ advertise | `a54faa30-fff1-4d5c-9ff0-6ae76c13d966` (**ไม่ตรงกับค่าคงที่ใน `legacy/orphe_core.py`**) |
| Characteristic UUID | ใช้ได้ปกติ (อ่าน device information ผ่าน `24354f22-…` สำเร็จ) |

---

## 2. Registry ของสองเครื่อง (stand-in)

ค่าจริงอยู่ที่ตัวแปร `DEVICE_REGISTRY` ใน `active/connect_two_devices.py`

| label | address (macOS UUID) | LR | role |
|---|---|---|---|
| `unit_a` | `4DCB8401-F9C9-FF00-4D8A-898312679635` | 2 | **ยังไม่กำหนด** |
| `unit_b` | `ED7B693F-B015-CDF7-E6A7-6905EF68002A` | 3 | **ยังไม่กำหนด** |

**ยืนยัน mapping แล้ว:** รัน `--identify` ให้กระพริบทีละเครื่อง 2 รอบ ตรงกับลำดับ address ไม่สลับ

### ทำไมยังไม่ตั้งชื่อ role

`LR` ต่างกันระหว่างสองเครื่อง (2 กับ 3) ซึ่งเป็นตัวแยกเครื่องที่ถูกที่สุดโดยไม่ต้องกระพริบ
แต่ **ยังไม่รู้ว่า LR หมายถึงอะไร** (ซ้าย/ขวา? ตำแหน่งติดตั้ง? อย่างอื่น?) จึงเก็บเป็นตัวเลขดิบไว้ก่อน
ห้ามเดาความหมายในโค้ด — พอสรุปได้แล้วค่อยเติม `role` ใน `DEVICE_REGISTRY`

ค่าที่ประกาศไว้ให้อ้างอิง: `LR_UNIT_A = 2`, `LR_UNIT_B = 3`

---

## 3. ข้อควรระวังเรื่อง address

`4DCB8401-…` / `ED7B693F-…` เป็น **UUID ที่ macOS สร้างให้เองต่อเครื่อง** ไม่ใช่ MAC address ของฮาร์ดแวร์

- ค่าจะคงที่บนเครื่องนี้ แต่**เปลี่ยนเมื่อไปรันบนเครื่องอื่น**
- ย้ายเครื่อง → รัน `active/connect_two_devices.py --identify` ใหม่ แล้วแก้ `DEVICE_REGISTRY`
- `orphe_devices.json` เป็นแค่ cache ที่สแกนเจอ (gitignore ไว้) — `DEVICE_REGISTRY` ในโค้ดคือ source of truth
- สคริปต์จะเตือน `LR mismatch` ถ้า address ที่เชื่อมต่อได้ให้ค่า LR ไม่ตรงกับ registry (สัญญาณว่า address เพี้ยน)

---

## 4. อาการที่เจอ และสาเหตุจริง

### 4.1 `BleakBluetoothNotAvailableError: Bluetooth device is turned off`

Bluetooth ของ Mac ปิดอยู่ ไม่ใช่บั๊กของสคริปต์
เช็คด้วย `system_profiler SPBluetoothDataType` → `State: Off`
(ถ้าเป็นปัญหาสิทธิ์จะได้ error คนละแบบ ไม่ใช่ `POWERED_OFF`)

### 4.2 `Target device not found.` ทั้งที่เครื่องเปิดอยู่

**สาเหตุ: `orphe_core.Orphe.connect()` สแกนครั้งเดียวด้วย default timeout 5 วินาที**

วัดจริง (สแกน 5 วิ 4 รอบติดกัน):

| รอบ | เจอ CR-3? | rssi |
|---|---|---|
| 1 | เจอ | -40 |
| 2 | เจอ | -39 |
| 3 | **ไม่เจอ** | — |
| 4 | เจอ | -53 |

และรัน `blink_led.py` ติดกัน 5 ครั้ง → `Target device not found.` ทั้ง 5 ครั้ง

**วิธีแก้ที่ใช้ในสคริปต์ใหม่:** สะสม advertisement ต่อเนื่องจนครบจำนวนที่ต้องการ (หรือครบ timeout)
พร้อม retry — ด้วยวิธีนี้เจอทั้งสองเครื่องในหน้าต่าง 30-60 วิ

### 4.3 เครื่องหายจากการ advertise

- **ขณะเชื่อมต่ออยู่** อุปกรณ์จะหยุด advertise (ต่อได้ทีละ central เท่านั้นตามปกติของ BLE)
- **หลังไม่ได้ต่อ** สักพักจะหลับเอง ต้องกดปุ่มปลุก
- เคย SIGKILL โปรเซสทิ้งระหว่างต่อ → เครื่องหายจากการสแกนไปพักใหญ่ (ราวกับยังค้างสถานะ connected) ต้องกดปุ่มใหม่

→ สแกนไม่เจอ ≠ โค้ดพัง ให้กดปุ่มก่อนเป็นอันดับแรก

### 4.4 Service UUID ไม่ตรงกับค่าคงที่ในโค้ด

```
orphe_core.SERVICE_ORPHE_INFORMATION_UUID = 01a9d6b5-ff6e-444a-b266-0be75e85c064
orphe_core.SERVICE_OTHER_UUID            = db1b7aca-cda5-4453-a49b-33a53d3f0833
ของจริงที่เครื่อง advertise               = a54faa30-fff1-4d5c-9ff0-6ae76c13d966
```

สแกนแบบกรอง `service_uuids=ORPHE_SVC` ได้ **0 ตัว**

ตอนนี้ยังไม่พังเพราะ `connect()` กรองด้วย**ชื่อ** (`"CR-" in device.name`) ไม่ได้ใช้ UUID เลย
— แต่ docstring ของ `connect()` เขียนว่า "SERVICE UUID で合致するものに接続する" ซึ่ง**ไม่ตรงกับโค้ดจริง**
ถ้าใครแก้ให้กรอง UUID ตาม docstring จะต่อไม่ติดทันที → สคริปต์ใหม่จึงกรองด้วยชื่อและคอมเมนต์เตือนไว้

### 4.5 `connect()` กับ 2 เครื่อง = เลือกแบบสุ่ม

โค้ดเดิม `break` ที่ตัวแรกที่เจอ → ลำดับขึ้นกับว่าสแกนเจอตัวไหนก่อน (สลับได้ทุกครั้ง)
จึงต้องต่อด้วย address ที่ระบุชัดเจน (`connect(address)`)

### 4.6 ไม่เกี่ยวกับบั๊ก: SIGINT ตอนรันเป็น background job

`python ... &` จาก non-interactive shell จะสืบทอด `SIGINT = SIG_IGN` ทำให้ `kill -INT` ไม่ทำอะไร
(`signal.getsignal(SIGINT)` คืน `1`)
**ไม่ใช่บั๊กของ `blink_led.py`** — ถ้าจะทดสอบ Ctrl+C ให้รันใน terminal จริง หรือ reset `SIG_DFL` ก่อน `exec`

---

## 5. วิธีใช้ `active/connect_two_devices.py`

```bash
.venv/bin/python active/connect_two_devices.py                 # หา 2 เครื่อง + ต่อ + identify
.venv/bin/python active/connect_two_devices.py --identify      # กระพริบทีละเครื่องเพื่อ map
.venv/bin/python active/connect_two_devices.py -n 1            # มีเครื่องเดียว
.venv/bin/python active/connect_two_devices.py -t 60           # สแกนนานขึ้น (default 30 วิ)
.venv/bin/python active/connect_two_devices.py --rescan        # ข้าม cache (ยังใช้ registry)
```

ต่างจาก `orphe_core.connect()` ตรงที่:

1. สะสม advertisement แทน single-pass scan
2. ต่อด้วย address ชัดเจน → รู้แน่ว่าคุยกับ `unit_a` หรือ `unit_b`
3. ใช้ `DEVICE_REGISTRY` เป็น source of truth → ปกติต่อตรงได้เลยไม่ต้องสแกน
4. ต่อขนานด้วย `asyncio.gather`
5. ถ้าเครื่องใดไม่ติด → สแกนอีกรอบหาตัวที่ยังขาด (ไม่รอ timeout เปล่าๆ เหมือนเดิม)
6. เตือนเมื่อ LR ที่อ่านได้ไม่ตรงกับ registry (สัญญาณว่า address เพี้ยน)
7. cache ใน `orphe_devices.json` (gitignored) เป็นแค่ตัวช่วย ไม่ใช่ข้อมูลหลัก

---

## 6. ยังค้างอยู่ / TODO

- [ ] ตัดสินความหมายของ `LR` แล้วเติม `role` ใน `DEVICE_REGISTRY`
- [ ] ตัดสินใจว่าจะแก้ `legacy/orphe_core.py` ไหม: เพิ่ม retry ใน `connect()`, แก้ docstring, แก้ค่า service UUID ให้ตรง
- [ ] ตรวจว่า `set_led` กระพริบ**เห็นจริง**บนฮาร์ดแวร์ทั้งสองเครื่อง (ยังไม่ได้ยืนยันด้วยตา — ยืนยันแค่ว่า write สำเร็จและ อ่านค่ากลับได้)
- [ ] ทดสอบพาธ Ctrl+C ของ `blink_led.py` ใน terminal จริง
- [ ] ตรวจค่า `battery = 1` ว่าคือ 1% หรือเป็น raw ADC (ทั้งสองเครื่องรายงานค่าเดียวกัน)

---

## 7. Live dashboard (`active/live_dashboard.py`)

เว็บแดชบอร์ด realtime ต่อ ORPHE 2 เครื่องพร้อมกัน ผ่าน SSE (stdlib ล้วน ไม่เพิ่ม dependency)

```bash
.venv/bin/python active/live_dashboard.py              # 2 เครื่อง + เปิด browser เอง
.venv/bin/python active/live_dashboard.py -n 1         # เครื่องเดียว
.venv/bin/python active/live_dashboard.py --led        # เปิด LED ค้างระหว่างสตรีม
.venv/bin/python active/live_dashboard.py -p 9000 --no-browser
```

เปิด `http://127.0.0.1:8765/` — แต่ละเครื่องมี cards แยก แสดง acc (g) / |acc| / gyro (°/s) / quat (w x y z) / rate / samples / lost พร้อมกราฟ acc xyz ย้อนหลัง 150 จุด

หน้าเว็บอ่านข้อมูลจาก `/events` (SSE) หรือ `/snapshot` (JSON ก้อนเดียว ใช้ debug ได้)

### อัตราข้อมูลที่วัดจริง (raw GATT notify, 15 วิ ต่อเครื่อง)

| เครื่อง | packets/s | bytes/packet | ตัวอย่าง/วิ | อาการ |
|---|---|---|---|---|
| `unit_b` (LR=3) | ~50 คงที่ | 92 | ~200 | นิ่ง ไม่หลุด 15 วิ |
| `unit_a` (LR=2) | 10–20 และลดลง | 92 | 40–80 | หลุดเป็นระยะ (ครั้งหนึ่งหลุดที่ ~6 วิ) |

- type `50` = v3 (200 Hz, 4 samples ต่อ packet) → rate ที่ dashboard แสดงจึงเป็น ~200 Hz
- `unit_a` ยัง**สตรีมได้ไม่เต็มอัตรา** ต้องตรวจต่อ (แบต? เสาอากาศ? ของเสีย?) — ไม่ใช่บั๊กของโค้ด: ทดสอบด้วย `BleakClient.start_notify` เปล่าๆ ไม่ผ่าน `orphe_core` ก็ได้ผลเดียวกัน
- ทั้งสองเครื่องรายงาน `battery = 1` เหมือนกัน (ยังไม่รู้ว่าคือ 1% หรือ raw ADC)

### บทเรียนเรื่องเสถียรภาพการเชื่อมต่อ

1. **connect ที่ timeout ต้องปิดทิ้ง** — ถ้าปล่อย `BleakClient` ที่ค้างไว้ ครั้งถัดไปจะพังต่อ (`connect timed out` ซ้ำๆ) จึงต้องเรียก `disconnect()` ในพาธที่ fail (ทำแล้วใน `connect_one` → `release()`)
2. **สแกนระหว่างสตรีมอยู่จะแย่งอากาศ** — rssi ตกลงถึง -75..-93 dBm และ connect timeout ทั้งคู่ ควรกดปุ่มปลุกแล้วเว้นระยะก่อนลองใหม่
3. **`BleakError: Service Discovery has not been performed yet`** = ลิงก์หลุดหลัง `connect()` (bleak เคลียร์ service cache ตอน disconnect) → ต้อง retry การอ่าน device information ไม่ใช่ตีความว่าโค้ดผิด
4. dashboard ไม่ปิดตัวเองเมื่อเครื่องหลุด — มี manager task ต่อกลับทุก 4 วิ และหน้าเว็บโชว์สถานะ `link down` / `no data` ให้เห็น
