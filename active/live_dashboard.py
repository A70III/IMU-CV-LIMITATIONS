"""
Live web dashboard for the two ORPHE CORE units.

Streams accelerometer / gyroscope / quaternion values plus each unit's device
information into a browser page, in real time, over Server-Sent Events.

No new dependencies: the HTTP server is stdlib (`http.server`), the page lives
next to this file as `dashboard.html` (served fresh on every request, so editing
it needs no restart), and the BLE side reuses `legacy/orphe_core.py` via
`connect_two_devices.py` (registry, concurrent connect, robust scanning).

Usage
-----
    .venv/bin/python active/live_dashboard.py                 # both units, opens browser
    .venv/bin/python active/live_dashboard.py -n 1            # only one unit
    .venv/bin/python active/live_dashboard.py --port 9000 --no-browser
    .venv/bin/python active/live_dashboard.py --led           # light both LEDs while streaming
    .venv/bin/python active/live_dashboard.py --hz 100        # static nominal rate shown in the UI
    .venv/bin/python active/live_dashboard.py --out active/data/recordings \
        --max-seconds 600 --video-bitrate 12

Then open http://127.0.0.1:8765/ (it opens itself unless --no-browser).

Picking the camera
------------------
The camera is chosen in the browser, not by a heuristic: the CAMERA card has a
`Scan` button that lists the devices AVFoundation exposes right now (name, model,
max fps) and a `connect` button that pins one by its `uniqueID`. Nothing opens
until a device is picked, and a take refuses to start without a camera - so the
wrong phone can never end up in a dataset.

Opening is explicit twice over: the process starts with **no session open at all**
(`--camera-autoconnect` is the opt-in that opens at startup), and `ตัดการเชื่อมต่อ`
closes the session again while keeping the pinned device, so `เชื่อมต่อ` reopens it
without a re-scan. `--camera-uid <uid>` pins without opening
(`python active/camera.py --list` prints the uid), and `--camera-name` keeps the
old substring match for scripts. Note that "scanning for nearby iPhones" is not
something macOS lets an app do: the list is whatever the OS publishes (same Apple
ID, phone nearby and awake).

Recording
---------
The two buttons in the top bar open and close a take: IMU CSVs, the raw BLE
payloads, the `relative.csv` angle file and - **when the camera is ready** - a
1080p60 H.264 video, all in one folder named after the session field
(`recorder.py` documents the layout). The IMU is the measurement, the video is
context: a camera that is closed, asleep or not at 1080p60 no longer blocks the
take, it just leaves `video/` empty and says so in `meta.json` and on the page
(`camera_for_take`). While a take is open, BLE scanning is disabled because an
active scan drags the camera from 60 fps down to ~32.

Design notes
------------
* BLE callbacks are plain sync functions called from the asyncio thread at up to
  ~200 Hz per unit. They only mutate a small dict under a lock - no rendering,
  no formatting - so the loop stays responsive.
* The page pulls a snapshot over SSE only when the data actually changed, so an
  idle unit does not spam the socket. The client fades a unit out if it has not
  heard anything for a second, which distinguishes "asleep" from "broken".
* The dashboard keeps running when a unit drops: a manager task reconnects every
  few seconds and the page just shows the unit as offline in the meantime.
* RSSI and the device-information block are re-read on a slow timer, because on
  a flaky link those are exactly the numbers that explain the flakiness.
"""

import argparse
import asyncio
import collections
import json
import math
import signal
import statistics
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

# Layout: the .py files stay at the top of active/ so the documented commands
# (`python active/live_dashboard.py`, ...) keep working; only non-Python assets
# and runtime state move. Take directories:
#
#     active/data/recordings/<session>/     one take (see docs/recording/)
#     active/web/                           dashboard.html + notes.html
#
ACTIVE_DIR = Path(__file__).resolve().parent
LEGACY_DIR = ACTIVE_DIR.parent / "legacy"
for _p in (ACTIVE_DIR, LEGACY_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from bleak.exc import BleakError  # noqa: E402

from connect_two_devices import (  # noqa: E402
    connect_one,
    known_devices,
    release,
    scan_for_devices,
    unit_label,
    unit_number,
)
import sensor_bus  # noqa: E402
from recorder import SessionRecorder  # noqa: E402
from orphe_core import Orphe  # noqa: E402
import angles as AN  # noqa: E402
from camera import CameraSource, list_cameras  # noqa: E402
from paths import (  # noqa: E402
    CALIB_DIR,
    COLUMNS_PATH,
    DOCS_DIR,
    NOTES_PATH,
    PAGE_PATH,
    SESSION_ROOT,
)
import calibration as CAL  # noqa: E402

DEFAULT_PORT = 8765
DEFAULT_UNITS = 2
# The camera is no longer auto-detected. The page has a Scan/connect picker and
# pins one device by AVFoundation uniqueID (see camera.list_cameras). These two
# options exist for scripts and for skipping the click: a uid beats any name, and
# a name hint is the old substring match ("iPhone" matches `iPhone14,5`).
# A uid/hint only *pins* the device: opening it is a separate decision, made by
# the page (เชื่อมต่อ) or by `--camera-autoconnect` for scripts that must not wait
# for a click. Nothing touches AVFoundation at startup otherwise.
DEFAULT_CAMERA_UID = None
DEFAULT_CAMERA_NAME = None
CAMERA_AUTOCONNECT = False
CAMERA_MAX_WIDTH = 960      # downscale before JPEG: the source is 1920 wide
CAMERA_JPEG_QUALITY = 70
# Static nominal sample rate used to scale the chart's time axis in the UI. It is
# a display setting, not something we push to the units: they stream at their own
# fixed rate (v3 = 4 samples per packet at ~50 packets/s = ~200 Hz).
DEFAULT_NOMINAL_HZ = 200

# Recording: where takes land and how large the video stream may get. The video
# is H.264 at the camera's native capture resolution (1920x1080@60 by default),
# encoded by AVAssetWriter - the preview's 960 px JPEG path is not involved.
RECORD_ROOT = SESSION_ROOT
VIDEO_BITRATE_MBPS = 12
MONITOR_SEC = 1.0          # main loop tick: how fast a drop is noticed
# Per-unit reconnect backoff. A unit that is awake comes back on the first or
# second try; one that is asleep fails forever, and hammering it only keeps the
# BLE stack busy (and the radio away from the camera).
BACKOFF_SEC = (2.0, 4.0, 8.0, 15.0, 30.0)
SCAN_MIN_INTERVAL = 15.0   # never scan more often than this (it costs the camera)
# BLE scanning and the Continuity Camera share the radio: measured, an active
# scan drags the iPhone from 60 fps down to ~32 fps. While the camera is live we
# therefore scan less often and for shorter windows.
CAMERA_BUSY_SCAN_SEC = 5.0
STALE_SEC = 1.5            # UI marks a unit stale after this long without samples
PUSH_MIN_INTERVAL = 0.03   # cap SSE pushes at ~33 Hz
RSSI_INTERVAL = 2.0        # linked RSSI refresh
DEVICE_INFO_INTERVAL = 20.0  # battery / ranges / log refresh

# DeviceInformation.battery is ordinal, not a percentage (see legacy/gui.py).
BATTERY_TEXT = {0: "LOW", 1: "MID", 2: "HIGH"}


# --------------------------------------------------------------------------- #
# shared state
# --------------------------------------------------------------------------- #
class Store:
    """Tiny thread-safe snapshot store shared by BLE callbacks and HTTP threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._units = {}
        self._version = 0
        self.started = time.monotonic()

    # -- called from the asyncio (BLE) thread ------------------------------ #
    def register(self, address, label, number, info, mtu):
        with self._lock:
            unit = self._units.setdefault(address, {})
            unit.update({
                "address": address,
                "label": label,
                "number": number,
                "connected": False,
                "acc": (0.0, 0.0, 0.0),
                "gyro": (0.0, 0.0, 0.0),
                "quat": (1.0, 0.0, 0.0, 0.0),
                "quat_t": 0.0,
                "samples": 0,
                "rate": 0.0,
                "lost": 0,
                "drops": 0,
                "rssi": None,
                "mtu": mtu,
                "last_seen": 0.0,
                "attempts": 0,
                "last_error": None,
                "next_try_s": None,
            })
            unit.update(self._device_fields(info))
            self._version += 1

    @staticmethod
    def _device_fields(info):
        return {
            "battery": info.battery,
            "lr": info.lr,
            "rec": info.rec,
            "auto_run": info.auto_run,
            "led": info.led,
            "log_high": info.log_high,
            "log_low": info.log_low,
            "acc_range": [2, 4, 8, 16][info.range.acc]
            if 0 <= info.range.acc <= 3 else None,
            "gyro_range": [250, 500, 1000, 2000][info.range.gyro]
            if 0 <= info.range.gyro <= 3 else None,
        }

    def set_device_info(self, address, info):
        with self._lock:
            unit = self._units.get(address)
            if unit is None:
                return
            unit.update(self._device_fields(info))
            self._version += 1

    def set_connected(self, address, connected):
        with self._lock:
            unit = self._units.get(address)
            if unit is None:
                return
            if unit["connected"] and not connected:
                unit["drops"] += 1
            unit["connected"] = connected
            if not connected:
                unit["rssi"] = None
            self._version += 1

    def _write(self, address, key, value, count_sample=False):
        with self._lock:
            unit = self._units.get(address)
            if unit is None:
                return
            unit[key] = value
            if count_sample:
                unit["samples"] += 1
                unit["last_seen"] = time.monotonic()
            self._version += 1

    def set_acc(self, address, x, y, z):
        self._write(address, "acc", (x, y, z), count_sample=True)

    def set_gyro(self, address, x, y, z):
        self._write(address, "gyro", (x, y, z))

    def set_quat(self, address, w, x, y, z):
        """Store the quaternion *and when it arrived*.

        The timestamp is not decoration: the relative angle pairs the two units'
        samples, so a page showing a number computed from one unit's 5 ms-old
        quat and the other's 900 ms-old one would be lying quietly.
        """
        with self._lock:
            unit = self._units.get(address)
            if unit is None:
                return
            unit["quat"] = (w, x, y, z)
            unit["quat_t"] = time.monotonic()
            self._version += 1

    def set_retry(self, address, attempts, error, next_in_s):
        """Reconnect state, so the page can say why a unit is missing."""
        with self._lock:
            unit = self._units.get(address)
            if unit is None:
                # a unit that never connected has no row yet
                unit = self._units[address] = {
                    "address": address, "label": unit_label(address),
                    "number": unit_number(address), "connected": False,
                    "acc": (0.0, 0.0, 0.0), "gyro": (0.0, 0.0, 0.0),
                    "quat": (1.0, 0.0, 0.0, 0.0), "quat_t": 0.0,
                    "samples": 0, "rate": 0.0,
                    "lost": 0, "drops": 0, "rssi": None, "mtu": None,
                    "last_seen": 0.0, "battery": 0, "lr": 0, "rec": 0,
                    "auto_run": 0, "led": 0, "log_high": 0, "log_low": 0,
                    "acc_range": None, "gyro_range": None,
                }
            unit["attempts"] = attempts
            unit["last_error"] = error
            unit["next_try_s"] = None if next_in_s is None else round(next_in_s, 1)
            self._version += 1

    def note_loss(self, address):
        with self._lock:
            unit = self._units.get(address)
            if unit is not None:
                unit["lost"] += 1
                self._version += 1

    def set_rate(self, address, rate):
        self._write(address, "rate", rate)

    def set_rssi(self, address, rssi):
        self._write(address, "rssi", rssi)

    # -- read from HTTP threads -------------------------------------------- #
    def snapshot(self):
        now = time.monotonic()
        with self._lock:
            units = []
            for unit in self._units.values():
                age = now - unit["last_seen"] if unit["last_seen"] else None
                units.append({
                    "label": unit["label"],
                    "number": unit["number"],
                    "address": unit["address"],
                    "connected": unit["connected"],
                    "acc": list(unit["acc"]),
                    "gyro": list(unit["gyro"]),
                    "quat": list(unit["quat"]),
                    "samples": unit["samples"],
                    "rate": round(unit["rate"], 1),
                    "lost": unit["lost"],
                    "drops": unit["drops"],
                    "rssi": unit["rssi"],
                    "mtu": unit["mtu"],
                    "battery": unit["battery"],
                    "battery_text": BATTERY_TEXT.get(unit["battery"], "?"),
                    "lr": unit["lr"],
                    "rec": unit["rec"],
                    "auto_run": unit["auto_run"],
                    "led": unit["led"],
                    "log_high": unit["log_high"],
                    "log_low": unit["log_low"],
                    "acc_range": unit["acc_range"],
                    "gyro_range": unit["gyro_range"],
                    "age_ms": None if age is None else round(age * 1e3, 1),
                    "attempts": unit.get("attempts", 0),
                    "last_error": unit.get("last_error"),
                    "next_try_s": unit.get("next_try_s"),
                })
            return {
                "v": self._version,
                "uptime_s": round(now - self.started, 1),
                "units": sorted(units, key=lambda u: u["label"]),
            }

    def version(self):
        with self._lock:
            return self._version

    def relative_inputs(self, numbers):
        """The two units' latest orientation + gravity, keyed by bench number.

        `quat_age_s`/`acc_age_s` come along because a relative angle computed from
        one unit's fresh sample and the other's stale one is worse than no number
        at all: it looks confident and is wrong.
        """
        now = time.monotonic()
        out = {}
        with self._lock:
            for unit in self._units.values():
                if unit.get("number") not in numbers:
                    continue
                out[unit["number"]] = {
                    "label": unit["label"],
                    "connected": unit["connected"],
                    "quat": tuple(unit["quat"]),
                    "acc": tuple(unit["acc"]),
                    "gyro": tuple(unit["gyro"]),
                    "quat_age_s": (now - unit["quat_t"]) if unit["quat_t"] else None,
                    "acc_age_s": (now - unit["last_seen"]) if unit["last_seen"] else None,
                    # the raw monotonic stamp, so a recorder can put each unit's
                    # sample on the take's own timeline and report the skew
                    "quat_t": unit["quat_t"],
                }
        return out


STORE = Store()


# --------------------------------------------------------------------------- #
# relative orientation (mounting check, live)
# --------------------------------------------------------------------------- #
# Which unit sits on which side of the joint. The arm/leg layout is unit_2
# proximal (upper arm / thigh) and unit_1 distal (forearm / shank); swapping these
# two numbers flips the sign of everything, nothing else.
PROXIMAL_UNIT = 2
DISTAL_UNIT = 1
REL_TASK_SEC = 0.1          # 10 Hz is plenty for a number a person reads
REL_HISTORY_SEC = 20.0      # how much movement to keep for the joint-axis fit
REL_SPREAD_MIN_DEG = 15.0   # less movement than this and there is no axis to find
# A tare captures "this pose is zero". One sample would inherit whatever jitter or
# mid-swing motion the instant of the click had, so the reference is the mean of the
# last second - and it refuses rather than silently baking in a moving hand.
TARE_WINDOW_S = 1.0
# Yaw-bias compensation. A 6-axis fusion has no absolute heading, so a static unit
# still spins about the vertical at its gyro bias - measured on this pair: 0.11 and
# -0.29 deg/s, i.e. ~0.4 deg/s of relative drift, 24 deg per minute (see
# angles.undo_yaw_drift). The bias is estimated from `gyro . gravity` while the
# unit is quiet, integrated, and subtracted; `BIAS_STILL_DPS` is what separates
# "quiet" from "somebody is moving".
# The estimate is the *median* of `gyro . gravity` over the quiet samples of the
# last 30 s, not a running average: an average lets a slow sweep (the way you are
# told to move a joint - 5 deg/s is still "quiet" by any loose threshold) drag the
# bias along with it, and a wrong bias integrates into a wrong correction. That is
# exactly how a 0.40 deg/s estimate decayed to 0.06 and made the pose "not return"
# to zero. Only `|gyro| < 2 deg/s` samples count, which the real bias (0.1-1.0) fits
# comfortably and a moving limb does not.
BIAS_STILL_DPS = 2.0
BIAS_MEDIAN_S = 30.0
BIAS_WARMUP = 20
TARE_STILL_DEG = 2.0        # spread of the reference window we accept
TARE_MIN_SAMPLES = 3


class RelativeState:
    """Live mounting numbers between the two units, sampled from `STORE`.

    All the math is `angles.py` - the same module `relative_check.py` uses offline -
    so the number on the page and the number in a report cannot drift apart.

    What it reports, and why:
      total      unsigned angle between the two units (0-180). On a straight limb
                 with identical mounts this is small; ~180 means a flipped mount.
      gravity    angle between the two accelerometers' gravity vectors. Drift-free,
                 needs no quaternion convention - the cross-check that tells you
                 when to distrust `total`.
      axis       the joint axis, but only once the joint has actually moved: a
                 static pose has no axis to estimate, so `total` carries no sign.
      signed     angle about that axis - the only number that tells a flexion from
                 an extension (both read +-90 otherwise).
      scatter    spread of the per-sample axes around the fitted axis: 1-3 deg on a
                 clean hinge, more when the strap twists or the mount is loose.
      drift      change of `total` since the tare (or since start), i.e. the number
                 that disqualifies a long take: the two yaws float apart.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._tare_rel = None       # relative quat captured as "straight"
        self._base_rel = None       # first relative quat seen (the default reference)
        self._tare_at = None
        self._axis = None           # movement-derived joint axis (proximal frame)
        self._hist = collections.deque()   # (t, change quat, total) inside the window
        self._recent = collections.deque()  # (t, relative quat) for a still tare
        self._bias = {}             # unit number -> deg/s about the vertical
        self._quiet = {}            # unit -> deque of (t, gyro . gravity) while still
        self._bias_n = {}           # quiet samples behind each bias
        self._bias_locked = False   # True once a calibration file is applied
        self._psi = {}              # unit number -> accumulated yaw drift, deg
        self._last_t = None
        self._last_now = None       # the clock `update` uses, so tare() agrees with it
        self._was_connected = {}    # unit number -> bool, to notice a reconnect
        self._tare_invalidated = None
        self._first_total = None
        self._block = {"ok": False, "reason": "waiting for both units"}

    # -- control ---------------------------------------------------------- #
    def tare(self):
        """Make the current pose the reference ("this is straight").

        The reference is the *mean of the last second*, not the sample at the instant
        of the click: one sample inherits its jitter, and a click while the joint is
        still moving would bake that motion into "zero" for the rest of the session.
        If the window moved more than `TARE_STILL_DEG` it refuses and says so.

        Clears the movement history (its changes are relative to the old reference)
        but keeps the joint axis: the axis belongs to the joint, not to the pose.
        """
        now = self._last_now if self._last_now is not None else time.monotonic()
        with self._lock:
            window = [q for t, q in self._recent if now - t <= TARE_WINDOW_S]
        if not window:
            return {"ok": False, "error": "no samples yet"}
        if len(window) < TARE_MIN_SAMPLES:
            return {"ok": False,
                    "error": f"only {len(window)} sample(s) in the last "
                             f"{TARE_WINDOW_S:.0f}s - wait a moment and press again"}
        ref = AN.mean_quat(window)
        spread = max(AN.q_angle(AN.relative(ref, q)) for q in window)
        if spread > TARE_STILL_DEG:
            return {"ok": False, "spread_deg": round(spread, 2),
                    "error": f"the pose moved {spread:.1f} deg in the last "
                             f"{TARE_WINDOW_S:.0f}s - hold still and press again"}
        with self._lock:
            self._tare_rel = ref
            self._tare_at = now
            self._hist.clear()
            self._first_total = AN.q_angle(ref)
            # The joint axis belongs to the joint *as mounted*. Keeping it across a
            # tare made `signed` report the projection onto an axis measured in an
            # earlier pose (a re-strapped unit, or a different limb) - which is how
            # "back to the reference" showed -40 deg on a vertical-axis change.
            self._axis = None
            self._tare_invalidated = None
        return {"ok": True, "total": round(AN.q_angle(ref), 2),
                "spread_deg": round(spread, 2), "samples": len(window)}

    def _forget_reference(self, why):
        """Throw the tare away: a reconnect restarts the unit's heading, so the
        old reference no longer means anything and every number after it would be
        a lie that looks plausible."""
        with self._lock:
            self._tare_rel = None
            self._tare_at = None
            self._base_rel = None
            self._first_total = None
            self._hist.clear()
            self._recent.clear()
            self._psi = {}
            self._tare_invalidated = why

    def reset(self):
        self._tare_invalidated = None
        with self._lock:
            self._tare_rel = None
            self._base_rel = None
            self._tare_at = None
            self._axis = None
            self._hist.clear()
            self._first_total = None
        return {"ok": True}

    # -- sampling (called from the asyncio loop, 10 Hz) -------------------- #
    def update(self, store, now=None):
        now = time.monotonic() if now is None else now
        self._last_now = now
        units = store.relative_inputs((PROXIMAL_UNIT, DISTAL_UNIT))
        prox, dist = units.get(PROXIMAL_UNIT), units.get(DISTAL_UNIT)
        block = {
            "ok": False, "reason": None, "total": None, "signed": None,
            "total_raw": None,
            "axis": None, "axis_source": None, "scatter": None, "drift": None,
            "gravity": None, "convention": None, "state": None,
            "tared": self._tare_rel is not None, "tare_age_s": None,
            "ages_ms": {}, "stale": False,
            # which unit is which, so the CSV reader never has to guess and a
            # swapped mount flips the sign in one place
            "numbers": {"proximal": PROXIMAL_UNIT, "distal": DISTAL_UNIT},
            "compensated": False, "bias_locked": self._bias_locked,
            "drift_dps": None,
            "bias_dps": {str(k): round(v, 3) for k, v in self._bias.items()},
            "psi_deg": {str(k): round(v, 2) for k, v in self._psi.items()},
            "quiet_samples": {str(k): self._bias_n.get(k, 0)
                              for k in (PROXIMAL_UNIT, DISTAL_UNIT)},
            "tare_invalidated": self._tare_invalidated,
        }
        # arrival stamps of the two quaternions this row uses (monotonic seconds)
        block["quat_t"] = {
            str(number): unit["quat_t"]
            for number, unit in ((PROXIMAL_UNIT, prox), (DISTAL_UNIT, dist))
            if unit is not None and unit.get("quat_t")
        }
        ages = {}
        for name, unit in ((PROXIMAL_UNIT, prox), (DISTAL_UNIT, dist)):
            if unit is not None and unit["quat_age_s"] is not None:
                # str keys, like every other per-unit dict in this block: the CSV
                # writer and json.dumps both look them up by string, and an int key
                # that silently misses is how the age columns came out empty.
                ages[str(name)] = round(unit["quat_age_s"] * 1e3, 1)
        block["ages_ms"] = ages
        for number, unit in ((PROXIMAL_UNIT, prox), (DISTAL_UNIT, dist)):
            if unit is None:
                continue
            if self._was_connected.get(number) and not unit["connected"]:
                # the fusion restarts its heading on a new link, so the tare and the
                # accumulated drift correction no longer mean anything
                self._forget_reference(f"unit_{number} reconnected - tare again")
                block["tare_invalidated"] = self._tare_invalidated
                block["tared"] = False
                block["tare_age_s"] = None
            self._was_connected[number] = unit["connected"]
        if prox is None or dist is None:
            block["reason"] = f"need both units (unit_{PROXIMAL_UNIT} proximal, " \
                              f"unit_{DISTAL_UNIT} distal)"
            return self._publish(block, now)
        if not (prox["connected"] and dist["connected"]):
            block["reason"] = "a unit is not connected"
            return self._publish(block, now)
        # `ages` is already in milliseconds - compare in milliseconds only once.
        if len(ages) != 2 or any(age > STALE_SEC * 1e3 for age in ages.values()):
            block["reason"] = "waiting for recent samples from both units"
            block["stale"] = True
            return self._publish(block, now)

        # The same field order as the CSVs: what the store holds is exactly what
        # the recorder writes, so live and offline cannot disagree.
        q_prox = AN.quat_from_csv(*prox["quat"])
        q_dist = AN.quat_from_csv(*dist["quat"])

        dt = 0.0 if self._last_t is None else min(max(now - self._last_t, 0.0), 1.0)
        self._last_t = now
        for number, unit, q in ((PROXIMAL_UNIT, prox, q_prox),
                                (DISTAL_UNIT, dist, q_dist)):
            up = AN.rotate(q, AN.WORLD_UP)          # the vertical, in this body frame
            gyro = unit.get("gyro") or (0.0, 0.0, 0.0)
            w_vert = sum(a * b for a, b in zip(gyro, up))
            quiet = (not self._bias_locked
                     and math.sqrt(sum(c * c for c in gyro)) < BIAS_STILL_DPS)
            samples = self._quiet.setdefault(number, collections.deque())
            if quiet and dt > 0:
                samples.append((now, w_vert))
            while samples and now - samples[0][0] > BIAS_MEDIAN_S:
                samples.popleft()
            window = [value for stamp, value in samples if now - stamp <= BIAS_MEDIAN_S]
            if len(window) >= BIAS_WARMUP:
                self._bias[number] = statistics.median(window)
                self._bias_n[number] = len(window)
            if self._bias_n.get(number, 0) >= BIAS_WARMUP and self._bias.get(number):
                self._psi[number] = self._psi.get(number, 0.0) + self._bias[number] * dt

        raw_rel = AN.relative(q_prox, q_dist)
        compensated = (self._bias_n.get(PROXIMAL_UNIT, 0) >= BIAS_WARMUP
                       and self._bias_n.get(DISTAL_UNIT, 0) >= BIAS_WARMUP)
        rel = (AN.undo_yaw_drift(raw_rel,
                                 self._psi.get(PROXIMAL_UNIT, 0.0),
                                 self._psi.get(DISTAL_UNIT, 0.0))
               if compensated else raw_rel)
        total = AN.q_angle(rel)
        block.update({
            "ok": True,
            "total": round(total, 2),
            "total_raw": round(AN.q_angle(raw_rel), 2),
            "rel_quat": rel,
            # the two inputs of this row, kept as tuples for the recorder; they are
            # stripped from the JSON snapshot (see snapshot())
            "quat_p": q_prox, "quat_d": q_dist,
            "gravity": round(AN.gravity_tilt(prox["acc"], dist["acc"]), 2),
            "convention": round(max(AN.gravity_error(q_prox, prox["acc"]),
                                    AN.gravity_error(q_dist, dist["acc"])), 2),
            "proximal": prox["label"], "distal": dist["label"],
            "compensated": compensated,
            "bias_locked": self._bias_locked,
            "drift_dps": (round(self._bias[PROXIMAL_UNIT] - self._bias[DISTAL_UNIT], 3)
                          if compensated else None),
            # diagnostics: the per-unit bias estimates and the drift they have
            # accumulated. If `pose Δ` grows while these look wrong, the estimator
            # is the suspect - watch them across a movement.
            "bias_dps": {str(k): round(v, 3) for k, v in self._bias.items()},
            "psi_deg": {str(k): round(v, 2) for k, v in self._psi.items()},
            "quiet_samples": {str(k): self._bias_n.get(k, 0)
                              for k in (PROXIMAL_UNIT, DISTAL_UNIT)},
        })
        if self._first_total is None:
            self._first_total = total
        block["drift"] = round(total - self._first_total, 2)
        if self._tare_at is not None:
            block["tare_age_s"] = round(now - self._tare_at, 1)

        # Changes since the reference pose. The reference is the tare if one was
        # taken, otherwise the *first* sample - not the previous one, which would
        # make every change a 100 ms delta and the axis fit impossible.
        if self._base_rel is None:
            self._base_rel = rel
        with self._lock:
            self._recent.append((now, rel))
            while self._recent and now - self._recent[0][0] > 2.0 * TARE_WINDOW_S:
                self._recent.popleft()
        ref = self._tare_rel if self._tare_rel is not None else self._base_rel
        change = AN.qmul(rel, AN.qconj(ref)) if ref is not None else rel
        block["offset"] = round(AN.q_angle(change), 2)
        offset_axis = AN.q_axis(change)
        if offset_axis is not None:
            block["axis"] = [round(c, 3) for c in offset_axis]
            block["axis_source"] = "offset"

        # keep the recent movement, fit the joint axis when there is enough of it
        self._hist.append((now, change, AN.q_angle(change)))
        while self._hist and now - self._hist[0][0] > REL_HISTORY_SEC:
            self._hist.popleft()
        totals = [h[2] for h in self._hist]
        if len(totals) >= 12 and (max(totals) - min(totals)) >= REL_SPREAD_MIN_DEG:
            fit = AN.estimate_axis([h[1] for h in self._hist])
            if fit["axis"] is not None:
                self._axis = fit["axis"]
                block["axis"] = [round(c, 3) for c in fit["axis"]]
                block["axis_source"] = "movement"
                block["scatter"] = fit["scatter_deg"]
        if self._axis is not None:
            signed = AN.signed_angle(change, self._axis)
            block["signed"] = round(signed, 2)
            if AN.q_angle(change) > 170.0:
                block["state"] = "AMBIGUOUS (~180: + and - look the same)"
            elif abs(signed) < 5.0:
                block["state"] = "STRAIGHT"
            elif signed > 0:
                block["state"] = "FLEXED +"
            else:
                block["state"] = "FLEXED -"
        return self._publish(block, now)

    def _publish(self, block, now):
        with self._lock:
            # keep rel_quat for tare(); it is a tuple, so it never reaches JSON
            self._block = block
        return block

    def current(self):
        """(corrected relative quat, accumulated psi, ok) for the calibration task."""
        with self._lock:
            return (self._block.get("rel_quat"), dict(self._psi),
                    bool(self._block.get("ok")))

    def snapshot(self):
        """JSON-safe copy for the SSE payload."""
        with self._lock:
            block = dict(self._block)
        for key in ("rel_quat", "quat_p", "quat_d"):
            block.pop(key, None)
        return block


RELATIVE = RelativeState()

# Guided calibration (its own page at /calibrate). The session is driven by the
# page's four buttons; `calibration_task` only feeds it samples.
CALIB = CAL.CalibrationSession()
CALIB_PAGE = ACTIVE_DIR / "web" / "calibrate.html"
CALIB_TASK_SEC = 0.1

# The take in progress (or the last one, so the UI can show its summary).
RECORDER = None
"""`recorder.SessionRecorder | None`"""

# Addresses whose dashboard sinks are already on the bus. `attach()` runs again
# after every reconnect, and subscribing twice would double-count samples.
_STORE_WIRED = set()


def recording():
    return RECORDER is not None and RECORDER.recording


def note_loss(address, prev_serial, cur_serial):
    STORE.note_loss(address)
    if recording():
        RECORDER.on_unit_lost(prev_serial, cur_serial)


def wire_unit(orphe, address, info):
    """Point one unit's callbacks at the sensor bus.

    `orphe_core.Orphe` stores exactly one callback per data type, so whoever
    wants a stream has to share that slot. The bus keeps the dashboard's sinks
    and the recorder's sinks side by side, and - because it is keyed by address,
    not by instance - a unit that reconnects keeps feeding the open session.
    """
    if address not in _STORE_WIRED:
        _STORE_WIRED.add(address)
        sensor_bus.subscribe(address, "cacc", lambda v: STORE.set_acc(address, v.x, v.y, v.z))
        sensor_bus.subscribe(address, "cgyro", lambda v: STORE.set_gyro(address, v.x, v.y, v.z))
        sensor_bus.subscribe(address, "quat", lambda v: STORE.set_quat(address, v.w, v.x, v.y, v.z))

    sensor_bus.install_raw_packet_hook(orphe, address)
    orphe.set_got_acc_callback(sensor_bus.fan(address, "acc"))
    orphe.set_got_converted_acc_callback(sensor_bus.fan(address, "cacc"))
    orphe.set_got_gyro_callback(sensor_bus.fan(address, "gyro"))
    orphe.set_got_converted_gyro_callback(sensor_bus.fan(address, "cgyro"))
    orphe.set_got_quat_callback(sensor_bus.fan(address, "quat"))
    orphe.set_lost_data_callback(lambda prev, cur: note_loss(address, prev, cur))
    orphe.set_on_disconnect_callback(lambda: STORE.set_connected(address, False))

    if recording():
        # a unit that came up mid-take joins the same folder
        RECORDER.attach_unit(address, unit_label(address), unit_number(address), info)


# --------------------------------------------------------------------------- #
# BLE side
# --------------------------------------------------------------------------- #
class Hub:
    """Connects units, wires their callbacks into the store, keeps them alive."""

    def __init__(self, args):
        self.args = args
        self.orphes = {}
        self.infos = {}
        self.retry = {}          # address -> {attempts, next, error}
        self.connecting = set()  # addresses with a connect in flight
        self._last_scan = 0.0
        self.candidates = dict(known_devices(use_cache=True))

    async def read_info(self, orphe):
        """Read device information, tolerating a link that is still settling.

        bleak clears its service cache as soon as the peripheral disconnects, so
        a link that drops right after connect() surfaces here as
        `BleakError: Service Discovery has not been performed yet`.
        """
        last = None
        for attempt in range(4):
            if not orphe.is_connected():
                raise BleakError("link dropped before device information was read")
            try:
                return await orphe.read_device_information()
            except BleakError as exc:
                last = exc
                await asyncio.sleep(0.3 * (attempt + 1))
        raise last

    async def attach(self, address, orphe):
        info = await self.read_info(orphe)
        label = unit_label(address)
        self.infos[address] = info
        STORE.register(address, label, unit_number(address), info,
                       orphe.client.mtu_size)
        STORE.set_connected(address, True)

        # One bus dispatch per data type instead of one callback attribute per
        # consumer (see wire_unit).
        wire_unit(orphe, address, info)

        if self.args.led:
            await orphe.set_led_brightness(255)
            await orphe.set_led(1, 0)

        await orphe.start_sensor_values_notification()
        acc_g = [2, 4, 8, 16][info.range.acc] if info.range.acc <= 3 else "?"
        gyro_dps = [250, 500, 1000, 2000][info.range.gyro] if info.range.gyro <= 3 else "?"
        print(f"  streaming {label} ({address}) LR={info.lr} "
              f"battery={BATTERY_TEXT.get(info.battery, info.battery)} "
              f"acc=±{acc_g}g gyro=±{gyro_dps}°/s")

    async def connect_address(self, addr):
        """Attach one specific unit, regardless of how many are already up."""
        if addr in self.connecting:
            # the background manager is already on it; do not open a second link
            return False, "connect already in progress"
        self.connecting.add(addr)
        try:
            return await self._connect_address(addr)
        finally:
            self.connecting.discard(addr)

    async def _connect_address(self, addr):
        meta = self.candidates.get(addr, {})
        orphe, err = await connect_one(addr, meta.get("device"))
        if orphe is None:
            print(f"  x {unit_label(addr)}: {err}")
            return False, err
        try:
            await self.attach(addr, orphe)
        except Exception as exc:
            try:
                await orphe.disconnect()
            except Exception:
                pass
            return False, f"{type(exc).__name__}: {exc}"
        self.orphes[addr] = orphe
        return True, None

    async def reconnect(self, addr):
        """Drop a unit and connect it again from scratch (the card's button)."""
        label = unit_label(addr)
        print(f"  reconnect requested for {label}")
        orphe = self.orphes.pop(addr, None)
        if orphe is not None:
            await self.release_unit(addr, orphe)
        # an explicit request clears the backoff: the user is standing there
        self.retry.pop(addr, None)
        self._last_scan = 0.0
        STORE.set_retry(addr, 0, None, None)
        ok, err = await self.connect_address(addr)
        if not ok:
            self._backoff(addr, str(err), 1)
        return {"target": label, "ok": ok, "error": err}

    def _camera_streaming(self):
        # Deliberately not keyed on the measured fps: scanning is what pushes the
        # camera down to ~30, so "only throttle once we see 40+" never triggers -
        # the scan keeps the measurement below the threshold forever.
        # Keyed on intent (`want_open`), not on `ok`: the camera opens *after* the
        # units are streaming (nothing auto-connects any more), and a scan that is
        # already running is what pins it at 30 fps - so the throttle has to start
        # when the user presses เชื่อมต่อ, not once frames arrive.
        return CAMERA is not None and CAMERA.want_open

    async def release_unit(self, address, orphe):
        """Hand the BLE link back to the operating system.

        This is the whole point of the rewrite below. Dropping the Python object
        is NOT enough: CoreBluetooth keeps the connection, the shoe stops
        advertising, and from then on every scan comes back empty - which looks
        exactly like a dead unit ('unit_2 never connects again'). stop_notify +
        disconnect + release is the only sequence that gives the link back.
        """
        try:
            if orphe.client is not None and orphe.is_connected():
                await asyncio.wait_for(orphe.stop_sensor_values_notification(), timeout=5)
        except Exception:
            pass
        try:
            await asyncio.wait_for(orphe.disconnect(), timeout=5)
        except Exception:
            pass
        await release(orphe)
        STORE.set_connected(address, False)

    def _backoff(self, address, error, attempts=1):
        delay = BACKOFF_SEC[min(max(attempts, 1) - 1, len(BACKOFF_SEC) - 1)]
        self.retry[address] = {"attempts": attempts,
                               "next": time.monotonic() + delay,
                               "error": error}
        STORE.set_retry(address, attempts, error, delay)
        return delay

    async def connect_and_attach(self, address):
        """One connect attempt with the unit's own backoff state."""
        if address in self.connecting:
            return False          # the button (or a drop) already owns this unit
        self.connecting.add(address)
        try:
            return await self._connect_and_attach(address)
        finally:
            self.connecting.discard(address)

    async def _connect_and_attach(self, address):
        state = self.retry.get(address) or {"attempts": 0, "next": 0.0, "error": None}
        self.retry[address] = state
        attempt = state["attempts"] + 1
        meta = self.candidates.get(address, {})
        # The first attempts reuse the BLEDevice from the last scan; a stale one
        # fails silently, so after that force a fresh scan (device=None).
        device = meta.get("device") if attempt <= 2 else None
        orphe, err = await connect_one(address, device)
        if orphe is None:
            delay = self._backoff(address, str(err), attempt)
            print(f"  x {unit_label(address)}: {err} (retry in {delay:.0f}s)")
            return False
        try:
            await self.attach(address, orphe)
        except Exception as exc:
            await self.release_unit(address, orphe)
            delay = self._backoff(address, f"setup: {type(exc).__name__}: {exc}", attempt)
            print(f"  x {unit_label(address)}: setup failed "
                  f"{type(exc).__name__}: {exc} (retry in {delay:.0f}s)")
            return False
        self.orphes[address] = orphe
        self.retry[address] = {"attempts": 0, "next": 0.0, "error": None}
        STORE.set_retry(address, 0, None, None)
        if attempt > 1:
            print(f"  + {unit_label(address)} back after {attempt} attempt(s)")
        return True

    async def scan_more(self):
        """Refresh the advertisement list for units that are not up yet."""
        missing = self.args.expected - len(self.orphes)
        if missing <= 0:
            return False
        now = time.monotonic()
        if now - self._last_scan < SCAN_MIN_INTERVAL:
            return False
        self._last_scan = now
        window = CAMERA_BUSY_SCAN_SEC if self._camera_streaming() else self.args.timeout
        print(f"  scanning {window:.0f}s for {missing} missing unit(s) ...")
        scanned = await scan_for_devices(missing, window)
        new = {a: m for a, m in scanned.items() if a not in self.candidates}
        if new:
            self.candidates.update(new)
        # refresh the cached BLEDevice objects of units we already know about
        for address, meta in scanned.items():
            if address in self.candidates:
                self.candidates[address].update(meta)
        if not scanned:
            print("  nothing advertising (press the button on the unit to wake it)")
        return bool(new)

    async def run(self):
        """Keep both units up.

        Every fix here exists because of a real failure mode:

        * a unit that drops must have its link released, or the OS keeps it and
          the shoe stops advertising for good (see `release_unit`);
        * retries are per unit with backoff, so one sleeping shoe cannot starve
          the other one's attempts or keep the radio busy forever;
        * scanning is rate limited and disabled during a take, because an active
          scan costs the camera about half its frame rate.
        """
        while True:
            # 1) teardown first: give the link back before anything tries to use it
            for address in [a for a, o in self.orphes.items() if not o.is_connected()]:
                orphe = self.orphes.pop(address)
                print(f"  ! {unit_label(address)} dropped - releasing the link")
                await self.release_unit(address, orphe)
                self._backoff(address, "link dropped", 1)

            # 2) connect whatever is due, one unit at a time
            now = time.monotonic()
            tried = False
            for address in list(self.candidates):
                if address in self.orphes or len(self.orphes) >= self.args.expected:
                    continue
                state = self.retry.get(address)
                if state and now < state["next"]:
                    continue
                tried = True
                await self.connect_and_attach(address)

            # 3) nothing connected and nothing was tried: refresh advertisements
            missing = self.args.expected - len(self.orphes)
            if missing > 0 and not recording() and (not tried or not self.orphes):
                await self.scan_more()

            await asyncio.sleep(MONITOR_SEC)

    async def shutdown(self):
        for addr, orphe in list(self.orphes.items()):
            try:
                if orphe.is_connected():
                    await orphe.stop_sensor_values_notification()
                    await orphe.disconnect()
                print(f"  - {unit_label(addr)} disconnected")
            except Exception as exc:
                print(f"  ! {unit_label(addr)}: {type(exc).__name__}: {exc}")
        self.orphes.clear()


async def sample_rate_task(hub):
    """Turn the sample counter into a per-unit Hz figure once a second."""
    last = {}
    while True:
        await asyncio.sleep(1.0)
        snap = STORE.snapshot()
        now = time.monotonic()
        for unit in snap["units"]:
            addr = unit["address"]
            prev_count, prev_t = last.get(addr, (unit["samples"], now))
            dt = now - prev_t
            rate = (unit["samples"] - prev_count) / dt if dt > 0 else 0.0
            STORE.set_rate(addr, rate)
            last[addr] = (unit["samples"], now)


def rssi_reader(orphe):
    """Return the backend object that can report RSSI, or None.

    bleak 3.x keeps `get_rssi()` on the platform backend, not on BleakClient
    (only some backends implement it; CoreBluetooth does, BlueZ does not).
    """
    backend = getattr(orphe.client, "_backend", None)
    if backend is not None and hasattr(backend, "get_rssi"):
        return backend
    return None


async def rssi_task(hub):
    """Refresh the link RSSI of each connected unit."""
    while True:
        await asyncio.sleep(RSSI_INTERVAL)
        for addr, orphe in list(hub.orphes.items()):
            backend = rssi_reader(orphe)
            if backend is None or not orphe.is_connected():
                continue
            try:
                STORE.set_rssi(addr, await backend.get_rssi())
            except Exception:
                pass  # link gone between the check and the read


async def device_info_task(hub):
    """Re-read the device-information block (battery drifts while streaming)."""
    while True:
        await asyncio.sleep(DEVICE_INFO_INTERVAL)
        for addr, orphe in list(hub.orphes.items()):
            try:
                if orphe.is_connected():
                    info = await orphe.read_device_information()
                    STORE.set_device_info(addr, info)
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# camera
# --------------------------------------------------------------------------- #
# The preview backend lives in camera.py: the page picks a device by its
# AVFoundation uniqueID (Scan -> connect), the backend selects a cheap format and
# reopens itself if frames stop arriving. OpenCV alone could not choose a device
# or a format. `list_cameras()` is imported at the top with the rest.
CAMERA = None


# --------------------------------------------------------------------------- #
# recording
# --------------------------------------------------------------------------- #
async def sync_marker(rec, blinks=3, period=0.35):
    """Blink every LED together and remember when it happened.

    This is the only hardware-level proof that the IMU clock fit and the camera
    clock fit describe the same instant: the flashes are visible in the video
    and their host times are in `sync/markers.json`.
    """
    orphes = list(HUB.orphes.values()) if HUB is not None else []
    for orphe in orphes:
        try:
            await orphe.set_led_brightness(255)
        except Exception:
            pass
    for _ in range(blinks):
        for orphe in orphes:
            try:
                await orphe.set_led(1, 0)
            except Exception:
                pass
        rec.add_marker("on", rec.elapsed_s() * 1000.0)
        await asyncio.sleep(period)
        for orphe in orphes:
            try:
                await orphe.set_led(0, 0)
            except Exception:
                pass
        rec.add_marker("off", rec.elapsed_s() * 1000.0)
        await asyncio.sleep(period)


def camera_for_take(cam):
    """Whether this take gets video, and why not.

    A take is IMU first: the units are the measurement, the video is context. A
    camera that is closed, absent, asleep or below 1080p60 therefore does **not**
    block the take - it only means no video goes into it, and both the page and
    `meta.json` say so in words. Refusing the whole take because a phone was asleep
    threw away the data that was actually being measured.

    Returns `(include_camera, warnings)`. The one case that keeps a *streaming*
    camera out is a rate below 75% of the target: a "1080p60" file that is really
    33 fps is the silent dataset damage this file keeps guarding against (a BLE
    scan is what drags it down).
    """
    if cam is None:
        return False, ["camera disabled (--no-camera) - sensor-only take"]
    if not cam["ok"]:
        why = cam.get("error") or cam.get("hint") or "no frames"
        return False, [f"camera not ready ({why}) - sensor-only take"]
    if cam["width"] < 1920 or cam["height"] < 1080:
        return False, [f"camera is {cam['width']}x{cam['height']}, not 1920x1080 "
                       "- sensor-only take"]
    if cam["fps"] and cam["fps"] < cam["target_fps"] * 0.75:
        return False, [f"camera at {cam['fps']:.0f} fps (target "
                       f"{cam['target_fps']}) - sensor-only take"]
    return True, []


async def start_recording(name="", note="", hz=None):
    """Open a take: IMU always, video when the camera is actually ready."""
    global RECORDER
    if recording():
        return {"ok": False, "error": "already recording"}
    if HUB is None:
        return {"ok": False, "error": "server not ready"}

    cam = CAMERA.status() if CAMERA is not None else None
    video, warnings = camera_for_take(cam)

    units = {}
    for address in HUB.orphes:
        info = HUB.infos.get(address)
        if info is not None:
            units[address] = {"label": unit_label(address),
                              "number": unit_number(address), "info": info}
    if not units:
        return {"ok": False, "error": "no sensor unit has device information yet"}

    if EXPECTED_UNITS and len(units) < EXPECTED_UNITS:
        warnings.append(f"only {len(units)}/{EXPECTED_UNITS} unit(s) connected")
    if video and cam["fps"] and cam["fps"] < cam["target_fps"] - 6:
        warnings.append(f"camera measured {cam['fps']:.0f} fps, target {cam['target_fps']}")

    rec = SessionRecorder(root=RECORD_ROOT, hz=hz or NOMINAL_HZ,
                          hex_packets=not HUB.args.no_hex,
                          max_seconds=HUB.args.max_seconds, note=note)
    rec.warning = "; ".join(warnings) or None
    try:
        rec.start(units, camera=CAMERA if video else None, name=name)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    RECORDER = rec
    print(f"\n  record -> {rec.dir}  ({rec.hz:g} Hz grid, {len(units)} unit(s), "
          f"hex={'on' if rec.hex_packets else 'off'}, "
          f"video={'on' if video else 'OFF (sensor-only)'})")
    if rec.warning:
        print(f"  ! {rec.warning}")
    print("  relative.csv is being written at 10 Hz (offset/total/axis/bias)")
    await sync_marker(rec, blinks=3)   # start markers end up inside the video
    return {"ok": True, "session": rec.status()}


async def stop_recording():
    global RECORDER
    rec = RECORDER
    if rec is None or not rec.recording:
        return {"ok": False, "error": "not recording"}
    await sync_marker(rec, blinks=1)   # end marker: measures clock drift over the take
    status = rec.stop()
    print(f"  record stopped: {status['dir']}")
    for unit in status["units"]:
        print(f"    {unit['label']}: {unit['samples']} samples "
              f"({unit['measured_hz']} Hz), grid {unit['grid_rows']}/{unit['grid_expected']} "
              f"rows, loss events {unit['packet_loss_events']}")
    video = status.get("video") or {}
    if video:
        print(f"    video: {video.get('frames')} frames "
              f"{video.get('width')}x{video.get('height')} "
              f"{video.get('measured_fps')} fps, {video.get('bytes', 0) / 1e6:.0f} MB, "
              f"duration {video.get('verified_duration_s')} s")
    else:
        print("    video: none (sensor-only take)")
        if video.get("error"):
            print(f"    ! video: {video['error']}")
    rel = status.get("relative") or {}
    if rel:
        print(f"    relative.csv: {rel.get('rows')} rows "
              f"({rel.get('ok_rows')} with a number, {rel.get('stale_rows')} stale), "
              f"max pair skew {rel.get('max_skew_ms')} ms")
    return {"ok": True, "session": status}


def record_status():
    return RECORDER.status() if RECORDER is not None else None


def calibration_inputs():
    """What `CalibrationSession.sample()` needs, or None when a unit is missing.

    The reference pose and the axis are stored in the *corrected* frame (the same
    one the panel shows), so a calibration applied later restores exactly the state
    it was measured in - hence `psi` travels with it.
    """
    rel, psi, ok = RELATIVE.current()
    if not ok or rel is None:
        return None
    units = STORE.relative_inputs((PROXIMAL_UNIT, DISTAL_UNIT))
    out = {}
    for number, unit in units.items():
        if unit["quat_age_s"] is None or unit["quat_age_s"] > STALE_SEC:
            return None
        out[number] = {
            "label": unit["label"],
            "quat": AN.quat_from_csv(*unit["quat"]),
            "acc": unit["acc"],
            "gyro": unit["gyro"],
            "age_ms": round(unit["quat_age_s"] * 1e3, 1),
        }
    if len(out) != 2:
        return None
    return {"ok": True, "units": out, "rel": rel, "psi": psi}


async def calibration_task():
    """Feed the calibration session while a step is collecting."""
    while True:
        await asyncio.sleep(CALIB_TASK_SEC)
        try:
            CALIB.sample(calibration_inputs())
        except Exception as exc:
            print(f"  ! calibration: {type(exc).__name__}: {exc}")


async def relative_task():
    """Sample the relative orientation at 10 Hz (cheap: ~50 float ops).

    While a take is open every sample also goes into `<take>/relative.csv`, so the
    number on the page is in the dataset with the same `host_ms` as the IMU rows
    and the video frames - not just "what the screen showed at the time".
    """
    while True:
        await asyncio.sleep(REL_TASK_SEC)
        try:
            block = RELATIVE.update(STORE)
        except Exception as exc:      # never take the dashboard down for this
            print(f"  ! relative: {type(exc).__name__}: {exc}")
            with RELATIVE._lock:
                RELATIVE._block = {"ok": False,
                                   "reason": f"{type(exc).__name__}: {exc}"}
            continue
        rec = RECORDER
        if rec is not None and rec.recording:
            try:
                rec.write_relative(block)
            except Exception as exc:  # a full disk must not stop the preview
                print(f"  ! relative.csv: {type(exc).__name__}: {exc}")


def full_snapshot():
    """What the page gets: sensor state, the take in progress, the mounting check."""
    snap = STORE.snapshot()
    snap["record"] = record_status()
    snap["relative"] = RELATIVE.snapshot()
    return snap


def parse_query(path):
    query = path.split("?", 1)[1] if "?" in path else ""
    out = {}
    for part in query.split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        out[unquote(key)] = unquote(value)
    return out


async def record_task():
    """Flush the open CSVs once a second and honour --max-seconds."""
    while True:
        await asyncio.sleep(1.0)
        rec = RECORDER
        if rec is None or not rec.recording:
            continue
        try:
            rec.flush()
        except Exception:
            pass
        if rec.overrun():
            print("  record: --max-seconds reached, stopping the take")
            await stop_recording()


# --------------------------------------------------------------------------- #
# HTTP side
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "OrpheDashboard/1.1"

    def log_message(self, fmt, *args):  # keep the console readable
        if args and str(args[0]).startswith(("4", "5")):
            sys.stderr.write("http: " + fmt % args + "\n")

    def send_page(self, path, plain=False):
        try:
            body = path.read_bytes()
        except OSError as exc:
            self.send_error(500, f"cannot read {path.name}: {exc}")
            return
        ctype = "text/plain; charset=utf-8" if plain else "text/html; charset=utf-8"
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self.send_page(PAGE_PATH)
        elif path in ("/notes", "/notes.html"):
            self.send_page(NOTES_PATH)
        elif path in ("/columns", "/columns.html", "/CSV_COLUMNS.md"):
            self.send_page(COLUMNS_PATH, plain=True)
        elif path == "/config":
            body = json.dumps({
                "nominal_hz": NOMINAL_HZ,
                "expected_units": EXPECTED_UNITS,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path.startswith("/docs/"):
            self.send_docs(path[len("/docs/"):])
        elif path == "/events":
            self.stream_events()
        elif path == "/stream.mjpg":
            self.stream_camera()
        elif path == "/frame.jpg":
            self.send_frame()
        elif path == "/reconnect":
            self.handle_reconnect()
        elif path == "/record/start":
            self.handle_record("start")
        elif path == "/record/stop":
            self.handle_record("stop")
        elif path in ("/record", "/record/status"):
            self.handle_record("status")
        elif path == "/camera":
            self.send_json(CAMERA.status() if CAMERA else {"ok": False,
                                                           "error": "camera disabled"})
        elif path == "/camera/devices":
            self.handle_camera_devices()
        elif path == "/camera/select":
            self.handle_camera_select()
        elif path == "/camera/connect":
            self.handle_camera_connect()
        elif path == "/camera/disconnect":
            self.handle_camera_disconnect()
        elif path in ("/calibrate", "/calibrate.html"):
            self.send_page(CALIB_PAGE)
        elif path == "/calib/state":
            self.handle_calibration("state")
        elif path == "/calib/start":
            self.handle_calibration("start")
        elif path == "/calib/stop":
            self.handle_calibration("stop")
        elif path == "/calib/reset":
            self.handle_calibration("reset")
        elif path == "/calib/save":
            self.handle_calibration("save")
        elif path == "/calib/apply":
            self.handle_calibration("apply")
        elif path == "/calib/list":
            self.handle_calibration("list")
        elif path == "/relative":
            self.send_json(RELATIVE.snapshot())
        elif path == "/relative/tare":
            self.send_json(RELATIVE.tare())
        elif path == "/relative/reset":
            self.send_json(RELATIVE.reset())
        elif path == "/snapshot":
            body = json.dumps(full_snapshot()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def handle_reconnect(self):
        """target = unit_1 | unit_2 | camera | all (also accepts an address)."""
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        target = ""
        for part in query.split("&"):
            if part.startswith("target="):
                target = part.split("=", 1)[1]

        if target == "camera":
            if CAMERA is None:
                self.send_json({"target": "camera", "ok": False,
                                "error": "camera disabled"})
                return
            if not CAMERA.restart():
                self.send_json({"target": "camera", "ok": False,
                                "error": "camera is disconnected - press เชื่อมต่อ "
                                         "on the camera card"})
                return
            self.send_json({"target": "camera", "ok": True, "error": None})
            return

        if HUB is None or LOOP is None:
            self.send_json({"target": target, "ok": False,
                            "error": "server not ready"})
            return

        # resolve the label to an address (unit_1 / unit_2 / raw address / all)
        wanted = []
        if target in ("", "all"):
            wanted = [a for a in HUB.candidates]
        else:
            for addr in HUB.candidates:
                if target in (addr, unit_label(addr)):
                    wanted.append(addr)
        if not wanted:
            self.send_json({"target": target, "ok": False,
                            "error": f"unknown target {target!r}"})
            return

        results = []
        for addr in wanted:
            future = asyncio.run_coroutine_threadsafe(HUB.reconnect(addr), LOOP)
            try:
                results.append(future.result(timeout=40))
            except Exception as exc:
                results.append({"target": unit_label(addr), "ok": False,
                                "error": f"{type(exc).__name__}: {exc}"})
        if target == "camera" or (target in ("", "all") and CAMERA is not None):
            CAMERA.restart()
        self.send_json({"ok": all(r["ok"] for r in results), "results": results})

    def send_docs(self, name):
        """Serve a file from docs/ as plain text (`/docs/CALIBRATION.md`).

        Resolved and checked to stay inside docs/, and limited to text files: a
        documentation route is not a file server.
        """
        name = unquote(name)
        target = (DOCS_DIR / name).resolve()
        if (not name or not target.is_file()
                or not target.is_relative_to(DOCS_DIR.resolve())
                or target.suffix not in (".md", ".txt")):
            self.send_error(404)
            return
        self.send_page(target, plain=True)

    def handle_calibration(self, action):
        """Guided calibration: the page's four buttons plus save/apply."""
        params = parse_query(self.path)
        if action == "state":
            block = CALIB.block()
            block["inputs_ok"] = calibration_inputs() is not None
            block["profiles"] = CAL.profiles(CALIB_DIR)
            self.send_json(block)
            return
        if action == "start":
            self.send_json(CALIB.start(params.get("step", "")))
            return
        if action == "stop":
            self.send_json(CALIB.stop())
            return
        if action == "reset":
            CALIB.reset()
            self.send_json({"ok": True})
            return
        if action == "list":
            self.send_json({"profiles": CAL.profiles(CALIB_DIR)})
            return
        if action == "save":
            profile = params.get("profile", "")
            payload = CALIB.payload()
            if not payload.get("ok", True):
                self.send_json(payload)
                return
            payload["profile"] = profile
            try:
                path = CAL.save(CALIB_DIR, payload)
            except (ValueError, OSError) as exc:
                self.send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return
            CALIB._profile = payload["profile"]
            print(f"  calibration: saved {path}")
            self.send_json({"ok": True, "profile": payload["profile"],
                            "path": str(path)})
            return
        if action == "apply":
            name = params.get("profile") or CALIB._profile
            try:
                payload = CAL.load(CALIB_DIR, name)
            except (FileNotFoundError, ValueError) as exc:
                self.send_json({"ok": False, "error": str(exc)})
                return
            result = CAL.apply(RELATIVE, payload)
            if result.get("ok"):
                print(f"  calibration: applied {name} "
                      f"(bias locked, axis restored, reference re-tared)")
            self.send_json(result)
            return
        self.send_json({"ok": False, "error": f"unknown action {action!r}"})

    def handle_camera_connect(self):
        """GET /camera/connect - open the pinned camera (or say what is missing).

        Separate from /camera/select on purpose: "use the camera I already pinned"
        and "pin this other camera" are different decisions, and the page needs the
        first one after ตัดการเชื่อมต่อ without re-scanning the device list.
        """
        if CAMERA is None:
            self.send_json({"ok": False, "error": "camera disabled (--no-camera)"})
            return
        status = CAMERA.connect()
        connected = status["connected"] and not status["needs_selection"]
        self.send_json({
            "ok": connected,
            "connected": status["connected"],
            "needs_selection": status["needs_selection"],
            "selected_uid": status["selected_uid"],
            "selected_name": status["selected_name"],
            "error": None if connected else (
                "no camera selected - press Scan, pick the device, then connect"
                if status["needs_selection"] else status.get("error")),
        })

    def handle_camera_disconnect(self):
        """GET /camera/disconnect - close the session, keep the pinned device.

        Refused while a take is open: the take gate promises video for the whole
        session, so silently ending it mid-recording is the kind of quiet damage
        this codebase refuses elsewhere.
        """
        if CAMERA is None:
            self.send_json({"ok": False, "error": "camera disabled (--no-camera)"})
            return
        if recording():
            self.send_json({"ok": False,
                            "error": "a take is recording - stop the take first "
                                     "(its video would end here)"})
            return
        status = CAMERA.disconnect()
        status["ok"] = True
        self.send_json(status)

    def handle_camera_devices(self):
        """GET /camera/devices - a fresh look at what AVFoundation exposes.

        Instant and side-effect free: macOS has already decided which iPhones are
        visible (same Apple ID, nearby, awake), so this is just that list plus the
        uid the page can pin. Nothing is opened here.
        """
        devices = list_cameras()
        selected = CAMERA.target_uid if CAMERA is not None else None
        for dev in devices:
            dev["selected"] = dev["uid"] == selected
        self.send_json({
            "devices": devices,
            "selected_uid": selected,
            "selected_name": CAMERA.selected_name if CAMERA is not None else None,
            "needs_selection": CAMERA.needs_selection() if CAMERA is not None else True,
            "connected": bool(CAMERA and CAMERA.want_open),
        })

    def handle_camera_select(self):
        """GET /camera/select?uid=<uniqueID>[&name=<label>] - pin or clear.

        An empty uid deselects and closes the session. A uid that is not in the
        current list is rejected instead of stored: that is the difference between
        "the phone is asleep" (keeps retrying) and "the page is stale" (rescan).
        """
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = {}
        for part in query.split("&"):
            if "=" in part:
                key, value = part.split("=", 1)
                params[unquote(key)] = unquote(value)
        if CAMERA is None:
            self.send_json({"ok": False, "error": "camera disabled (--no-camera)"})
            return
        uid = (params.get("uid") or "").strip()
        name = params.get("name") or None
        if uid:
            present = {d["uid"]: d for d in list_cameras()}
            if uid not in present:
                self.send_json({"ok": False,
                                "error": "that camera is no longer in the list - "
                                         "press Scan again",
                                "devices": list(present.values())})
                return
            name = name or present[uid]["name"]
        CAMERA.set_target(uid or None, name)
        print(f"  camera: {'selected ' + str(name) if uid else 'selection cleared'} "
              f"({CAMERA.target_uid or 'none'})")
        self.send_json({"ok": True,
                        "selected_uid": CAMERA.target_uid,
                        "selected_name": CAMERA.selected_name,
                        "needs_selection": CAMERA.needs_selection()})

    def send_json(self, payload):
        body = json.dumps(payload).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser closed the tab mid-request; not our problem

    def handle_record(self, action):
        """start | stop | status, driven by the two buttons on the page."""
        if action == "status":
            self.send_json(record_status() or {"recording": False})
            return
        if LOOP is None:
            self.send_json({"ok": False, "error": "server not ready"})
            return
        params = parse_query(self.path)
        if action == "start":
            hz = None
            if params.get("hz"):
                try:
                    hz = float(params["hz"])
                except ValueError:
                    hz = None
            coro = start_recording(params.get("name", ""),
                                   params.get("note", ""), hz)
        else:
            coro = stop_recording()
        future = asyncio.run_coroutine_threadsafe(coro, LOOP)
        try:
            self.send_json(future.result(timeout=45))
        except Exception as exc:
            self.send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def send_frame(self):
        if CAMERA is None:
            self.send_error(503, "camera disabled (--no-camera)")
            return
        # Closed on purpose: answer now instead of waiting 5 s for a frame that
        # is never coming (the page stops asking, but curl/VLC may not).
        if not CAMERA.want_open:
            self.send_error(503, "camera disconnected")
            return
        deadline = time.monotonic() + 5.0
        while not CAMERA.ok and CAMERA.error is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if not CAMERA.ok:
            self.send_error(503, CAMERA.error or "camera not available")
            return
        _, blob = CAMERA.wait_frame(-1, timeout=2.0)
        if blob is None:
            self.send_error(503, "no frame yet")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(blob)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(blob)

    def stream_camera(self):
        """MJPEG preview: an <img src="/stream.mjpg"> renders this natively."""
        if CAMERA is None:
            self.send_error(503, "camera disabled (--no-camera)")
            return
        # the camera device takes a moment to open; do not fail the first <img>
        # Closed on purpose: answer now instead of waiting 5 s for a frame that
        # is never coming (the page stops asking, but curl/VLC may not).
        if not CAMERA.want_open:
            self.send_error(503, "camera disconnected")
            return
        deadline = time.monotonic() + 5.0
        while not CAMERA.ok and CAMERA.error is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if not CAMERA.ok:
            self.send_error(503, CAMERA.error or "camera not available")
            return
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        last = -1
        try:
            while not SERVER_STOPPING.is_set():
                seq, blob = CAMERA.wait_frame(last, timeout=2.0)
                if blob is None or seq == last:
                    if not CAMERA.ok:
                        break
                    continue
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n")
                self.wfile.write(f"Content-Length: {len(blob)}\r\n\r\n".encode())
                self.wfile.write(blob)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                last = seq
        except (BrokenPipeError, ConnectionResetError):
            pass

    def stream_events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        last_v = -1
        last_t = 0.0
        try:
            self.wfile.write(b"retry: 1000\n\n")
            self.wfile.flush()
            while not SERVER_STOPPING.is_set():
                v = STORE.version()
                now = time.monotonic()
                if v != last_v and now - last_t >= PUSH_MIN_INTERVAL:
                    payload = json.dumps(full_snapshot()).encode()
                    self.wfile.write(b"data: " + payload + b"\n\n")
                    self.wfile.flush()
                    last_v, last_t = v, now
                else:
                    time.sleep(0.01)
        except (BrokenPipeError, ConnectionResetError):
            pass


SERVER_STOPPING = threading.Event()

# Set in run(); the HTTP threads hand work back to the asyncio loop through it.
LOOP = None
HUB = None

# Filled in by run() before the server starts; read by Handler for /config.
NOMINAL_HZ = DEFAULT_NOMINAL_HZ
EXPECTED_UNITS = DEFAULT_UNITS


def start_server(port):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
async def run(args):
    global NOMINAL_HZ, EXPECTED_UNITS, LOOP, HUB, RECORD_ROOT
    NOMINAL_HZ = args.hz
    EXPECTED_UNITS = args.expected
    RECORD_ROOT = Path(args.out).expanduser()

    for page in (PAGE_PATH, NOTES_PATH):
        if not page.exists():
            print(f"missing page: {page}")
            return 1

    httpd = start_server(args.port)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Serving {url}  (page: {PAGE_PATH.name}, nominal {args.hz} Hz)")
    print(f"Expecting {args.expected} unit(s); takes land in {RECORD_ROOT}")
    print("Ctrl+C to stop.\n")
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    global CAMERA
    if args.no_camera:
        print("Camera preview disabled (--no-camera).")
    else:
        CAMERA = CameraSource(name_hint=args.camera_name,
                              uid=args.camera_uid,
                              max_width=args.camera_width,
                              quality=args.camera_quality,
                              capture_width=args.camera_capture_width,
                              capture_height=args.camera_capture_height,
                              fps=args.camera_fps,
                              preview_fps=args.camera_preview_fps,
                              allow_fallback=args.camera_fallback,
                              connect=args.camera_autoconnect,
                              video_bitrate=int(args.video_bitrate * 1e6))
        CAMERA.start()

    # Give the camera the radio first. Measured: whichever side grabs it first
    # wins for the whole session - camera first = 60 fps, BLE first = the camera
    # stays at 30 fps no matter how often the format is re-asserted.
    if CAMERA is not None:
        if not CAMERA.want_open:
            print("  camera: closed - nothing is opened until you press "
                  "เชื่อมต่อ on the camera card (--camera-autoconnect to skip)")
        deadline = time.monotonic() + 6.0
        while (CAMERA.want_open and time.monotonic() < deadline
               and not CAMERA.ok and CAMERA.error is None):
            await asyncio.sleep(0.25)
        if CAMERA.want_open and CAMERA.needs_selection():
            print("  camera: not selected yet - press Scan on the camera card "
                  "and pick the device")
        elif CAMERA.want_open:
            state = "open" if CAMERA.ok else (CAMERA.error or "not available")
            print(f"  camera {state} before the sensors connect")

    LOOP = asyncio.get_running_loop()
    hub = HUB = Hub(args)
    tasks = [
        asyncio.create_task(hub.run()),
        asyncio.create_task(sample_rate_task(hub)),
        asyncio.create_task(rssi_task(hub)),
        asyncio.create_task(device_info_task(hub)),
        asyncio.create_task(record_task()),
        asyncio.create_task(relative_task()),
        asyncio.create_task(calibration_task()),
    ]

    # Cooperative shutdown: Ctrl+C sets an event instead of cancelling this
    # task, so the awaits in the cleanup path are not instantly re-cancelled
    # (which would skip stop_notify/disconnect on the units).
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    try:
        await stop.wait()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        print("\nShutting down ...")
        SERVER_STOPPING.set()
        if recording():
            # close the take before the links go away, so the end marker is real
            try:
                await stop_recording()
            except Exception as exc:
                print(f"  ! could not close the take cleanly: {exc}")
        if CAMERA is not None:
            CAMERA.stop()
        await hub.shutdown()
        httpd.shutdown()
        httpd.server_close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Live web dashboard for the ORPHE CORE units.")
    parser.add_argument("-n", "--expected", type=int, default=DEFAULT_UNITS,
                        help=f"how many units to stream (default: {DEFAULT_UNITS})")
    parser.add_argument("-t", "--timeout", type=float, default=20.0,
                        help="scan window per retry in seconds (default: 20)")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT,
                        help=f"HTTP port (default: {DEFAULT_PORT})")
    parser.add_argument("--hz", type=float, default=DEFAULT_NOMINAL_HZ,
                        help="static nominal sample rate shown in the UI "
                             f"(default: {DEFAULT_NOMINAL_HZ})")
    parser.add_argument("--camera-uid", default=DEFAULT_CAMERA_UID,
                        help="AVFoundation uniqueID of the camera to pin. Pinning "
                             "does not open it - press เชื่อมต่อ on the page, or "
                             "add --camera-autoconnect (list uids with "
                             "`.venv/bin/python active/camera.py --list`)")
    parser.add_argument("--camera-autoconnect", action="store_true",
                        default=CAMERA_AUTOCONNECT,
                        help="open the pinned camera at startup instead of waiting "
                             "for เชื่อมต่อ on the page (default: stay closed)")
    parser.add_argument("--camera-name", default=DEFAULT_CAMERA_NAME,
                        help="old substring match on the device name or model id "
                             "(e.g. iPhone matches iPhone14,5); off by default - "
                             "the page's Scan picker is the normal way to choose")
    parser.add_argument("--camera-capture-width", type=int, default=1920,
                        help="max capture format width (default: 1920)")
    parser.add_argument("--camera-capture-height", type=int, default=1080,
                        help="max capture format height (default: 1080)")
    parser.add_argument("--camera-fps", type=int, default=60,
                        help="frame rate to ask the camera for; the iPhone can do "
                             "1080p60 (default: 60)")
    parser.add_argument("--camera-preview-fps", type=int, default=30,
                        help="JPEG-encode rate for the browser preview, which is "
                             "cheaper than the capture rate (default: 30)")
    parser.add_argument("--camera-width", type=int, default=CAMERA_MAX_WIDTH,
                        help="downscale the preview to this width "
                             f"(default: {CAMERA_MAX_WIDTH}); lower = less CPU")
    parser.add_argument("--camera-quality", type=int, default=CAMERA_JPEG_QUALITY,
                        help=f"JPEG quality of the preview (default: {CAMERA_JPEG_QUALITY})")
    parser.add_argument("--out", default=str(SESSION_ROOT),
                        help=f"where takes are written (default: {SESSION_ROOT})")
    parser.add_argument("--max-seconds", type=float, default=0.0,
                        help="safety stop for a take in seconds; 0 = no limit (default: 0)")
    parser.add_argument("--no-hex", action="store_true",
                        help="skip packets/*.csv (the raw BLE payloads kept for auditing)")
    parser.add_argument("--video-bitrate", type=float, default=VIDEO_BITRATE_MBPS,
                        help="recorded video bitrate in Mbit/s "
                             f"(default: {VIDEO_BITRATE_MBPS})")
    parser.add_argument("--camera-fallback", action="store_true",
                        help="allow another camera when the requested one is "
                             "missing (default: refuse - better to show nothing "
                             "than the wrong camera)")
    parser.add_argument("--no-camera", action="store_true",
                        help="run without the camera preview")
    parser.add_argument("--led", action="store_true",
                        help="light each unit's LED while streaming")
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open the browser automatically")
    args = parser.parse_args(argv)
    if args.expected < 1:
        parser.error("--expected must be >= 1")
    if args.hz <= 0:
        parser.error("--hz must be > 0")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("Ctrl+C - bye.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
