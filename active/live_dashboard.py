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

Then open http://127.0.0.1:8765/ (it opens itself unless --no-browser).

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
import json
import signal
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ACTIVE_DIR = Path(__file__).resolve().parent
LEGACY_DIR = ACTIVE_DIR.parent / "legacy"
for _p in (ACTIVE_DIR, LEGACY_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from bleak.exc import BleakError  # noqa: E402

from connect_two_devices import (  # noqa: E402
    connect_one,
    known_devices,
    scan_for_devices,
    unit_label,
    unit_number,
)
from orphe_core import Orphe  # noqa: E402

DEFAULT_PORT = 8765
DEFAULT_UNITS = 2
DEFAULT_CAMERA_NAME = "iPhone"   # matched against the device name and model id
CAMERA_MAX_WIDTH = 960      # downscale before JPEG: the source is 1920 wide
CAMERA_JPEG_QUALITY = 70
# Static nominal sample rate used to scale the chart's time axis in the UI. It is
# a display setting, not something we push to the units: they stream at their own
# fixed rate (v3 = 4 samples per packet at ~50 packets/s = ~200 Hz).
DEFAULT_NOMINAL_HZ = 200
PAGE_PATH = ACTIVE_DIR / "dashboard.html"
NOTES_PATH = ACTIVE_DIR / "notes.html"
RETRY_SEC = 4.0            # how often the manager retries a missing unit
# BLE scanning and the Continuity Camera share the radio: measured, an active
# scan drags the iPhone from 60 fps down to ~32 fps. While the camera is live we
# therefore scan less often and for shorter windows.
CAMERA_BUSY_SCAN_SEC = 5.0
CAMERA_BUSY_RETRY_SEC = 15.0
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
                "samples": 0,
                "rate": 0.0,
                "lost": 0,
                "drops": 0,
                "rssi": None,
                "mtu": mtu,
                "last_seen": 0.0,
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
        self._write(address, "quat", (w, x, y, z))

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
                })
            return {
                "v": self._version,
                "uptime_s": round(now - self.started, 1),
                "units": sorted(units, key=lambda u: u["label"]),
            }

    def version(self):
        with self._lock:
            return self._version


STORE = Store()


# --------------------------------------------------------------------------- #
# BLE side
# --------------------------------------------------------------------------- #
class Hub:
    """Connects units, wires their callbacks into the store, keeps them alive."""

    def __init__(self, args):
        self.args = args
        self.orphes = {}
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
        STORE.register(address, label, unit_number(address), info,
                       orphe.client.mtu_size)
        STORE.set_connected(address, True)

        # SensorValuesData fires these once per sample; the v3 format packs four
        # samples per BLE packet and calls them four times, so counting samples
        # there would report 4x the real rate.
        orphe.set_got_converted_acc_callback(
            lambda acc: STORE.set_acc(address, acc.x, acc.y, acc.z))
        orphe.set_got_converted_gyro_callback(
            lambda gyro: STORE.set_gyro(address, gyro.x, gyro.y, gyro.z))
        orphe.set_got_quat_callback(
            lambda quat: STORE.set_quat(address, quat.w, quat.x, quat.y, quat.z))
        orphe.set_lost_data_callback(lambda prev, cur: STORE.note_loss(address))
        orphe.set_on_disconnect_callback(
            lambda: STORE.set_connected(address, False))

        if self.args.led:
            await orphe.set_led_brightness(255)
            await orphe.set_led(1, 0)

        await orphe.start_sensor_values_notification()
        acc_g = [2, 4, 8, 16][info.range.acc] if info.range.acc <= 3 else "?"
        gyro_dps = [250, 500, 1000, 2000][info.range.gyro] if info.range.gyro <= 3 else "?"
        print(f"  streaming {label} ({address}) LR={info.lr} "
              f"battery={BATTERY_TEXT.get(info.battery, info.battery)} "
              f"acc=±{acc_g}g gyro=±{gyro_dps}°/s")

    async def try_connect(self):
        """One reconnect pass. Returns True if anything new came up."""
        budget = self.args.expected - len(self.orphes)
        if budget <= 0:
            return False
        missing = {}
        for addr, meta in self.candidates.items():
            if addr in self.orphes:
                continue
            missing[addr] = meta
            if len(missing) >= budget:
                break
        if not missing:
            return False

        print(f"Connecting {len(missing)} unit(s) ...")
        results = await asyncio.gather(
            *(connect_one(addr, meta.get("device")) for addr, meta in missing.items()))

        got = False
        for addr, (orphe, err) in zip(missing, results):
            if orphe is None:
                print(f"  x {unit_label(addr)} {addr}: {err}")
                STORE.set_connected(addr, False)
                continue
            try:
                await self.attach(addr, orphe)
                self.orphes[addr] = orphe
                got = True
            except Exception as exc:
                print(f"  x {unit_label(addr)}: setup failed "
                      f"{type(exc).__name__}: {exc}")
                try:
                    await orphe.disconnect()
                except Exception:
                    pass
        return got

    async def connect_address(self, addr):
        """Attach one specific unit, regardless of how many are already up."""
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
        """Drop a unit (if attached) and connect it again from scratch."""
        label = unit_label(addr)
        print(f"  reconnect requested for {label}")
        orphe = self.orphes.pop(addr, None)
        if orphe is not None:
            try:
                await orphe.stop_sensor_values_notification()
            except Exception:
                pass
            try:
                await orphe.disconnect()
            except Exception:
                pass
        STORE.set_connected(addr, False)
        ok, err = await self.connect_address(addr)
        return {"target": label, "ok": ok, "error": err}

    def _camera_streaming(self):
        # Deliberately not keyed on the measured fps: scanning is what pushes the
        # camera down to ~30, so "only throttle once we see 40+" never triggers -
        # the scan keeps the measurement below the threshold forever.
        return CAMERA is not None and CAMERA.ok

    async def scan_more(self):
        """Look for units that are not in the registry/cache yet."""
        missing = self.args.expected - len(self.orphes)
        if missing <= 0:
            return False
        window = CAMERA_BUSY_SCAN_SEC if self._camera_streaming() else self.args.timeout
        scanned = await scan_for_devices(missing, window)
        new = {a: m for a, m in scanned.items() if a not in self.candidates}
        if new:
            self.candidates.update(new)
        # refresh the cached BLEDevice objects of units we already know about
        for addr, meta in scanned.items():
            if addr in self.candidates:
                self.candidates[addr].update(meta)
        return bool(new)

    async def run(self):
        while True:
            # drop units that disconnected underneath us
            for addr in [a for a, o in self.orphes.items() if not o.is_connected()]:
                print(f"  ! {unit_label(addr)} dropped")
                STORE.set_connected(addr, False)
                self.orphes.pop(addr, None)

            if len(self.orphes) < self.args.expected:
                progressed = await self.try_connect()
                if not progressed:
                    await self.scan_more()
                if len(self.orphes) < self.args.expected:
                    delay = (CAMERA_BUSY_RETRY_SEC if self._camera_streaming()
                             else RETRY_SEC)
                    print(f"  {len(self.orphes)}/{self.args.expected} connected "
                          f"- retrying every {delay:.0f}s "
                          f"(press the button on the unit)")
                    await asyncio.sleep(delay)
                    continue

            await asyncio.sleep(1.0)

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
# The preview backend lives in camera.py: it picks the device by name (the iPhone
# shows up as a Continuity Camera), selects a cheap format and reopens itself if
# frames stop arriving. OpenCV alone could not choose a device or a format.
from camera import CameraSource  # noqa: E402

CAMERA = None


# --------------------------------------------------------------------------- #
# HTTP side
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "OrpheDashboard/1.1"

    def log_message(self, fmt, *args):  # keep the console readable
        if args and str(args[0]).startswith(("4", "5")):
            sys.stderr.write("http: " + fmt % args + "\n")

    def send_page(self, path):
        try:
            body = path.read_bytes()
        except OSError as exc:
            self.send_error(500, f"cannot read {path.name}: {exc}")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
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
        elif path == "/events":
            self.stream_events()
        elif path == "/stream.mjpg":
            self.stream_camera()
        elif path == "/frame.jpg":
            self.send_frame()
        elif path == "/reconnect":
            self.handle_reconnect()
        elif path == "/camera":
            self.send_json(CAMERA.status() if CAMERA else {"ok": False,
                                                           "error": "camera disabled"})
        elif path == "/snapshot":
            body = json.dumps(STORE.snapshot()).encode()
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
            CAMERA.restart()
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

    def send_frame(self):
        if CAMERA is None:
            self.send_error(503, "camera disabled (--no-camera)")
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
                    payload = json.dumps(STORE.snapshot()).encode()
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
    global NOMINAL_HZ, EXPECTED_UNITS, LOOP, HUB
    NOMINAL_HZ = args.hz
    EXPECTED_UNITS = args.expected

    for page in (PAGE_PATH, NOTES_PATH):
        if not page.exists():
            print(f"missing page: {page}")
            return 1

    httpd = start_server(args.port)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Serving {url}  (page: {PAGE_PATH.name}, nominal {args.hz} Hz)")
    print(f"Expecting {args.expected} unit(s); Ctrl+C to stop.\n")
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    global CAMERA
    if args.no_camera:
        print("Camera preview disabled (--no-camera).")
    else:
        CAMERA = CameraSource(name_hint=args.camera_name,
                              max_width=args.camera_width,
                              quality=args.camera_quality,
                              capture_width=args.camera_capture_width,
                              capture_height=args.camera_capture_height,
                              fps=args.camera_fps,
                              preview_fps=args.camera_preview_fps,
                              allow_fallback=args.camera_fallback)
        CAMERA.start()

    # Give the camera the radio first. Measured: whichever side grabs it first
    # wins for the whole session - camera first = 60 fps, BLE first = the camera
    # stays at 30 fps no matter how often the format is re-asserted.
    if CAMERA is not None:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and not CAMERA.ok and CAMERA.error is None:
            await asyncio.sleep(0.25)
        state = "open" if CAMERA.ok else (CAMERA.error or "not available")
        print(f"  camera {state} before the sensors connect")

    LOOP = asyncio.get_running_loop()
    hub = HUB = Hub(args)
    tasks = [
        asyncio.create_task(hub.run()),
        asyncio.create_task(sample_rate_task(hub)),
        asyncio.create_task(rssi_task(hub)),
        asyncio.create_task(device_info_task(hub)),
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
    parser.add_argument("--camera-name", default=DEFAULT_CAMERA_NAME,
                        help="name or model id of the camera to preview; "
                             f"(default: {DEFAULT_CAMERA_NAME!r}, falls back to "
                             f"the first available camera)")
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
