# IMU-CV-LIMITATIONS

Workspace for experiments that pair ORPHE CORE IMU data with computer vision.
Two ORPHE CORE units on the bench, both driven over BLE.

## Layout

```
.
├── active/     current work — the live code
├── legacy/     the original ORPHE-CORE-visdata project, kept as reference + driver library
├── docs/       notes, measurements, decisions
└── .venv/      shared Python 3.14 virtualenv (not committed)
```

### `active/`
Live code. Everything here is expected to run.

| file | what it does |
|---|---|
| `connect_two_devices.py` | discover both ORPHE units, connect them concurrently, identify each one |
| `live_dashboard.py` | local web dashboard server — streams both units' acc / gyro / quat plus device info (SSE, stdlib only) and an MJPEG camera preview |
| `dashboard.html` | the dashboard page itself; edit and reload, no restart |
| `record_session.py` | record both units and resample them onto a camera-fps grid (for IMU+video work) |

### `legacy/`
A copy of the upstream [ORPHE-CORE-visdata](https://github.com/Raririn01/ORPHE-CORE-visdata)
project as it was inherited. Kept because `orphe_core.py` is still the BLE driver
for `active/`, and because the old sample scripts are useful references.

Nothing here is developed further. The scripts still run in place:

```bash
.venv/bin/python legacy/blink_led.py
.venv/bin/python legacy/get_sensor_values.py
```

`legacy/docs/` is the upstream generated documentation site, not our notes.

### `docs/`
Our own notes. Start with **[docs/ORPHE_TWO_UNITS.md](docs/ORPHE_TWO_UNITS.md)** —
hardware quirks, the two-unit address/LR mapping, and the known traps in
`orphe_core.py` (single-pass scan, mismatched service UUID).

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt   # if present; otherwise:
.venv/bin/pip install bleak numpy matplotlib opencv-python pymongo python-osc

.venv/bin/python active/connect_two_devices.py --identify
.venv/bin/python active/live_dashboard.py          # live web view on http://127.0.0.1:8765/
.venv/bin/python active/record_session.py --fps 30 --seconds 10   # record at camera fps
```

Run from the repository root. Wake both units (press the button) before scanning —
they stop advertising when connected and fall asleep when idle.

## Known issues inherited from `legacy/orphe_core.py`

These are documented, not fixed. See `docs/ORPHE_TWO_UNITS.md` for details.

1. `Orphe.connect()` scans **once** with a 5 s timeout → fails intermittently with
   `Target device not found.` even when the units are on.
2. `Orphe.connect()` picks the **first** device whose name contains `CR-`, so with
   two units you cannot tell which one you got.
3. The `SERVICE_*_UUID` constants do not match what the units advertise
   (`a54faa30-…`), and `connect()`'s docstring claims a UUID filter it does not
   implement.
