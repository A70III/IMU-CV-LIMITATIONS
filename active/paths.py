"""Where everything lives. The one place that knows the directory layout.

Every other module used to compute its own anchors with `Path(__file__)`, which
is how `--out` ended up defaulting to a CWD-relative `recordings/` while the
recorder wrote to `active/recordings/`. Paths are a fact about the project, not
about a file, so they are defined once here.

    active/                     code (importable, flat - see README.md)
      live_dashboard.py         dashboard server + BLE hub
      connect_two_devices.py    BLE registry / discovery / connect
      camera.py                 AVFoundation camera backend
      record_session.py         headless record + resample
      recorder.py, sensor_bus.py  libraries
      paths.py                  this file
      web/                      dashboard.html, notes.html
      data/                     gitignored runtime state
        orphe_devices.json      BLE scan cache
        recordings/             one folder per take

Everything is derived from this file's location, so it does not matter what the
CWD is, which virtualenv is active, or how the script was invoked.
"""

from pathlib import Path

ACTIVE_DIR = Path(__file__).resolve().parent      # .../active
REPO_ROOT = ACTIVE_DIR.parent                     # .../ORPHE-CORE-visdata
WEB_DIR = ACTIVE_DIR / "web"
DATA_DIR = ACTIVE_DIR / "data"

# Written at runtime, never committed (see .gitignore: active/data/).
SESSION_ROOT = DATA_DIR / "recordings"            # takes
DEVICE_CACHE = DATA_DIR / "orphe_devices.json"    # BLE scan cache
CALIB_DIR = DATA_DIR / "calibration"              # one json per calibration profile

# Served by live_dashboard.py. Editable without a restart - the page is read on
# every request.
PAGE_PATH = WEB_DIR / "dashboard.html"
NOTES_PATH = WEB_DIR / "notes.html"
DOCS_DIR = REPO_ROOT / "docs"
COLUMNS_PATH = DOCS_DIR / "recording" / "CSV_COLUMNS.md"
