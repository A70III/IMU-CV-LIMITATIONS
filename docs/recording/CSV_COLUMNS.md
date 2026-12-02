# CSV / file reference — recorded sessions

Every take lands in `active/data/recordings/<session-name>_<YYYYmmdd-HHMMSS>/`.
This page documents every column of every file: what it is, its unit, and where
the number comes from.

> ภาพรวมสั้น ๆ ว่าค่าไหนหมายถึงอะไร อ่านที่ [README.md](README.md)

Served at <http://127.0.0.1:8765/columns> while the dashboard runs.

```
<session>/
├── meta.json
├── sensors/unit_1_raw.csv          every sample, all value levels
├── sensors/unit_1_<hz>hz.csv       one sample per configured-hz grid slot
├── sensors/unit_2_raw.csv
├── sensors/unit_2_<hz>hz.csv
├── packets/unit_1_packets.csv      raw BLE payloads (hex) — audit only
├── packets/unit_2_packets.csv
├── video/camera.mp4                H.264 1920x1080 (default 60 fps)
├── video/camera_index.csv          one row per video frame — the sync key
└── sync/markers.json               LED flash times
```

Three time bases appear everywhere. None of them alone is enough:

| clock | column | nature |
|---|---|---|
| device | `t_ms`, `device_ms` | from the unit. `t_ms` is reconstructed (`packet_ms + 5 ms × sample_in_packet`), monotonic per take. `device_ms` is what the parser derived and is **not** monotonic — audit only. |
| host | `host_ms` | `time.monotonic()` at arrival, relative to the take's origin. **Shared by both units and by the video index** — this is the bridge. |
| video | `pts_s`, `pts_rel_s` | the camera's own presentation timestamp. Needs a fit against `host_ms` to be usable. |

---

## `sensors/unit_N_raw.csv`

One row per sample. v3 packs 4 samples per BLE packet at ~50 packets/s, so
expect ~200 rows/s (two units → ~400 rows/s).

| column | unit | meaning |
|---|---|---|
| `seq` | — | row counter, starts at 0 |
| `acc_range_g` | g | accelerometer full scale (2/4/8/16) from the device-information block |
| `gyro_range_dps` | °/s | gyroscope full scale (250/500/1000/2000) |
| `serial` | — | BLE packet counter. A jump means packets were lost; a drop means the link was re-established |
| `sample_in_packet` | — | 0–3, position inside the packet (v3) |
| `t_ms` | ms | reconstructed device time = packet timestamp + 5 ms × `sample_in_packet` |
| `device_ms` | ms | timestamp as the parser derived it. Kept as an audit trail; the deltas attached to samples 1–3 can overrun the next packet, which is why `t_ms` exists |
| `host_ms` | ms | arrival time on the host clock, relative to the take origin (same origin for every unit and the video index) |
| `ax_cnt` `ay_cnt` `az_cnt` | int16 | **raw accelerometer counts**, −32768…32767, exactly as the sensor reported |
| `gx_cnt` `gy_cnt` `gz_cnt` | int16 | raw gyroscope counts |
| `ax_g` `ay_g` `az_g` | g | physical acceleration = `cnt / 32768 × acc_range_g` |
| `gx_dps` `gy_dps` `gz_dps` | °/s | physical angular rate = `cnt / 32768 × gyro_range_dps` |
| `qw` `qx` `qy` `qz` | — | quaternion, normalised −1…1 (= `cnt / 32768`). No range scaling is involved, so the raw counts are exactly `value × 32768` and are not duplicated as columns |

### Why both counts and physical units

`cnt / 32768` is exact in binary floating point and `× range` is exact as long as
the reader keeps float64, so the two blocks carry the same information. They are
both kept because the CSV has to survive being read by something that casts to
float32 (a model input, a `numpy.float32` array): then `ax_g` loses bits but
`ax_cnt` is still lossless and the value can be reconstructed. Treat **counts as
canonical**, physical units as convenience.

Range note: if `acc_range_g` is 16, one count is 0.488 mg; if a unit is configured
at 2 g, one count is 61 µg. Reading the range column matters.

---

## `sensors/unit_N_<hz>hz.csv`

The same sample values as the raw file, but placed on a **grid of `hz` slots per
second**, where `hz` is the dashboard's `nominal` field at the moment record was
pressed. The device always streams at ~200 Hz; the grid is the only file that
really is at the configured rate, which is what makes
`expected rows = hz × seconds` meaningful (that ratio is the coverage number the
dashboard shows). Each grid slot takes the **nearest** raw sample.

| column | unit | meaning |
|---|---|---|
| `grid_index` | — | slot number, 0, 1, 2, … |
| `t_grid_ms` | ms | nominal time of this slot on the device clock |
| `ndist_ms` | ms | distance from the slot to the sample that was actually used. Small = good; approaching half a sample period (2.5 ms at 200 Hz) = the grid is outrunning the stream |
| `src_seq` | — | `seq` of the raw row this slot took; **empty** when no new sample existed (grid faster than the sensors) |
| `serial` … `qz` | — | identical to the raw file's columns of the same name |

A row with empty `src_seq` is a real "no new data" marker, not corruption.

---

## `packets/unit_N_packets.csv`

Only written while `--no-hex` is not set. One row per BLE notification
(= 4 samples). Costs ~47 MB/h per unit; the value is being able to re-parse a
take after a firmware change or a parser bug.

| column | unit | meaning |
|---|---|---|
| `host_ms` | ms | arrival time on the host clock (same origin as the raw file) |
| `len` | bytes | payload length (92 for v3) |
| `type` | — | first payload byte: 50 = v3 (200 Hz, 4 samples), 40 = v2 (50 Hz, 1 sample) |
| `serial` | — | packet counter, copied from bytes 1–2 |
| `hex` | — | the whole payload, lowercase hex |

Payload v3 layout (all big-endian): `[0]` type, `[1:3]` serial, `[3]` h, `[4]` m,
`[5]` s, `[6:8]` ms, then 4 × 21 bytes of
`quat w,x,y,z (int16) | gyro x,y,z (int16) | acc x,y,z (int16) | delta (uint8)`.

---

## `video/camera_index.csv`

**This is the file that makes IMU ↔ video alignment possible.** One row per
frame that is actually inside `camera.mp4`, in the same order.

| column | unit | meaning |
|---|---|---|
| `frame_no` | — | 0-based frame number in the video file |
| `pts_s` | s | presentation timestamp from AVFoundation (camera clock, large absolute value) |
| `pts_rel_s` | s | `pts_s − pts of frame 0`; this is 0 at the start and equals the video duration at the end |
| `host_ms` | ms | host clock at capture, relative to the take origin — compare with `host_ms` in the sensor files |
| `w` `h` | px | frame size (1920 × 1080 by default) |
| `gap_ms` | ms | time since the previous frame. ~16.7 at 60 fps; larger means frames were dropped before this one even though nothing is missing from the file |

---

## `sync/markers.json`

```json
{"hz": 200.0, "markers": [{"kind": "on", "host_ms": 1004.7, "wall": "2026-11-06T10:48:01.067+07:00"}, ...]}
```

Both units' LEDs are flashed together three times when a take starts and once
when it stops. `host_ms` is when the flash was commanded, on the same scale as
every other `host_ms`. Use it to **validate** the clock fits: find the flashes in
the video, convert them to host time with the camera fit, and compare with these
numbers. The end marker also gives you the drift over the whole take.

---

## `meta.json`

| field | meaning |
|---|---|
| `session`, `name`, `note` | folder name, the name typed in the dashboard, optional note |
| `complete` | `false` while the take is open (written again at stop) |
| `grid_hz` | the `hz` used for the `<hz>hz.csv` files |
| `hex_packets` | whether `packets/*.csv` was written |
| `max_seconds` | safety limit that was in force (0 = none) |
| `started`, `duration_s` | wall-clock start, length of the take |
| `host`, `python`, `git_rev` | reproducibility |
| `units[]` | per unit: `label`, `address`, `lr`, `battery`, `acc_range_g`, `gyro_range_dps`, `samples`, `measured_hz`, `duration_s`, `grid_rows`, `grid_expected`, `grid_coverage_pct`, `grid_clipped`, `packet_loss_events`, `packet_loss_samples`, `serial_gaps`, `reconnects` |
| `video` | `width`, `height`, `frames`, `writer_skips`, `append_failures`, `duration_s`, **`verified_duration_s`** (read back from the file — if this is 0 the file is broken even if the frame count looks fine), `measured_fps`, `bytes`, `copy_mode`, `error` |
| `markers` | same content as `sync/markers.json` |
| `columns` | the exact header lists that were used (schema of this take) |
| `error`, `warning` | anything that went wrong or was stripped down (e.g. only one unit connected) |

---

## Reading a take into a dataframe

```python
import pandas as pd

base = "active/data/recordings/<session>"
imu  = pd.read_csv(f"{base}/sensors/unit_1_raw.csv")
vid  = pd.read_csv(f"{base}/video/camera_index.csv")

# 1) IMU -> host: host_ms ≈ a * (serial*4 + sample_in_packet) + b   (least squares)
imu["x"] = imu["serial"] * 4 + imu["sample_in_packet"]

# 2) camera -> host: host_ms ≈ a * pts_rel_s + b
# 3) both sides are now on host_ms, which is the shared origin of the take
```

`ndist_ms` in the grid file and `gap_ms` in the camera index are the two
cheapest quality checks: if they grow, the take is drifting apart.

---

## Known quirks

* `device_ms` is not monotonic — do not sort by it. Sort by `seq`.
* `serial` restarts after a reconnect; a `reconnects` count > 0 in `meta.json`
  means the take has a discontinuity where that happened.
* The grid file can contain rows with an empty `src_seq`: the configured `hz` was
  faster than the stream, so no new sample existed for that slot.
* Video `pts_s` values are large absolute numbers (the camera's own clock); only
  differences are meaningful.
* If `meta.json → video.verified_duration_s` is 0 with `frames > 0`, the mp4 has
  no usable timing and a player will show 0:00 — re-record rather than trusting
  the frame count.
