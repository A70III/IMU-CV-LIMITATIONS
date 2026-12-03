# docs — โน้ตของงานนี้

โน้ตที่เราจดเอง (ไม่ใช่ docs ที่ generate มาจาก upstream — อันนั้นอยู่ที่ `legacy/docs/`)

| ไฟล์ | เนื้อหา |
|---|---|
| [CALIBRATION.md](CALIBRATION.md) | **ฉบับคนใช้งาน**: calibrate 4 ขั้นทำยังไง, สี่กับดักของ quaternion แบบเทียบให้เห็น, yaw drift คืออะไร, ตัวเลขบน dashboard อ่านว่าอย่างไร, ตาราง "อาการ → สาเหตุ → ทำอะไร" |
| [ACTIVE.md](ACTIVE.md) | **ภาพรวมของ `active/` ทั้งหมด**: แต่ละไฟล์ทำอะไร, data flow ของ dashboard, รันไทม์/task/endpoint, และหลักการของ **มุมระหว่างสองเครื่อง** (กับดัก 3 ข้อของ quaternion, yaw drift + การชดเชย, tare, เครื่องหมาย, ข้อจำกัด) |
| [ORPHE_TWO_UNITS.md](ORPHE_TWO_UNITS.md) | ORPHE CORE 2 เครื่อง: mapping address/LR, อาการสแกนพลาด, service UUID ไม่ตรง, วิธีใช้ `active/connect_two_devices.py` |
| [recording/README.md](recording/README.md) | การบันทึก session: แต่ละไฟล์คืออะไร, 3 นาฬิกา (`t_ms`/`host_ms`/`pts_s`), ซิงก์วิดีโอกับ IMU, ตัวเลขที่ต้องดูหลังอัด |
| [recording/CSV_COLUMNS.md](recording/CSV_COLUMNS.md) | รายละเอียดทุกคอลัมน์ของทุกไฟล์ที่อัด (หน่วย, สูตร, ที่มา) + โค้ด pandas ที่ใช้ซิงก์ |

## แนวทางจด

- วัดค่าจริงแล้วจดเป็นตัวเลข (rssi, timeout, จำนวนรอบที่สำเร็จ) ไม่ใช่คำอธิบายลอยๆ
- แยกให้ชัดว่า **อะไรคือบั๊กของโค้ด** กับ **อะไรคือพฤติกรรมของฮาร์ดแวร์**
- เรื่องที่ยังไม่ตัดสินใจ → ใส่ในหัวข้อ TODO ท้ายไฟล์ อย่าเดาแล้วเขียนเป็นข้อสรุป
