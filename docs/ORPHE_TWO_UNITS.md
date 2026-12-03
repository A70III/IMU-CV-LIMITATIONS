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

| เลขเครื่อง | label | address (macOS UUID) | LR | role |
|---|---|---|---|---|
| **เครื่อง 1** | `unit_1` | `ED7B693F-B015-CDF7-E6A7-6905EF68002A` | 3 | **ยังไม่กำหนด** |
| **เครื่อง 2** | `unit_2` | `4DCB8401-F9C9-FF00-4D8A-898312679635` | 2 | **ยังไม่กำหนด** |

> เดิมใน git history และในบันทึกช่วงแรกเรียก `unit_a` (= `unit_2` / เครื่อง 2) และ
> `unit_b` (= `unit_1` / เครื่อง 1) — เปลี่ยนชื่อแล้วเพื่อให้ตรงกับเลขที่ติดบนโต๊ะ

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
2. ต่อด้วย address ชัดเจน → รู้แน่ว่าคุยกับ `unit_2` หรือ `unit_1`
3. ใช้ `DEVICE_REGISTRY` เป็น source of truth → ปกติต่อตรงได้เลยไม่ต้องสแกน
4. ต่อขนานด้วย `asyncio.gather`
5. ถ้าเครื่องใดไม่ติด → สแกนอีกรอบหาตัวที่ยังขาด (ไม่รอ timeout เปล่าๆ เหมือนเดิม)
6. เตือนเมื่อ LR ที่อ่านได้ไม่ตรงกับ registry (สัญญาณว่า address เพี้ยน)
7. cache ใน `orphe_devices.json` (gitignored) เป็นแค่ตัวช่วย ไม่ใช่ข้อมูลหลัก

---

## 6. ทำไมมันหลุดบ่อย — สาเหตุที่ยืนยันแล้ว

เรียงตามความสำคัญ — สองข้อแรกคือบั๊กในโค้ดของเราที่แก้ไปแล้ว

### 6.1 `BleakClient(address)` สแกนหา device แบบไม่มี timeout → ค้าง

bleak 3.0.2: `BleakClient.__init__` มี `timeout=None` แล้วส่งต่อไปเป็น
`self._timeout = kwargs["timeout"]` ของ backend → `CoreBluetoothClient.connect()` เรียก
`BleakScanner.find_device_by_address(self.address, timeout=None)` = **สแกนจนเจอ ไม่มีกำหนดเวลา**

ผลคือ "ต่อไม่ติดแล้วค้าง" ไม่ใช่ "ต่อไม่ติดแล้ว error" — และถ้าผู้ใช้ไปตัดด้วย `asyncio.wait_for`
จะตัดกลางการสแกน/กลางคำขอ connect ของ CoreBluetooth

### 6.2 `asyncio.wait_for` ตัดกลาง connect → เกิด zombie link

`CentralManagerDelegate.connect()` จัดการ timeout ของตัวเองอย่างถูกต้อง (สั่ง
`cancelPeripheralConnection_` ให้) แต่ `wait_for` จากข้างนอกตัดก่อนถึงบรรทัดนั้น
→ CoreBluetooth ยังถือ link ครึ่งๆ อยู่ → **อุปกรณ์ไม่ยอมรับ connection ใหม่** จนกว่าจะหลุดเอง

หลักฐาน: `system_profiler SPBluetoothDataType` ขณะที่แอปต่ออยู่แค่เครื่องเดียว รายงาน `CR-3`
**สองตัว** ในสถานะ `Connected` (MAC `F4:1B:9B:AF:20:5D` และ `D0:A3:43:7D:01:BD`)
พอปิดแดชบอร์ดแบบสะอาด ทั้งสองรายการหายไป → ตัวที่เกินมาคือ link ค้างจากโปรเซสที่ถูก kill

**แก้แล้ว:** `connect_one()` ไม่ใช้ `wait_for` ตัดสิน timeout อีก แต่
1) หา `BLEDevice` ด้วยสแกนที่มีขอบเขตก่อน (`find_device`) ถ้าไม่เจอ → fail เร็วด้วยข้อความ
   `not advertising (asleep, or still linked to the OS)`
2) ส่ง `BLEDevice` ให้ `BleakClient` → ไม่มีการสแกนภายในของ bleak อีก
3) เหลือ `wait_for` แค่เป็น hard limit 30 วิ (กรณี backend ค้างจริงๆ เท่านั้น)

### 6.3 ตัวเครื่องเอง: unit_2 (เครื่อง 2) สตรีมได้ต่ำกว่า unit_1 (เครื่อง 1) มาก

วัดด้วย raw GATT notify (ไม่ผ่าน `orphe_core` เลย):

```
unit_1: 49,50,46,52,50,36,36,30,42,48,50,48,51,51,50  pkts/s  -> นิ่ง
unit_2: 11,8,5,6,1 ... แล้วหลุด                                -> ทรุดแล้วขาด
```

**สำคัญ:** ตอนวัดทั้งคู่อยู่ที่ RSSI ใกล้กันมาก (`unit_1 -41 dBm`, `unit_2 -42 dBm`)
→ ไม่ใช่เรื่องระยะห่างหรือสัญญาณอ่อน แต่เป็นที่ตัวเครื่อง/วิทยุของ unit_2 เอง

บางรอบ unit_2 ก็ทำได้ ~192 Hz เท่ากับ unit_1 → เป็นปัญหาที่ลิงก์/ตัวเครื่อง ไม่ใช่โค้ด
ถ้าต้องการความน่าเชื่อถือ ให้ตรวจ: ชาร์จให้เต็ม, Power cycle, วางใกล้ Mac, และเลี่ยงการสแกน
ระหว่างสตรีมอยู่ (การสแกนแย่ง airtime)

### 6.4 การอ่าน RSSI

`BleakClient` ไม่มีเมธอด `get_rssi()` สาธารณะใน bleak 3.x — อยู่ที่ backend:
```python
orphe.client._backend.get_rssi()   # CoreBluetooth ทำได้, BlueZ ไม่มี
```
ถ้าเรียก `client.get_rssi()` จะได้ `AttributeError` (แล้วโค้ดที่กลืน exception จะโชว์ RSSI ว่าง)

---

## 7. ยังค้างอยู่ / TODO

- [ ] ตัดสินความหมายของ `LR` แล้วเติม `role` ใน `DEVICE_REGISTRY`
- [ ] ตรวจ `unit_2` ว่าเป็นที่แบต/เสา/ตัวเครื่อง (สตรีมได้ 191 Hz บางรอบ, 20 Hz บางรอบ, หลุดบ่อย)
- [ ] พิจารณาเลี่ยงการสแกนระหว่างสตรีม (แย่ง airtime)
- [ ] ตัดสินใจว่าจะแก้ `legacy/orphe_core.py` ไหม: เพิ่ม retry ใน `connect()`, แก้ docstring, แก้ค่า service UUID ให้ตรง
- [ ] ตรวจว่า `set_led` กระพริบ**เห็นจริง**บนฮาร์ดแวร์ทั้งสองเครื่อง (ยังไม่ได้ยืนยันด้วยตา — ยืนยันแค่ว่า write สำเร็จและ อ่านค่ากลับได้)
- [ ] ทดสอบพาธ Ctrl+C ของ `blink_led.py` ใน terminal จริง
- [x] ~~ตรวจค่า `battery = 1`~~ → เป็น ordinal: 0=LOW, 1=MID, 2=HIGH; ทั้งคู่ = MID

---

## 8. Live dashboard (`active/live_dashboard.py`)

เว็บแดชบอร์ด realtime ต่อ ORPHE 2 เครื่องพร้อมกัน ผ่าน SSE (stdlib ล้วน ไม่เพิ่ม dependency)

```bash
.venv/bin/python active/live_dashboard.py              # 2 เครื่อง + เปิด browser เอง
.venv/bin/python active/live_dashboard.py -n 1         # เครื่องเดียว
.venv/bin/python active/live_dashboard.py --hz 100     # ตั้ง static nominal rate ที่โชว์ใน UI
.venv/bin/python active/live_dashboard.py --led        # เปิด LED ค้างระหว่างสตรีม
.venv/bin/python active/live_dashboard.py -p 9000 --no-browser
```

ไฟล์แยกกัน 2 ไฟล์:

| ไฟล์ | หน้าที่ |
|---|---|
| `active/live_dashboard.py` | server + BLE (ไม่มี HTML ฝังแล้ว) |
| `active/web/dashboard.html` | หน้าเว็บทั้งหมด (แก้แล้ว reload ได้เลย ไม่ต้องรีสตาร์ท) |

### static hertz

ช่อง **nominal rate** ในหัวเว็บเป็นค่าคงที่ที่คนตั้งเอง (default 200 Hz, เก็บใน `localStorage`)
สั่งจาก CLI ด้วย `--hz` แล้วหน้าเว็บอ่านผ่าน `/config` (ถ้า browser ยังไม่เคยจำค่า)

**มันมีผลกับอะไร (ชัดๆ):**

| มีผล | ไม่มีผล |
|---|---|
| สเกลแกนเวลาของกราฟ (window = `HISTORY / hz` วินาที) | ❌ ไม่เปลี่ยนอัตราที่เครื่องส่ง |
| คอลัมน์ `% of nominal` = `measured / nominal` | ❌ ไม่เปลี่ยน rate ที่วัดได้ |
| ข้อความใต้กราฟ `0.75 s @ 200 Hz nominal (measured 195 Hz)` | ❌ ไม่ได้ส่งค่าอะไรลง BLE |

**ทำไมตั้งอัตราที่เครื่องไม่ได้:** บล็อก device information ที่เขียนได้มีแค่
`lr, led, auto_run, log_high, log_low, acc_range, gyro_range` — **ไม่มีฟิลด์ sample rate**
อัตราส่งถูกฟิกซ์จาก firmware (v3 = 4 samples/packet ที่ ~50 packets/s ≈ 200 Hz,
v2 = type 40 ≈ 50 Hz) เลือกได้แค่ว่าจะ parse แบบไหน ไม่ใช่สั่งให้ส่งช้าลง

ถ้าอยากให้ค่านี้ "มีผลจริง" ต้องเอาไปใช้เป็น `dt` คงที่ในการคำนวณต่อ (เช่น integrate acc → velocity)
แทนการใช้ timestamp จริง — ยังไม่ได้ทำ

เปิด `http://127.0.0.1:8765/` — แต่ละเครื่องมี cards แยก แสดง acc (g) / |acc| / gyro (°/s) / quat (w x y z) / rate / samples / lost พร้อมกราฟ acc xyz ย้อนหลัง 150 จุด

หน้าเว็บอ่านข้อมูลจาก `/events` (SSE) หรือ `/snapshot` (JSON ก้อนเดียว ใช้ debug ได้)

### อัตราข้อมูลที่วัดจริง (raw GATT notify, 15 วิ ต่อเครื่อง)

| เครื่อง | packets/s | bytes/packet | ตัวอย่าง/วิ | อาการ |
|---|---|---|---|---|
| `unit_1` (LR=3) | ~50 คงที่ | 92 | ~200 | นิ่ง ไม่หลุด 15 วิ |
| `unit_2` (LR=2) | 10–20 และลดลง | 92 | 40–80 | หลุดเป็นระยะ (ครั้งหนึ่งหลุดที่ ~6 วิ) |

- type `50` = v3 (200 Hz, 4 samples ต่อ packet) → rate ที่ dashboard แสดงจึงเป็น ~200 Hz
- `unit_2` ยัง**สตรีมได้ไม่เต็มอัตรา** ต้องตรวจต่อ (แบต? เสาอากาศ? ของเสีย?) — ไม่ใช่บั๊กของโค้ด: ทดสอบด้วย `BleakClient.start_notify` เปล่าๆ ไม่ผ่าน `orphe_core` ก็ได้ผลเดียวกัน
- `battery` เป็น **ระดับ ordinal ไม่ใช่เปอร์เซ็นต์**: `0=LOW`, `1=MID`, `2=HIGH` (ยืนยันจาก `legacy/gui.py`)
  ทั้งสองเครื่องรายงาน `1` = **MID** → แบตไม่ได้ใกล้หมด อย่าตีความว่า 1%
- หน้าจอโชว์ RSSI สด (อ่านทุก 2 วิ), จำนวน link drops, และ device information ทั้งบล็อก
  (`LR · REC · auto-run`, `LED`, `log H/L`, ช่วง acc/gyro, MTU) — รีเฟรชทุก 20 วิ

### บทเรียนเรื่องเสถียรภาพการเชื่อมต่อ

1. **connect ที่ timeout ต้องปิดทิ้ง** — ถ้าปล่อย `BleakClient` ที่ค้างไว้ ครั้งถัดไปจะพังต่อ (`connect timed out` ซ้ำๆ) จึงต้องเรียก `disconnect()` ในพาธที่ fail (ทำแล้วใน `connect_one` → `release()`)
2. **สแกนระหว่างสตรีมอยู่จะแย่งอากาศ** — rssi ตกลงถึง -75..-93 dBm และ connect timeout ทั้งคู่ ควรกดปุ่มปลุกแล้วเว้นระยะก่อนลองใหม่
3. **`BleakError: Service Discovery has not been performed yet`** = ลิงก์หลุดหลัง `connect()` (bleak เคลียร์ service cache ตอน disconnect) → ต้อง retry การอ่าน device information ไม่ใช่ตีความว่าโค้ดผิด
4. dashboard ไม่ปิดตัวเองเมื่อเครื่องหลุด — มี manager task ต่อกลับทุก 4 วิ และหน้าเว็บโชว์สถานะ `link down` / `no data` ให้เห็น


---

## 9. บันทึกข้อมูลให้ตรง fps ของกล้อง (`active/record_session.py`)

### ปัญหาที่ต้องแก้

เครื่องส่งที่อัตราคงที่ของมันเอง (**~200 Hz**: 4 samples ต่อ BLE packet, ~50 packet/s)
และ **ไม่มีฟิลด์ rate ให้เขียนลง device information** → สั่งให้ส่ง 30 Hz ไม่ได้

ดังนั้น "เก็บให้ได้ Hz เท่ากับ fps กล้อง" = **resample ฝั่งเรา**:

```
raw ~200 Hz  ->  fit นาฬิกา (ลบ jitter ของ BLE)  ->  กริด fps เดียว  ->  1 แถว = 1 เฟรมวิดีโอ
```

### เวลาสองตัวที่ต้องประสาน

| นาฬิกา | ข้อดี | ข้อเสีย |
|---|---|---|
| **device** (`AccData.timestamp`, epoch ms จาก H:M:S + ตัวนับ 1 ms) | ระยะห่างสม่ำเสมอ | เป็นของแต่ละเครื่อง 2 เครื่องไม่ใช้ร่วมกัน |
| **host** (`time.monotonic()` ตอนข้อมูลมาถึง) | ใช้ร่วมกันทั้งสองเครื่อง | jitter แรง — packet มาทีละก้อนทุก ~20 ms |

ใช้ทางเดียวไม่พอ จึง **fit เส้นตรง host_ms ≈ a·seq + b ต่อเครื่อง** (least squares)
→ ได้คาบsampling จริง + เวลาที่ต่อเนื่องลบ jitter และทั้งสองเครื่องอยู่บนไทม์ไลน์เดียวกัน
รายงาน **residual RMS** ไว้ด้วย: ถ้าสูง แปลว่าลิงก์มาช้า ข้อมูลนั้นคุณภาพลด

### กล้องเป้าหมาย: iPhone 13 = 60 fps → เฟรมละ 16.667 ms

`record_session.py` ตั้ง default `--fps 60` ไว้ให้แล้ว

### ค่าที่วัดได้จริง (UNIT 1)

| รอบ | samples | คาบที่ fit | อัตราจริง | interp | เฟรมที่เติมได้ |
|---|---|---|---|---|---|
| 30 fps, 6 s | 1204 | 4.974 ms | 201.1 Hz | nearest | 180/180 (100%) |
| 60 fps, 4 s | 800 | 5.003 ms | 199.9 Hz | nearest | 240/240 (100%) |
| 60 fps, 6 s | 1372 | — | 201.1 Hz | linear | 410/413 (99.3%) |
| 60 fps, 6 s (ทั้ง 2 เครื่อง) | 1372 / 704 | — | 201.1 / 113.4 Hz | linear | 99.3% / 90.3% |

### กับดักใหญ่: `device_ms` ของ orphe_core **ไม่ monotonic**

วัดจริงจาก packet: `device_ms` ในหนึ่ง packet คือ `base+0, +14, +24, +29 ms`
แต่ packet ถัดไปเริ่มที่ `base+20` → sample ท้ายๆ ของ packet ไปอยู่**หลัง**เวลาเริ่มของ packet ถัดไป
(ถอยหลัง ~9 ms, 342 จาก 1372 แถว) → ใช้เป็นแกนเวลาไม่ได้

ทางแก้: เก็บ **`packet_ms`** (timestamp ของ packet เอง, ความละเอียด 1 ms, ห่างกัน ~20 ms สม่ำเสมอ)
แล้วสร้างแกน sample เอง = `packet_ms + 5 ms × sample_in_packet` (v3 = 4 sample/packet)
fit เส้นตรงกับ host time โดยใช้**เฉพาะแถวหัว packet** → ได้คาบจริงที่ไม่ขึ้นกับ jitter ของ BLE

ลำดับความน่าเชื่อถือของแกน: `device_pkt` (ดีสุด) → `serial*4+sip` (กัน packet หาย) → `seq` → `device_ms`

ผลคือ `--interp linear` ที่ 60 fps ได้ระยะถึง sample จริงเฉลี่ย **1.4 ms** (สูงสุด ~8 ms)
เทียบครึ่งเฟรม = 8.3 ms → อยู่ในเกณฑ์ดี

### สิ่งที่รายงานเพิ่มเพื่อ QA

- `coverage %` + `max gap` (เฟรมว่างติดกัน最长) — รู้ทันทีว่าลิงก์หลุดช่วงไหน
- `ndist_ms` ต่อเฟรม (ระยะถึง sample จริงที่ใกล้สุด) เก็บไว้ในไฟล์ fps CSV
- `resample_60fps.json` เก็บ basis ที่ใช้, fit RMS, measured Hz, coverage

### หมายเหตุสำหรับ iPhone

- วิดีโอ 60 fps = 16.667 ms/เฟรม → ในที่แสงน้อย iPhone อาจ **drop frame** ได้ ทำให้กริดเลื่อน
  ควรมี `--sync-flash` และเช็คจำนวน flash ในวิดีโอ
- `--sync-flash` กระพริบ LED 3 ครั้งก่อนเริ่ม → ใช้เป็นจุดอ้างอิงเดียวกับ frame แรกของวิดีโอ

**ข้อสังเกตสำคัญ:** อัตราจริงไม่ใช่ 200.0 Hz เป๊ะ (199.9–201.1) — oscillator ของเครื่องคลาดเคลื่อน
จึงต้องใช้คาบจาก fit ไม่ใช่ค่าคงที่ 200 ในหัวเว็บ (ค่านั้นเป็นแค่ตัวแสดงผล)

### ไฟล์ที่ได้

```
active/data/recordings/<YYYYmmdd-HHMMSS>/
    meta.json              fps, ช่วงเวลา wall clock, units, LR, battery, ranges
    unit_1_raw.csv         ทุก sample: seq, sample_in_packet, device_ms, host_ms, acc, gyro, quat
    unit_2_raw.csv
    unit_1_30fps.csv       1 แถว/เฟรม: frame, t_rel_s, host_ms, device_ms, src_seq, ...
    unit_2_30fps.csv
    resample_30fps.json    coverage ต่อเครื่อง
```

- กริดเป็น **union** ไม่ใช่ intersection: ถ้าเครื่องหนึ่งตายกลางทาง เครื่องที่เหลือยังได้วิดีโอเต็มความยาว
  ส่วนเครื่องที่ขาดจะกลายเป็นเฟรมว่าง (NaN) + เตือนว่า coverage < 90%
- เครื่องที่ได้ sample < 10 จะถูกคัดออกพร้อมข้อความ (ไม่ทำให้กริดพัง)
- `--resample-only <session>` = สร้างกริดใหม่จาก raw เดิมด้วย fps อื่น ไม่ต้องต่อเครื่องใหม่

### sync กับวิดีโอ iPhone (แผนต่อไป)

- `--sync-flash` → กระพริบ LED ทั้งสองเครื่อง 3 ครั้งก่อนเริ่มบันทึก → เห็นในวิดีโอ ใช้เป็นจุดตัด sync
- `meta.json` มี `wall_clock_start/end` ของ host → ใช้จับคู่กับเวลาเริ่มอัดวิดีโอ
- การกดถ่ายจาก iPhone ยังไม่ได้ทำ (แผนต่อไป) — ตอนนี้ต้องเริ่มทั้งสองฝั่งด้วยมือ

### ข้อจำกัดที่รู้อยู่

- มีทั้ง `--interp linear` (default) และ `nearest`; `--tolerance 0.5` เฟรม
  → ที่ 120 fps ขึ้นไปกับลิงก์ที่หลุด packet จะเริ่มมีเฟรมว่าง
- ยังไม่มี sub-frame interpolation / ไม่มี hardware time-sync ระหว่างสองเครื่อง
- `device_ms` ของ frame v2 (type 40) เป็นตัวนับ ไม่ใช่ epoch — ไฟล์นี้ตั้งสมมติฐาน v3


---

## 10. ต่อกล้องมือถือ (iPhone 13) เข้ากับ Mac

### สถานะ: **ได้** — iPhone ถูกมองเป็นกล้องแล้ว แต่ได้ **30 fps**

```
$ system_profiler SPCameraDataType
    L {II} S Camera:   Model ID: iPhone14,5     ← iPhone 13 (Continuity Camera)
    FaceTime HD Camera                         ← กล้องในตัวเครื่อง

$ AVFoundation เผย format ของ iPhone
    1920x1080@1-60 , 1920x1440@1-60 , 1280x720@1-60 , 640x480@1-60
```

### ✅ แก้ได้แล้ว: 1080p60 ทำได้ — อยู่ที่ "ลำดับการเรียก"

รอบแรกผมสรุปผิดว่า Continuity Camera ถูกจำกัดที่ 30 fps เพราะสั่ง format **ก่อน** `startRunning()`
ลองใหม่แบบ sweep ทุก combination พบว่า **ลำดับการเรียกคือทั้งหมด**:

| การเรียก | ผลที่ได้ |
|---|---|
| `setActiveFormat` + frame durations **ก่อน** `startRunning()` | **30.0 fps** (median 33.33 ms) |
| `setActiveFormat` + frame durations **หลัง** `startRunning()` | **60.0–60.5 fps** (median 16.66 ms) — ซ้ำ 3 รอบ ได้ 60 หมด |

ทดสอบซ้ำแบบแยกตัวแปร:

| config | ผล |
|---|---|
| 1080p60 หลัง start (run 1/2/3) | 60.5 / 60.5 / 60.0 fps |
| 1080p60 หลัง start + `AlwaysDiscardsLateVideoFrames=True` | 60.5 fps (ไม่มีผล) |
| 1080p60 หลัง start แต่ **วัดทันที** (settle 0) | 46.0 fps → ต้องรอ ~0.5 วิ ให้ renegotiate |
| 720p60 หลัง start | 60.5 fps |
| 480p60 หลัง start | 24.8 fps (ทำไม่ได้) |
| 1080p หลัง start แต่ขอ 30 fps | ดันได้ 60 fps อยู่ดี (format เป็นตัวกำหนด) |

สคริปต์ `active/camera.py` จึง:
- **ไม่ตั้ง session preset** แล้วสั่ง `setActiveFormat` + `setActiveVideoMin/MaxFrameDuration` **หลัง** `startRunning()`
  แล้วรอ `FORMAT_SETTLE_SEC = 0.5` ก่อนเชื่อค่าที่วัดได้
- ต้องจำกัด **ความสูง** ของ format ด้วย ไม่งั้น 1920x1440@60 จะชนะการเลือก (พิกเซลมากกว่า 33% โดยไม่ได้อะไร)

### ⚠️ กับดักที่ 2: การสแกน BLE ทำ 60 fps ตกเหลือ ~32

วัดจริง: ระหว่างที่โปรเซสอื่นสแกน BLE อยู่ (`BleakScanner.discover` วนซ้ำ)

```
camera.py เดี่ยว ๆ                     : 59.8–60.5 fps
camera.py + BLE scan (อีกโปรเซส)      : 32.3–33.2 fps   ← ตกครึ่ง
```

Continuity Camera ใช้วิทยุเดียวกับ BLE → พอสแกนถี่ ๆ เฟรมร่วง
dashboard จึง **ลดการสแกนอัตโนมัติเมื่อกล้องสตรีมอยู่**: หน้าต่างสแกน 5 วิ (จาก 20) และเว้น 15 วิ (จาก 4)
ผลคือได้ **60.3 fps ในหน้าเว็บจริง** เมื่อไม่มีเครื่องเซนเซอร์ขาด

### CPU (วัดจริง, preview 960 px @ 30 fps encode)

| capture | fps | CPU (1 core) |
|---|---|---|
| 1920x1080 | 60.3 | **85%** |
| 1280x720 | 60.4 | **50%** |

→ อยากได้ภาพ full HD 60 ใช้ `--camera-capture-width 1920` (default)
อยากประหยัด CPU ใช้ `--camera-capture-width 1280 --camera-capture-height 720` (ยังได้ 60 fps)

### สรุปทางเลือกสำหรับงาน IMU + CV

| ทาง | fps | ต้องทำอะไร | sync |
|---|---|---|---|
| **A. Continuity Camera เข้า Mac** ✅ | **60 (1080p)** | ทำแล้วใน `active/camera.py` | ดีที่สุด: กระบวนการเดียว ใช้ `t0` เดียวกัน ไม่ต้อง flash |
| **B. อัดในเครื่อง iPhone** (Camera app 1080p60/4K60) | 60 | ไม่ต้องเขียนโค้ด | `record_session.py --sync-flash` + `wall_clock_start` |
| C. แอป iOS ของตัวเอง (AVCaptureSession) | 60 | เขียนแอป + Xcode | PTS ต่อเฟรมจากมือถือ |
| D. iPhone ต่อสาย USB แล้วลอง Continuity ใหม่ | ? | เสียบสายแล้ววัดซ้ำ | ยังไม่ทดสอบ |

**สรุปใหม่:** 60 fps จาก iPhone เข้า Mac **ทำได้แล้ว** (1080p60) จึงเหลือทางเดียวที่ควรใช้คือ
Continuity Camera + AVFoundation เพราะได้ทั้ง 60 fps และนาฬิกาเดียวกันกับ IMU

### สิทธิ์ที่ต้องอนุญาต (macOS TCC)

กล้องถูกบล็อกตอนแรก: `OpenCV: not authorized to capture video (status 0)`
แอปที่ต้องอนุญาตคือ **Ghostty** (ตัว terminal ที่รัน python)
→ System Settings › Privacy & Security › Camera › เปิด Ghostty

### dependency ที่เพิ่ม

```
pyobjc-framework-AVFoundation   # อ่าน/ตั้ง format กล้อง, ดึง PTS ต่อเฟรม
```
(ติดตั้งใน `.venv` แล้ว; `opencv-python` อย่างเดียวเลือก format ไม่ได้)


### 10.1 แสดงกล้องสดในเว็บ (ทำแล้ว)

`active/live_dashboard.py` เปิดกล้องเป็น preview ในหน้าเดียวกันกับค่าเซนเซอร์

| endpoint | ใช้ทำอะไร |
|---|---|
| `/stream.mjpg` | MJPEG (`multipart/x-mixed-replace`) — `<img src="/stream.mjpg">` แสดงได้เลย |
| `/frame.jpg` | snapshot เดี่ยว (ไว้ debug) |
| `/camera` | JSON: index, ok, error, native width/height, preview width, fps ที่วัดได้, frames |

```bash
.venv/bin/python active/live_dashboard.py                  # กล้อง index 0 + เซนเซอร์ 2 เครื่อง
.venv/bin/python active/live_dashboard.py --camera 1        # เปลี่ยนกล้อง
.venv/bin/python active/live_dashboard.py --camera-width 640 --camera-quality 60   # ลด CPU
.venv/bin/python active/live_dashboard.py --no-camera
```

- encode JPEG ครั้งเดียวในเธรดกล้อง → หลาย browser ดูพร้อมกันต้นทุนเท่าเดิม
- วัดจริง: capture **1280x720** (AVFoundation backend ใน `active/camera.py`), preview 960 px,
  **~30 fps**, ~40 KB/เฟรม, CPU ~45% ของ 1 core
- หน้าเว็บ **retry เอง** ถ้า stream หลุด (onerror → ต่อใหม่ทุก 2 วิ, watchdog ถ้า frame ไม่ขยับ 3 วิ)
- หน้าเว็บมีปุ่ม **"match sensor rate to camera"** → ตั้ง nominal Hz ตาม fps กล้องที่วัดได้
  (ตอบโจทย์ "เก็บ Hz ให้เท่า fps กล้อง" ที่ระดับ UI; ตัว resample จริงอยู่ที่ `record_session.py`)
- ถ้ายังไม่เปิดสิทธิ์กล้อง จะขึ้น 503 + ข้อความบอกสาเหตุบนการ์ด


### 10.2 เปลี่ยน backend กล้องเป็น AVFoundation (`active/camera.py`)

`cv2.VideoCapture(index)` ใช้ไม่ได้จริงกับงานนี้:

| ปัญหา | อาการที่เจอ |
|---|---|
| index ไม่ตรงกับลำดับอุปกรณ์ของ AVFoundation | cv2 index 0 = iPhone แต่ AVFoundation เรียง FaceTime มาก่อน |
| เลือก format ไม่ได้ | iPhone ถูกเปิดที่ 1920x1080 เสมอ แม้ preview แค่ 960 px |
| ไม่รู้ว่าได้กล้องตัวไหน | พอเสียบสาย iPhone หายจาก list แล้ว index 0 กลายเป็น FaceTime โดยไม่แจ้ง |

`active/camera.py` แก้ด้วย AVFoundation ตรงๆ:

- เลือกอุปกรณ์จาก **uniqueID** ที่ผู้ใช้เลือกเองในหน้าเว็บ (ปุ่ม Scan → dropdown → เชื่อมต่อ,
  หรือ `--camera-uid`); ชื่อเครื่องแสดงให้เลือก แต่ไม่ใช้ตัดสินใจ
  — ถ้าไม่เลือกอะไรเลย กล้องจะ idle ไม่เปิด session (กันบันทึกผิดเครื่อง)
  `--camera-name iPhone` (match `iPhone14,5`) ยังมีไว้สำหรับสคริปต์
- **ไม่มีอะไรเปิดเองตอนสตาร์ท**: `--camera-uid` แค่ปักหมุด ต้องกดเชื่อมต่อ (หรือเพิ่ม
  `--camera-autoconnect`) และปุ่มตัดการเชื่อมต่อปิด session ได้โดยไม่ลืมเครื่องที่เลือก
- "Scan" ไม่ใช่การยิง BLE หา iPhone รอบ ๆ (macOS ไม่ให้แอปทำ): มันอ่านรายการ
  Continuity Camera ที่ OS ยอมเปิดให้ ณ ตอนนั้น การเลือกจึงเป็นของผู้ใช้ ไม่ใช่ heuristic
- เลือก format ตาม `--camera-capture-width` (default 1280) — **ต้องสั่ง `setActiveFormat` หลัง `startRunning()`**
  ถ้าสั่งก่อนหน้าจะถูก preset ทับ กลับไป 1920x1080 (นี่คือบั๊กที่เจอและแก้แล้ว)
- เก็บ **PTS ของทุกเฟรม** (`last_pts`) ไว้ใช้ตอน align กับ IMU ในอนาคต
- **watchdog**: ไม่มีเฟรม 3 วิ → ปิด session แล้วเปิดใหม่เอง (`reopens` ใน `/camera`)
- `addInput:`/`addOutput:` คืน void — ต้องเช็ค `canAddInput:`/`canAddOutput:` ก่อน ไม่งั้นจะเข้าใจผิดว่าล้มเหลว
