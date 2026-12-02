# `active/` — the working tools

Everything that actually runs today: two ORPHE CORE units over BLE, the iPhone
as a Continuity Camera, and the takes that come out of both.

```
active/
├── live_dashboard.py       # 1. THE app: web dashboard (sensors + camera + record)
├── connect_two_devices.py  # 2. BLE: registry, discovery, connect, --identify
├── camera.py               # 3. camera: AVFoundation preview, format, --list
├── record_session.py       # 4. headless: stream N seconds, resample to camera fps
├── recorder.py             # library: writes one take (CSV + raw packets + MP4)
├── sensor_bus.py           # library: fan-out of Orphe callbacks, sample decoding
├── paths.py                # library: where everything lives — the only file that
│                           #          knows directory names (data/, web/, docs/)
├── web/
│   ├── dashboard.html      # the page (served fresh on every request)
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
.venv/bin/python active/camera.py --list           # what cameras macOS exposes
.venv/bin/python active/connect_two_devices.py --identify
.venv/bin/python active/record_session.py --fps 60 --seconds 20
```

Takes land in `active/data/recordings/`; the dashboard's `--out` flag moves that.
The column-by-column reference is `docs/recording/CSV_COLUMNS.md`, and the
limitations that cost real debugging time are in `web/notes.html` (`/notes`).

## Which file do I edit?

| I want to change… | file |
|---|---|
| the page (layout, charts, buttons) | `web/dashboard.html` — reload only, no restart |
| SSE payload, endpoints, record gate | `live_dashboard.py` |
| how a device is found/connected, unit labels | `connect_two_devices.py` |
| camera selection, format, fps, preview pipeline | `camera.py` |
| what a take contains, CSV columns, MP4 encoding | `recorder.py` |
| offline resample grid | `record_session.py` |
| callback fan-out for a new consumer | `sensor_bus.py` |
| where a file goes (dirs, take root, pages) | `paths.py` |

`legacy/` is the upstream ORPHE-CORE-visdata project, untouched except for the
`orphe_core.py` driver that everything here imports.
