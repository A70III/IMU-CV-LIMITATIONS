# `active/` — the working tools

Everything that actually runs today: two ORPHE CORE units over BLE, the iPhone
as a Continuity Camera, and the takes that come out of both.

```
active/
├── live_dashboard.py       # 1. THE app: web dashboard (sensors + camera + record)
├── connect_two_devices.py  # 2. BLE: registry, discovery, connect, --identify
├── camera.py               # 3. camera: AVFoundation preview, format, --list
├── record_session.py       # 4. headless: stream N seconds, resample to camera fps
├── relative_check.py       # 5. offline: mounting check between the two units
├── calibration.py          # library: the 4-step calibration wizard (/calibrate)
├── recorder.py             # library: writes one take (CSV + raw packets + MP4)
├── sensor_bus.py           # library: fan-out of Orphe callbacks, sample decoding
├── angles.py               # library: relative orientation, joint axis, sign
├── paths.py                # library: where everything lives — the only file that
│                           #          knows directory names (data/, web/, docs/)
├── tests/
│   ├── test_angles.py      # quaternion sign/order checks (no pytest needed)
│   ├── test_relative_state.py   # tare / drift / reconnect / sign
│   └── test_calibration.py      # the wizard's accept/refuse rules
├── web/
│   ├── dashboard.html      # the page (served fresh on every request)
│   ├── calibrate.html      # /calibrate — the calibration wizard
│   └── notes.html          # /notes — limitations, flags, endpoints (Thai)
└── data/                   # runtime state, gitignored
    ├── orphe_devices.json  # BLE scan cache (registry in code is the truth)
    └── recordings/         # one folder per take
        └── <session>_<YYYYmmdd-HHMMSS>/
```

Two rules keep the layout honest:

* **`.py` files stay at the top of `active/`.** Every documented command is
  `active/<script>.py` and the modules import each other by bare name
  (`from connect_two_devices import ...`), with `active/` and `legacy/` pushed
  onto `sys.path`. Moving them into packages would buy nothing and break every
  command in `README.md` and `docs/`.
* **Nothing that is written at runtime lives next to the code.** Takes go to
  `data/recordings/`, the BLE cache to `data/orphe_devices.json` — both ignored
  by git, so a `git status` never drowns in a 1 GB take.
* **Paths are defined once, in `paths.py`.** No module does its own
  `Path(__file__).parent / "recordings"` arithmetic: that is how `--out` once
  defaulted to a CWD-relative `recordings/` while the recorder wrote somewhere
  else. If a directory moves, `paths.py` is the only edit.

## Run it

```bash
.venv/bin/python active/live_dashboard.py          # http://127.0.0.1:8765/
.venv/bin/python active/live_dashboard.py --camera-uid <uid> --camera-autoconnect
                                                   # pin + open the camera at startup
.venv/bin/python active/camera.py --list           # what cameras macOS exposes
.venv/bin/python active/connect_two_devices.py --identify
.venv/bin/python active/record_session.py --fps 60 --seconds 20
```

Takes land in `active/data/recordings/`; the dashboard's `--out` flag moves that.
The column-by-column reference is `docs/recording/CSV_COLUMNS.md`, and the
limitations that cost real debugging time are in `web/notes.html` (`/notes`).

The camera starts **closed**: nothing is opened (and no device list is read) until
you press Scan → เชื่อมต่อ on the camera card. `ตัดการเชื่อมต่อ` closes the session
again but remembers the device, so reconnecting is one click.

## Which file do I edit?

| I want to change… | file |
|---|---|
| the page (layout, charts, buttons) | `web/dashboard.html` — reload only, no restart |
| SSE payload, endpoints, record gate | `live_dashboard.py` |
| how a device is found/connected, unit labels | `connect_two_devices.py` |
| camera selection, format, fps, preview pipeline | `camera.py` |
| what a take contains, CSV columns, MP4 encoding | `recorder.py` |
| offline resample grid | `record_session.py` |
| relative angle / joint axis / flexion sign | `angles.py` |
| mounting check numbers (offline) | `relative_check.py` |
| calibration wizard (steps, validation, profile file) | `calibration.py` |
| callback fan-out for a new consumer | `sensor_bus.py` |
| where a file goes (dirs, take root, pages) | `paths.py` |

`legacy/` is the upstream ORPHE-CORE-visdata project, untouched except for the
`orphe_core.py` driver that everything here imports.

## Mounting check (relative angle between the two units)

Design and measurements: **[../docs/ACTIVE.md](../docs/ACTIVE.md)** (how everything
runs + the relative-angle principles and limits).

The two units straddle a joint (unit_2 proximal / unit_1 distal). `angles.py`
holds the quaternion math and `relative_check.py` prints the numbers offline —
convention, noise, joint axis, and the *signed* angle (the only thing that can
tell a flexion from an extension).

```bash
.venv/bin/python active/tests/test_angles.py        # quaternion sign/order tests
.venv/bin/python active/relative_check.py           # newest take, human output
.venv/bin/python active/relative_check.py <take> --ref 12.5 --json
```

A take that makes the report meaningful, ~10 minutes and no code:

1. **bench, both units flat, 10 min** → CONVENTION and DRIFT sections
2. **strapped on, limb straight and NOT hanging vertically, hold 5 s** → the
   reference pose (a vertical bone makes a strap twist invisible to gravity)
3. **flex the joint slowly 5× to ~90° and back** → AXIS / SCATTER / signed angle

The live panel (dashboard) runs the same `angles.py`; its **tare** averages the
last second and refuses while the pose is still moving, and it labels the sign of
`pose Δ` as "the first movement defines +". `pose Δ` should track `gravity` when
the joint really flexes; a large `pose Δ` with `gravity ≈ 0` means a twist about
the vertical, not a flexion.

**Yaw drift is the dominant error source.** Both units are 6-axis fusions, so their
heading drifts with the gyro bias: measured 0.09 and 0.35 deg/s on the bench pair,
i.e. ~0.45 deg/s of relative drift - 27 deg per minute, invisible to gravity.
`live_dashboard` estimates each unit's bias from `gyro . gravity` while the unit is
quiet (EMA tau 10 s), integrates it and subtracts it in `angles.undo_yaw_drift`
(residual ~0.1 deg/s, i.e. a **tare is good for about 10 s** - the panel says so in
red). A reconnect throws the reference away, because the fusion restarts its
heading. `tests/test_relative_state.py` pins both behaviours down.

The report exits non-zero when the convention check fails, so it can gate later
automation. Nothing here is wired into the dashboard yet: the live view is the
next step, and it should reuse `angles.py` rather than re-deriving the math in JS.
