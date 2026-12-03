# `active/` — สถาปัตยกรรม และหลักการของ "มุมระหว่างสองเครื่อง"

> อ่านเวอร์ชันภาษาไทยแบบไม่ต้องเป็นวิศวกร: **[CALIBRATION.md](CALIBRATION.md)**
> (calibrate ทำยังไง, ตัวเลขอ่านว่าอย่างไร, อาการ → สาเหตุ → วิธีแก้)
> ไฟล์นี้คือรายละเอียดเชิงวิศวกรรมของเรื่องเดียวกัน

เอกสารนี้อธิบาย **ทุกไฟล์ใน `active/` ทำงานยังไง** และ **ตัวเลข relative angle บน
dashboard คิดจากอะไร** ตัวเลขทุกตัวที่อ้างถึงในไฟล์นี้วัดจากของจริง (2 units, ~200 Hz,
7 takes ใน `active/data/recordings`, เครื่อง macOS + iPhone 13 Continuity Camera)

---

## 1. ภาพรวม

```
                    ┌────────────────────── BLE ──────────────────────┐
   ORPHE unit_1 ────┤ acc / gyro / quat  (v3: 4 samples ต่อ packet)     │
   (LR=3, distal)   │                                                  │
   ORPHE unit_2 ────┤                                                  │
   (LR=2, proximal) │                                                  │
                    └──────────────────────┬───────────────────────────┘
                                           │ bleak (CoreBluetooth)
┌──────────────────────────────────────────▼────────────────────────────────┐
│ live_dashboard.py  (โปรเซสเดียว)                                          │
│                                                                           │
│  asyncio loop            sensor_bus            Store (thread-safe)        │
│  ├─ Hub.run()        ──► fan(address,kind) ──► snapshot() ──► SSE 33 Hz   │
│  ├─ sample_rate_task   (แจก callback)         RelativeState (10 Hz)       │
│  ├─ rssi_task                                                     │       │
│  ├─ device_info_task                                              │       │
│  ├─ record_task ─────► recorder.SessionRecorder (CSV + MP4)       │       │
│  └─ relative_task ───► angles.py (มุมระหว่างสองเครื่อง)            │       │
│                                                                   │       │
│  HTTP threads (ThreadingHTTPServer) ──────────────────────────────┘       │
│  ├─ / /notes /columns   หน้าเว็บ (อ่านไฟล์ทุก request)                    │
│  ├─ /events             SSE snapshot                                      │
│  ├─ /frame.jpg /stream.mjpg   ภาพจากกล้อง                                │
│  └─ /camera* /relative* /record* /reconnect   คำสั่ง                      │
│                                                                           │
│  camera thread (AVFoundation) ──► JPEG preview + H.264 recorder           │
└───────────────────────────────────────────────────────────────────────────┘
```

**ทำไมต้องแยก thread/task:** callback ของ `orphe_core` เป็น sync และถูกเรียกที่
~200 Hz ต่อเครื่อง จึงห้ามวาด/ฟอร์แมตอะไรในนั้น — sink ทั้งหมดแค่เขียนลง dict ใต้ lock
ส่วนงานเบา ๆ (คำนวณ, push, encode) อยู่ใน task/thread ของตัวเอง

**ทำไมมี `sensor_bus`:** `orphe_core.Orphe` เก็บได้แค่ callback เดียวต่อชนิดข้อมูล
ถ้า dashboard กับ recorder ลงทะเบียนทับกันเอง ฝั่งหนึ่งจะเงียบไปเลย — bus จึงเป็นตัวกลาง
ที่คีย์ด้วย **address** (ไม่ใช่ instance) เพื่อให้ reconnect แล้วยังส่งต่อเข้า take เดิมได้

---

## 2. ไฟล์ละตัว

| ไฟล์ | บทบาท | รันตรง ๆ ได้ |
|---|---|---|
| `live_dashboard.py` | เซิร์ฟเวอร์หลัก: BLE hub, Store, SSE, HTTP, record gate, relative | ✅ |
| `connect_two_devices.py` | registry (address → label/number/lr), discovery, connect, `--identify` | ✅ |
| `camera.py` | backend กล้อง AVFoundation: list/select, format, preview, video tap | ✅ (`--list`) |
| `recorder.py` | เขียน 1 take: CSV ราย sample, grid, raw packets, `meta.json`, MP4 | ไลบรารี |
| `record_session.py` | อัดแบบ headless (ไม่ต้องมีกล้อง) + resample กริด | ✅ |
| `sensor_bus.py` | fan-out ของ callback + hook ของ raw packet | ไลบรารี |
| `angles.py` | คณิตศาสตร์ quaternion + มุมระหว่างเครื่อง + yaw-drift correction | ไลบรารี |
| `relative_check.py` | ตรวจ mounting แบบ offline จาก take ที่อัดไว้ | ✅ |
| `calibration.py` | wizard 4 ขั้น: วัด bias / reference / axis / verify + บันทึกโปรไฟล์ | ไลบรารี |
| `paths.py` | ที่อยู่ของทุกอย่าง (ทางเดียวที่รู้ชื่อโฟลเดอร์) | ไลบรารี |
| `web/dashboard.html` | หน้าเว็บ (อ่านใหม่ทุก request → แก้แล้ว reload ได้) | — |
| `web/notes.html` | `/notes` ข้อจำกัด/flag/endpoint (ภาษาไทย) | — |
| `web/calibrate.html` | `/calibrate` หน้า wizard สำหรับเก็บค่าคาลิเบรต | — |
| `tests/test_angles.py` | quaternion: field order, เครื่องหมาย, แกน, yaw correction (20 tests) | ✅ |
| `tests/test_relative_state.py` | state machine สด: tare, drift, reconnect, ทิศการงอ (11 tests) | ✅ |
| `tests/test_calibration.py` | wizard: ยอมรับ/ปฏิเสธแต่ละขั้น + save/load/apply (16 tests) | ✅ |
| `data/` | runtime state (gitignored): takes + BLE cache | — |

---

## 3. รันไทม์ของ dashboard

### 3.1 BLE (`Hub`)

- **candidates** มาจาก `DEVICE_REGISTRY` ในโค้ด (source of truth) + cache
  `data/orphe_devices.json` (แค่ตัวช่วย)
- **connect**: `connect_one()` → อ่าน device information → `wire_unit()` ต่อ
  callback เข้า bus → `attach()` ของ recorder ถ้ามี take เปิดอยู่
- **backoff ต่อเครื่อง**: `2, 4, 8, 15, 30` วิ (ไม่ใช้จังหวะเดียวทั้งระบบ เพราะเครื่องหนึ่ง
  หลับอยู่อีกเครื่องไม่ควรโดนชะลอ)
- **การสแกนถูกจำกัด**: ห่างกัน ≥ `15 s` และตอนกล้องติดจะสแกนสั้น ๆ แค่ `5 s`
  **เพราะ active scan แย่งวิทยุกับ Continuity Camera** (วัดแล้ว: 60 → ~32 fps)
  และ **ห้ามสแกนเลยระหว่างเปิด take**
- **การปล่อย link** (`release_unit`): `stop_notify → disconnect → release` —
  แค่ทิ้ง object ไม่พอ CoreBluetooth ยังถือ link อยู่ แล้วเครื่องจะหยุด advertise
  (อาการ "unit_2 หายไปเลย")
- **กันเปิด link ซ้ำ**: `self.connecting` set กันปุ่ม reconnect กับ manager เปิดพร้อมกัน
  (ซึ่งเคยทำให้ sample rate เป็นสองเท่า)

### 3.2 task ที่วนอยู่

| task | คาบ | ทำอะไร |
|---|---|---|
| `sample_rate_task` | 1 s | แปลงจำนวน sample เป็น Hz ต่อเครื่อง |
| `rssi_task` | 2 s | อ่าน RSSI ของ link ที่ต่ออยู่ |
| `device_info_task` | 20 s | battery / range / LED / log (ค่าที่อธิบาย link ที่ไม่เสถียร) |
| `record_task` | 1 s | flush CSV + บังคับหยุดตาม `--max-seconds` |
| `relative_task` | 0.1 s | คำนวณมุมระหว่างเครื่อง (§4) |

### 3.3 Store → หน้าเว็บ

- `Store` เก็บค่าล่าสุดต่อเครื่อง (acc, gyro, quat, rate, rssi, …) ใต้ lock เดียว
  และมี `_version` ที่เพิ่มทุกครั้งที่ข้อมูลเปลี่ยน
- `/events` (SSE) **push เมื่อ version เปลี่ยน** และไม่ถี่กว่า `30 ms` (~33 Hz)
  → เครื่องที่หลับอยู่ไม่ทำให้ socket รก
- หน้าเว็บจางการ์ดทิ้งเมื่อไม่มีข้อมูลเกิน `1.5 s` (`STALE_SEC`) → แยก "หลับ" จาก "พัง"
- `quat` เก็บพร้อม **เวลาที่มาถึง** (`quat_t`) เพราะมุมระหว่างเครื่องต้องจับคู่ sample
  ของสองเครื่อง ถ้าข้างหนึ่งเก่า 900 ms แล้วยังเอามาคิด ตัวเลขจะดูมั่นใจแต่ผิด

### 3.4 กล้อง (`camera.py`)

- เลือกอุปกรณ์ด้วย **`uniqueID`** ที่ผู้ใช้เลือกเอง (ปุ่ม Scan → dropdown → เชื่อมต่อ)
  ไม่มีการเดาจากชื่ออีก — และ **ไม่เปิดอะไรเลยถ้ายังไม่เลือก**
  (`list_cameras()` = รายการที่ AVFoundation เห็น ณ ตอนนั้น; แอปสแกนหา iPhone เองไม่ได้)
- **การเปิดคือการตัดสินใจ ไม่ใช่ผลข้างเคียง**: `want_open` (เจตนา) แยกจาก `target_uid`
  (เครื่องไหน) — โปรเซสเริ่มต้นด้วยกล้อง**ปิด**เสมอ (`--camera-autoconnect` คือ opt-in
  สำหรับสคริปต์) และปุ่ม **ตัดการเชื่อมต่อ** ปิด session จริงแต่ **จำ uid ไว้**
  → `เชื่อมต่อ` เปิดกลับได้ในคลิกเดียวโดยไม่ต้อง Scan ใหม่
  (ระหว่างอัด take ปิดไม่ได้ — วิดีโอจะขาดกลาง take)
- สถานะใน `/camera`: `connected` = เจตนา (อนุญาตให้เปิด), `ok` = หลักฐาน (มีเฟรมจริง)
  สองอันนี้ไม่เหมือนกัน: กล้องอาจ `connected` แต่ `ok=false` ตอนกำลังเปิด/เครื่องหลับ
- **ลำดับการเรียกคือหัวใจของ 60 fps**: `startRunning()` **ก่อน** แล้วค่อย
  `setActiveFormat` + frame durations (ทำก่อนจะถูก session ทับ → 30 fps)
  หลังสลับต้องรอ ~0.5 s ให้ renegotiate
- watchdog: ไม่มีเฟรม 3 s → ปิด session เปิดใหม่; ถ้า reopen 4 ครั้งใน 5 นาที
  จะยอมแพ้และบอกให้รีสตาร์ท (AVFoundation ค้างระดับโปรเซส)
- `_nudge`: ถ้า fps ตกต่ำกว่า 80% ของเป้า จะ re-assert format (สูงสุด 3 ครั้ง/open)
  เพราะ BLE scan ทำให้กล้องตกไป 30 fps และไม่Always กลับเอง
- preview: ย่อเหลือ 960 px, JPEG q70, encode 30 Hz; **recording tap ก่อนย่อ/ก่อน gate**
  ทุกเฟรม → ไฟล์เป็น 1080p60 จริง

### 3.5 การบันทึก (gate)

**take = IMU ก่อน วิดีโอเป็นบริบท** — กล้องจึงไม่ใช่เงื่อนไขของ take อีกต่อไป
`camera_for_take(cam)` ตัดสินใจค่านี้:

| สถานะกล้อง | ผลกับเทค |
|---|---|
| ไม่มีกล้อง / `--no-camera` / ปิดอยู่ / เครื่องหลับ | **อัดได้ (sensor-only)**, ไม่มี `video/`, `meta.json → video = null`, `sensor_only = true` + warning บอกเหตุผล |
| 1920x1080 @ ≥ 75% ของเป้า | อัดพร้อมวิดีโอปกติ |
| 1920x1080 แต่ fps ต่ำกว่า 75% | **sensor-only** + warning (ไม่เขียนไฟล์ "1080p60" ที่จริงเป็น 33 fps) |
| ความละเอียดต่ำกว่า 1080p | **sensor-only** + warning |

ยัง **ปฏิเสธ** เฉพาะกรณีที่ข้อมูลจะไร้ความหมายจริง ๆ:

| เงื่อนไข | เหตุผล |
|---|---|
| ยังไม่มี device information ของเครื่องไหนเลย | ไม่รู้ว่า sample มาจากเครื่องไหน |
| อัดอยู่แล้ว | เทคซ้อนเทค |

ระหว่างเปิด take: **ห้ามสแกน BLE**, flush ทุก 1 วิ, LED กระพริบ 3 ครั้งเป็น marker
(warning ทุกตัวขึ้นบนแถบแดงใต้ topbar และถูกบันทึกใน `meta.json → warning`)

### 3.6 การ calibrate (`/calibrate`)

หน้า wizard 4 ขั้น เพราะค่าที่ต้องใช้จริง 3 อย่าง **วัดพร้อมกันไม่ได้** — เดิมเก็บจาก
การคลิกครั้งเดียว (เฉลี่ย 1 วิ) ซึ่งเป็นเหตุผลที่ "calibrate แล้วเพี้ยน"

| ขั้น | ท่า | ได้อะไร | เงื่อนไขผ่าน |
|---|---|---|---|
| `bias` | วางราบบนโต๊ะ นิ่ง **45 วิ** | gyro bias 3 แกน + noise ต่อเครื่อง | เวลา ≥ 20 วิ, `\|mean gyro\|` < 5 °/s, std < 0.6 °/s, `\|acc\|` 0.9–1.1 g |
| `reference` | สวมแล้วเหยียดตรง นิ่ง **5 วิ** | ท่า 0° (tare) + spread | เวลา ≥ 3 วิ, ท่ากระจาย < 1.5° |
| `axis` | กวาดขึ้น ~90° ×3 | แกนข้อต่อ + scatter + ทิศ + | กวาด ≥ 60°, ตัวอย่าง ≥ 12 จุด, scatter < 5° |
| `verify` | กลับท่าเหยียดตรง นิ่ง **3 วิ** | return error + drift ที่เหลือ | ต้องกลับมา < 3° (รายงานเป็น pass/fail) |

- ขั้น `axis`/`verify` ต้องมี `reference` ก่อน (เซิร์ฟเวอร์บังคับ)
- เก็บได้เฉพาะตอน **สองเครื่องสด** (`calibration_inputs()` คืน `None` ถ้าไม่มี)
- ขั้นที่อิงเวลา (bias/reference/verify) **หยุดเองเมื่อครบเป้า** แล้วตรวจเงื่อนไข;
  `axis` เป็นการกดหยุดเอง (ขึ้นกับว่ากวาดจบเมื่อไร)
- บันทึกลง `active/data/calibration/<profile>.json` (gitignored) — โครงสร้าง:

```json
{ "format": 1, "profile": "elbow-left", "saved": "…",
  "units": {"proximal": 2, "distal": 1},
  "bias": {...}, "reference": {...}, "axis": {...},
  "apply": {"bias_dps": {"2": -0.3541, "1": 0.0912},
            "reference_rel": [w,x,y,z], "psi": {"2": 0.0, "1": 0.0},
            "axis": [x,y,z]},
  "raw": {...} }
```

**apply** (`/calib/apply`) = คืนของ 3 อย่างเข้า `RelativeState`:
1. `_bias` = ค่าที่วัดได้ + **`_bias_locked = True`** → ตัวประมาณสด (median 30 วิ) หยุดทับ
2. `_psi` = ค่า ณ ตอนวัด → frame ต่อเนื่อง (reference กับ pose ปัจจุบันอยู่กรอบเดียวกัน)
3. `_tare_rel` = ท่า 0° ที่วัดไว้ และ `_axis` = แกนที่ fit ได้ → **`signed` ใช้ได้ทันที**
   ไม่ต้องกวาดใหม่เพื่อหาแกน

**ใช้ซ้ำได้แค่ไหน:** `gyro bias` เป็นสมบัติของตัวเครื่อง → ใช้ซ้ำได้ ·
`axis` + `reference` ผูกกับการติดตั้ง → ถอด/ติดใหม่ต้องวัดขั้น 2–4 ใหม่

### 3.7 HTTP

| path | คืนอะไร |
|---|---|
| `/`, `/notes`, `/columns` | หน้าเว็บ (อ่านจาก `web/` ทุก request) |
| `/events` | SSE snapshot (sensors + record + relative) |
| `/snapshot`, `/config`, `/camera` | JSON debug |
| `/frame.jpg`, `/stream.mjpg` | JPEG ล่าสุด / MJPEG |
| `/camera/devices`, `/camera/select?uid=` | Scan / ปักหมุดกล้อง **และเปิด** |
| `/camera/connect`, `/camera/disconnect` | เปิดกล้องที่ปักหมุดไว้ / ปิด session โดยยังจำเครื่อง |
| `/relative`, `/relative/tare`, `/relative/reset` | มุมระหว่างเครื่อง (§4) |
| `/reconnect?target=unit_1\|unit_2\|camera\|all` | ต่อใหม่ |
| `/record/start`, `/record/stop`, `/record/status` | take |
| `/calibrate` | หน้า wizard เก็บค่าคาลิเบรต |
| `/calib/state`, `/calib/start?step=`, `/calib/stop`, `/calib/reset` | ขับเคลื่อน wizard |
| `/calib/save?profile=`, `/calib/apply?profile=`, `/calib/list` | เก็บ/ใช้โปรไฟล์ |

---

## 4. มุมระหว่างสองเครื่อง — หลักการ

### 4.1 นิยาม

```
        ข้อพับ (elbow / knee)
unit_2 │ ← proximal (ต้นแขน/ต้นขา)     unit_1 ← distal (ปลายแขน/ปลายขา)
 [ในสุด]  ──────── ข้อ ────────  [นอกสุด]
```

`angles.relative(a, b) = conj(a) ⊗ b` = การหมุนที่พากรอบ a ไปกรอบ b
⇒ `relative(q_prox, q_dist)` คือ **การหมุนข้ามข้อต่อ** และมีหน่วยเป็นกรอบของ proximal

### 4.2 กับดัก 3 ข้อของข้อมูลดิบ (วัดจาก take จริงทั้ง 14 ไฟล์)

| # | กับดัก | อาการถ้าไม่แก้ | ที่แก้ |
|---|---|---|---|
| 1 | **ลำดับ field ของ quaternion** ไม่ใช่ (w,x,y,z) อย่างที่ `orphe_core` อ่าน | gravity ที่คำนวณจาก quat กับที่วัดจาก acc ต่างกัน **55–78°** | `QUAT_FIELD_ORDER = (qx, qz, qw, qy)` → เหลือ **1.3–3.2°** (p90 ≤ 10) |
| 2 | **สเกล**: \|q\| = **0.49997** ทุกไฟล์ (device เป็น q15 @16384 แต่ `orphe_core` หาร 32768) | "ห่างกัน 90°" อ่านเป็น **159.6°** และยังดูสมเหตุสมผล | `quat_from_csv()` normalize ทุกครั้ง — ห้ามเอา quat ดิบเข้า `acos()` |
| 3 | **มุมไม่มีเครื่องหมาย**: `2·acos|w|` | งอขึ้น 90° กับงอลง 90° ให้ค่าเท่ากันเป๊ะ | `signed_angle(q, axis)` ใช้ส่วน vector proj ลงแกนข้อ |

ทั้งสามข้อนี้ **ไม่ error ไม่ crash** — ตัวเลขยังดูปกติ จึงต้องมี
`relative_check.py` (CONVENTION section) และช่อง `quat↔acc` บนหน้าเว็บเป็นตัวเฝ้า

### 4.3 pipeline ที่ใช้จริง (ทั้ง offline และ live ใช้ `angles.py` ตัวเดียวกัน)

```
① จับคู่ sample ตาม host time (ไม่ใช่ row index)
      ↓  units stream คนละอัตราจริง (200 Hz vs 48–192 Hz)
      ↓  gap median 6.4 ms, ~70–80% ของ sample มีคู่ภายใน 10 ms
② ชดเชย yaw drift ของแต่ละเครื่อง (gyro bias)
      ↓  rel_true = Rz(-ψp) · rel_meas · Rz(+ψd)
③ tare (ถ้าผู้ใช้กด): ref = ค่าเฉลี่ย 1 วิล่าสุด → pose Δ = 0
      ↓  ปฏิเสธถ้า window กระจาย > 2° (ยังขยับอยู่)
④ change = rel(t) ⊗ conj(ref)
      ↓  pose Δ      = q_angle(change)          ← ตัวเลขใหญ่
      ↓  axis        = q_axis(change)           ← ใช้ได้เมื่อมุม > 2°
⑤ fit แกนข้อจาก *การขยับ* ที่ผ่านมา (หน้าต่าง 20 วิ, ต้องกวาด ≥ 15°)
      ↓  signed = 2·atan2(u·â, w)                ← มีเครื่องหมาย = งอขึ้น/ลง
      ↓  scatter = การกระจายของแกนราย sample     ← คุณภาพการติดตั้ง
⑥ cross-check ด้วย gravity: tilt_meas = angle(acc_p, acc_d)   ← ไม่มี yaw จึงไม่ drift
```

### 4.4 สูตร

```python
q_rel   = conj(q_prox) ⊗ q_dist                     # ข้ามข้อ (กรอบ proximal)
rel     = undo_yaw_drift(q_rel, psi_p, psi_d)       # §4.5
change  = rel ⊗ conj(ref)                           # เทียบจุดอ้างอิง (tare)
pose_d  = 2·acos(|w_change|)                        # 0…180°, ไม่มีทิศ
axis    = (x,y,z)_change / sin(pose_d/2)             # None เมื่อ ~0°
signed  = 2·atan2(u·â, w)   โดย â = แกนข้อที่ fit ได้
tilt    = acos(ĝ_p · ĝ_d)   โดย ĝ = acc ที่ normalize แล้ว
```

**ทำไมต้องมีทั้ง `pose Δ` และ `signed`:** `pose Δ` บอกว่า "ท่าเปลี่ยนไปเท่าไร"
(รวมการขยับทุกแบบ) ส่วน `signed` บอกว่า "งอรอบแกนข้อไปเท่าไร และทางไหน"
ถ้า `pose Δ` ขึ้นแต่ `signed` ~0 = ขยับแบบอื่น (ยก/บิด/ติดใหม่) ไม่ใช่การงอ

### 4.5 Yaw drift — ตัวรบกวนที่ใหญ่ที่สุด

fusion ของ ORPHE เป็น 6 แกน (acc + gyro, ไม่มี magnetometer) ⇒ **yaw ไม่มีอะไรมายึด**
gyro bias จึงถูก integrate เข้า heading ตรง ๆ:

| | วัดได้ |
|---|---|
| unit_1 bias (ตามแกนดิ่ง) | **+0.09 °/s** |
| unit_2 bias | **−0.35 °/s** |
| relative drift | **~0.45 °/s** = 27°/นาที |
| หลังชดเชย (วัดบนโต๊ะ 45 วิ, estimator รุ่นแรก) | **0.08 °/s** — รุ่นปัจจุบันเกณฑ์ bias เข้มกว่าเดิม |

การชดเชย (ใน `RelativeState.update`):
1. ประมาณ bias ต่อเครื่อง = **median** ของ `gyro · ĝ` (องค์ประกอบรอบแกนดิ่ง)
   จาก sample ที่ **`|gyro| < 2 °/s`** ในหน้าต่าง 30 วิ (แยกหน้าต่างต่อเครื่อง)
2. `ψ_i = ∫ bias_i dt` สะสมไปเรื่อย ๆ
3. `rel_true = Q(up, −ψp) ⊗ rel_meas ⊗ Q(up, +ψd)` — เป็นการหมุน **ฝั่ง world**
   ทั้งสองข้าง ไม่ใช่รอบ z ของตัวเครื่อง

**เกณฑ์ `2 °/s` สำคัญมาก**: เคยใช้ `8 °/s` แล้วปรากฏว่า **การกวาดข้อต่อช้า ๆ
ถูกดูดไปเป็น bias** → พอวกกลับจุดตั้งศูนย์ตัวเลขเพี้ยน ~40° (มี regression test
`test_the_old_loose_gate_would_have_corrupted_the_bias` คุมไว้)

**ผลที่ตามมา:** tare มีอายุ ~10 วินาที (แถบขึ้น "ควรตั้งศูนย์ใหม่" เป็นสีแดง)
และการ **reconnect จะล้างจุดอ้างอิงทิ้ง** เพราะ fusion เริ่ม heading ใหม่

### 4.6 ข้อจำกัดที่ยังเหลือ (ไม่ปิดบัง)

| เรื่อง | ผล |
|---|---|
| **ทิศ + ของ `signed`** ถูกกำหนดจากการขยับครั้งแรกหลัง tare | ถ้าอยากได้ "+ = งอขึ้น" ต้องกวาดขึ้นก่อนหนึ่งครั้ง |
| **ท่าเฉย ๆ ไม่มีแกน** | `signed`/`scatter` จะว่างจนกว่าจะกวาด ≥ 15° (คณิตศาสตร์ ไม่ใช่บั๊ก) |
| **ใกล้ 0°** แกนไม่นิยาม (`u→0`) | ค่าแกนจะกระพริบ แต่ `pose Δ` ยังใช้ได้ |
| **ใกล้ 180°** `w→0` | แยก +180 กับ −180 ไม่ออก → รายงานเป็น `AMBIGUOUS` |
| **บิดรอบแกนกระดูกที่ชี้ดิ่ง** | gravity มองไม่เห็น (เหลือแต่ quaternion) → ต้องถือให้กระดูกไม่อยู่ในแนวดิ่ง |
| drift ที่เหลือ ~0.08 °/s | ใช้ได้เป็นนาทีถ้ายอมรับ ~5° |
| `LR` (2/3) ยังไม่รู้ความหมาย | เครื่องหมายซ้าย/ขวายังไม่ถูกกำหนด (`role: None` ใน registry) |

### 4.7 วิธีตรวจ

```bash
# offline: ตรวจ convention + noise + แกน + เครื่องหมาย จาก take
.venv/bin/python active/relative_check.py                    # take ล่าสุด
.venv/bin/python active/relative_check.py <take> --ref 12.5  # กำหนดท่า reference เอง
.venv/bin/python active/relative_check.py <take> --json

# live: ดูค่าดิบ
curl -s localhost:8765/relative | python3 -m json.tool
```

ค่าที่ควรดูใน `/relative`:

| key | ความหมาย |
|---|---|
| `convention` | ส่วนต่าง quat↔acc (ปกติ < 5°; > 20° = mapping ผิด) |
| `gravity` | มุมระหว่าง gravity ของสองเครื่อง (drift-free) |
| `offset` | pose Δ (เปลี่ยนไปเท่าไรจากจุดอ้างอิง) |
| `signed` / `state` | การงอรอบแกนข้อ + ทิศ (`STRAIGHT` / `FLEXED +` / `FLEXED -` / `AMBIGUOUS`) |
| `axis` / `axis_source` | แกนข้อ (`movement` = fit จาการขยับ, `offset` = แกนของ pose Δ เอง) |
| `scatter` | การกระจายของแกน (1–3° ดี, > 5° = strap บิด/หลวม) |
| `bias_dps` / `psi_deg` / `quiet_samples` | สุขภาพของตัวประมาณ drift (bias **ไม่ควรเปลี่ยนตอนขยับ**) |
| `tare_invalidated` | เหตุผลที่จุดอ้างอิงถูกทำให้เสีย (เช่น reconnect) |

**bench test ที่ทำให้ตัวเลขมีความหมาย** (~10 นาที, ไม่ต้องเขียนโค้ด):
1. วางสองเครื่องราบบนโต๊ะ ทิ้งไว้ 10 นาที → CONVENTION + DRIFT
2. สวม, เหยียดตรง (อย่าให้กระดูกชี้ดิ่ง), ถือนิ่ง 5 วิ → ท่า reference
3. กวาดข้อต่อช้า ๆ 5 ครั้งถึง ~90° แล้วกลับ → AXIS / SCATTER / เครื่องหมาย

**การเก็บลงเทค (ไม่ต้องเปิดหน้า `/relative` ค้างไว้):** `relative_task()` (10 Hz)
ส่ง block เดียวกับที่หน้าเว็บอ่านให้ `recorder.RelativeSink` เขียนเป็น
`<take>/relative.csv` — เพราะใช้ `host_ms` แกนเดียวกับ IMU และ `camera_index.csv`
จึงตัดช่วงเวลาที่ต้องการได้ตรง ๆ และมี `skew_ms` / `quat_host_ms_p|d` บอกว่าสอง
sample ที่ใช้คำนวณบรรทัดนั้นห่างกันเท่าไร (การซิงก์ที่ตรวจสอบได้ ไม่ใช่สัญญาใจ)

---

## 5. ข้อมูลบนดิสก์

```
active/data/recordings/<name>_<YYYYmmdd-HHMMSS>/
    meta.json                    units, LR, battery, ranges, git rev, warnings
    sensors/unit_1_raw.csv       ทุก sample: counts + หน่วยจริง + quaternion
    sensors/unit_1_200hz.csv     ค่าที่ resample ลงกริดตาม --hz
    packets/unit_1_packets.csv   BLE payload ดิบ (hex) เพื่อ audit (`--no-hex` ตัดทิ้ง)
    video/camera.mp4             H.264 1080p60 @12 Mbit/s (~5.4 GB/ชม.)
    video/camera_index.csv       1 แถว/เฟรม: pts + host_ms → ground truth ของการซิงก์
    relative.csv                 ค่ามุมระหว่างเครื่องที่โชว์สด (offset/total/axis/bias) 10 Hz
    sync/markers.json            เวลา LED กระพริบ (เริ่ม ×3, จบ ×1) ใช้ตรวจ clock fit
```

**3 นาฬิกาในทุกแถว** (รายละเอียดที่ `docs/recording/`):
`t_ms` = device time ที่สร้างใหม่ · `device_ms` = ค่าที่ `orphe_core` ให้ (ไม่ monotonic,
เก็บไว้เป็น audit) · `host_ms` = `time.monotonic()` ตอนมาถึง (ตัวที่สองเครื่องใช้ร่วมกัน
จึงเป็นตัวที่ใช้ align IMU กับวิดีโอ)

---

## 6. TODO / ที่ยังไม่ตัดสินใจ

- [ ] `LR` = 2/3 หมายถึงซ้าย/ขวา หรืออะไร → เติม `role` ใน `DEVICE_REGISTRY`
- [ ] ตรวจว่า firmware มี magnetometer ไหม (ถ้ามี: yaw จะไม่ต้องพึ่ง gyro bias)
- [ ] ใช้ `step_analysis` characteristic (foot_angle / pronation / gait type ที่
      firmware คำนวณเอง) เป็น second opinion — `legacy/orphe_core.py` รองรับแล้ว
      แต่ `active/` ยังไม่เคยใช้
- [ ] `record_session.py --resample-only` ยังอ่าน schema ของ `recorder.py` ไม่ได้
      (`ax/ay/az` vs `ax_cnt/ax_g`)
- [ ] เก็บ tare reference ลง `meta.json` ถ้าจะให้ตัวเลขในไฟล์ตรงกับบนจอ
