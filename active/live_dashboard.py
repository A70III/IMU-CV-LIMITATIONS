"""
Live web dashboard for the two ORPHE CORE units.

Streams accelerometer / gyroscope / quaternion values plus each unit's device
information into a browser page, in real time, over Server-Sent Events.

No new dependencies: the HTTP server is stdlib (`http.server`), the page is a
single embedded HTML string, and the BLE side reuses `legacy/orphe_core.py` via
`connect_two_devices.py` (registry, concurrent connect, robust scanning).

Usage
-----
    .venv/bin/python active/live_dashboard.py                 # both units, opens browser
    .venv/bin/python active/live_dashboard.py -n 1            # only one unit
    .venv/bin/python active/live_dashboard.py --port 9000 --no-browser
    .venv/bin/python active/live_dashboard.py --led           # light both LEDs while streaming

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
)
from orphe_core import Orphe  # noqa: E402

DEFAULT_PORT = 8765
DEFAULT_UNITS = 2
RETRY_SEC = 4.0            # how often the manager retries a missing unit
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
    def register(self, address, label, info, mtu):
        with self._lock:
            unit = self._units.setdefault(address, {})
            unit.update({
                "address": address,
                "label": label,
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
        STORE.register(address, label, info, orphe.client.mtu_size)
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

    async def scan_more(self):
        """Look for units that are not in the registry/cache yet."""
        missing = self.args.expected - len(self.orphes)
        if missing <= 0:
            return False
        scanned = await scan_for_devices(missing, self.args.timeout)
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
                    print(f"  {len(self.orphes)}/{self.args.expected} connected "
                          f"- retrying every {RETRY_SEC:.0f}s "
                          f"(press the button on the unit)")
                    await asyncio.sleep(RETRY_SEC)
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
# HTTP side
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "OrpheDashboard/1.1"

    def log_message(self, fmt, *args):  # keep the console readable
        if args and str(args[0]).startswith(("4", "5")):
            sys.stderr.write("http: " + fmt % args + "\n")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/events":
            self.stream_events()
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


def start_server(port):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


# --------------------------------------------------------------------------- #
# the page
# --------------------------------------------------------------------------- #
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ORPHE CORE live</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin: 0; padding: 22px 24px 40px; background: #f5f6f8; color: #1f2328;
         font: 14px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; }
  header { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap;
           margin-bottom: 18px; }
  h1 { font-size: 16px; margin: 0; font-weight: 700; letter-spacing: .03em; }
  #status { font-size: 12px; color: #57606a; }
  #status.live { color: #1a7f37; font-weight: 600; }
  #status.down { color: #cf222e; font-weight: 600; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(430px, 1fr));
          gap: 18px; align-items: start; }
  .card { background: #fff; border: 1px solid #d8dee4; border-radius: 10px;
          padding: 16px 18px; box-shadow: 0 1px 2px rgba(31,35,40,.06);
          transition: box-shadow .25s, border-color .25s; }
  .card.stale { border-color: #cf222e; box-shadow: 0 0 0 2px #ffcecb inset; }
  .card h2 { font-size: 13px; margin: 0 0 2px; letter-spacing: .07em;
             text-transform: uppercase; color: #1f2328; }
  .addr { font-size: 11px; color: #6e7781; margin-bottom: 10px; word-break: break-all; }
  .badges { display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; }
  .badge { font-size: 11px; padding: 2px 9px; border-radius: 999px;
           border: 1px solid #d0d7de; background: #f6f8fa; color: #57606a; }
  .badge.on { color: #116329; border-color: #a6e3b6; background: #dafbe1; }
  .badge.warn { color: #7d4e00; border-color: #f0c36d; background: #fff8c5; }
  .badge.off { color: #a40e26; border-color: #ff8182; background: #ffebe9; }
  section { border-top: 1px solid #eaeef2; padding-top: 10px; margin-top: 4px; }
  section:first-of-type { border-top: 0; padding-top: 0; }
  h3 { font-size: 11px; margin: 0 0 6px; letter-spacing: .08em;
       text-transform: uppercase; color: #6e7781; font-weight: 600; }
  .kv { display: grid; grid-template-columns: max-content 1fr;
        column-gap: 12px; row-gap: 2px; font-size: 12.5px; }
  .kv .k { color: #6e7781; }
  .kv .v { font-variant-numeric: tabular-nums; text-align: left; }
  .kv .v.num { color: #0550ae; }
  canvas { width: 100%; height: 108px; display: block; margin: 12px 0 6px;
           background: #fbfcfd; border: 1px solid #eaeef2; border-radius: 6px; }
  .legend { font-size: 11px; color: #6e7781; display: flex; gap: 14px; }
  .legend i { font-style: normal; }
  .wait { color: #6e7781; padding: 34px 0; }
  .drop-hot { color: #cf222e; font-weight: 600; }
</style>
</head>
<body>
<header>
  <h1>ORPHE CORE — live sensor stream</h1>
  <span id="status">connecting…</span>
</header>
<div id="grid" class="grid"></div>
<div id="wait" class="wait">Waiting for a unit — press its button to wake it.</div>
<script>
const HISTORY = 150;           // points kept per trace
const STALE_MS = 1500;
const cards = new Map();       // address -> {el, canvas, hist}

const grid = document.getElementById('grid');
const waitBox = document.getElementById('wait');
const statusEl = document.getElementById('status');

const FIELDS = [
  ['acc [g]', 'acc'], ['|acc|', 'amag'], ['gyro [°/s]', 'gyro'],
  ['quat w x y z', 'quat'], ['rate', 'rate'], ['samples', 'samples'],
  ['lost packets', 'lost'], ['link drops', 'drops'],
];
const DEV_FIELDS = [
  ['battery', 'battery'], ['LR · REC · auto-run', 'flags'],
  ['LED', 'led'], ['log H/L', 'log'], ['acc range', 'arange'],
  ['gyro range', 'grange'], ['MTU', 'mtu'], ['RSSI', 'rssi'],
];

function kv(rows) {
  return `<div class="kv">` + rows.map(([k, f]) =>
    `<span class="k">${k}</span><span class="v" data-f="${f}">—</span>`).join('') +
    `</div>`;
}

function buildCard(u) {
  const el = document.createElement('div');
  el.className = 'card';
  el.innerHTML = `
    <h2>${u.label}</h2>
    <div class="addr">${u.address}</div>
    <div class="badges">
      <span class="badge link">link</span>
      <span class="badge flow">flow</span>
      <span class="badge battery">battery</span>
    </div>
    <section><h3>sensors</h3>${kv(FIELDS)}</section>
    <canvas width="760" height="216"></canvas>
    <div class="legend"><i style="color:#0969da">acc x</i>
      <i style="color:#1a7f37">acc y</i><i style="color:#bc4c00">acc z</i></div>
    <section style="margin-top:12px"><h3>device information</h3>${kv(DEV_FIELDS)}</section>`;
  grid.appendChild(el);
  return { el, canvas: el.querySelector('canvas'), hist: { x: [], y: [], z: [] } };
}

function draw(card) {
  const c = card.canvas, ctx = c.getContext('2d');
  const w = c.width, h = c.height;
  ctx.clearRect(0, 0, w, h);
  const mid = h / 2;
  ctx.strokeStyle = '#eaeef2';
  ctx.beginPath(); ctx.moveTo(0, mid); ctx.lineTo(w, mid); ctx.stroke();
  ctx.beginPath(); ctx.moveTo(0, h / 4); ctx.lineTo(w, h / 4); ctx.stroke();
  ctx.beginPath(); ctx.moveTo(0, 3 * h / 4); ctx.lineTo(w, 3 * h / 4); ctx.stroke();

  // scale to the visible range so small movements stay readable
  let peak = 0.4;
  for (const k of ['x', 'y', 'z']) {
    for (const v of card.hist[k]) peak = Math.max(peak, Math.abs(v));
  }
  const scale = (h / 2 - 8) / peak;
  const colors = { x: '#0969da', y: '#1a7f37', z: '#bc4c00' };
  for (const k of ['x', 'y', 'z']) {
    const data = card.hist[k];
    if (data.length < 2) continue;
    ctx.strokeStyle = colors[k];
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    data.forEach((v, i) => {
      const px = (i / (HISTORY - 1)) * w;
      const py = mid - v * scale;
      i ? ctx.lineTo(px, py) : ctx.moveTo(px, py);
    });
    ctx.stroke();
  }
}

const fmt = (v, d = 2) => (v >= 0 ? ' ' : '') + v.toFixed(d);

function setField(el, name, text) {
  const node = el.querySelector(`[data-f="${name}"]`);
  if (node) node.textContent = text;
}

function render(snap) {
  waitBox.style.display = snap.units.length ? 'none' : 'block';

  for (const u of snap.units) {
    let card = cards.get(u.address);
    if (!card) { card = buildCard(u); cards.set(u.address, card); }
    const el = card.el;

    const stale = !u.connected || u.age_ms === null || u.age_ms > STALE_MS;
    el.classList.toggle('stale', stale);

    // sensors
    const [ax, ay, az] = u.acc;
    setField(el, 'acc', `${fmt(ax)}, ${fmt(ay)}, ${fmt(az)}`);
    setField(el, 'amag', Math.hypot(ax, ay, az).toFixed(3) + ' g');
    setField(el, 'gyro', u.gyro.map(v => fmt(v, 1)).join(', '));
    setField(el, 'quat', u.quat.map(v => v.toFixed(3)).join(' '));
    setField(el, 'rate', `${u.rate.toFixed(1)} Hz`);
    setField(el, 'samples', u.samples);
    setField(el, 'lost', u.lost);
    const drops = el.querySelector('[data-f="drops"]');
    drops.textContent = u.drops;
    drops.classList.toggle('drop-hot', u.drops > 0);

    // device information
    setField(el, 'battery', `${u.battery_text} (raw ${u.battery})`);
    setField(el, 'flags', `${u.lr} · ${u.rec} · ${u.auto_run}`);
    setField(el, 'led', u.led);
    setField(el, 'log', `${u.log_high} / ${u.log_low}`);
    setField(el, 'arange', u.acc_range === null ? '?' : `±${u.acc_range} g`);
    setField(el, 'grange', u.gyro_range === null ? '?' : `±${u.gyro_range} °/s`);
    setField(el, 'mtu', u.mtu);
    setField(el, 'rssi', u.rssi === null ? '—' : `${u.rssi} dBm`);

    // badges
    const link = el.querySelector('.link');
    link.className = 'badge link ' + (u.connected ? 'on' : 'off');
    link.textContent = u.connected ? 'link ok' : 'link down';
    const flow = el.querySelector('.flow');
    flow.className = 'badge flow ' + (stale ? 'off' : 'on');
    flow.textContent = stale ? 'no data' : 'streaming';
    const bat = el.querySelector('.battery');
    const bclass = u.battery_text === 'HIGH' ? 'on'
                 : u.battery_text === 'MID' ? 'warn' : 'off';
    bat.className = 'badge battery ' + bclass;
    bat.textContent = 'battery ' + u.battery_text;

    if (!stale) {
      card.hist.x.push(ax); card.hist.y.push(ay); card.hist.z.push(az);
      for (const k of ['x', 'y', 'z']) {
        if (card.hist[k].length > HISTORY) card.hist[k].shift();
      }
      draw(card);
    }
  }

  const live = snap.units.filter(u => u.connected && u.age_ms !== null
                                      && u.age_ms <= STALE_MS).length;
  const drops = snap.units.reduce((a, u) => a + u.drops, 0);
  statusEl.className = live ? 'live' : 'down';
  statusEl.textContent = live
    ? `${live}/${snap.units.length} streaming · ${drops} link drop(s) · up ${snap.uptime_s}s`
    : `no live data · ${drops} link drop(s) — press a unit's button`;
}

const es = new EventSource('/events');
es.onmessage = (e) => render(JSON.parse(e.data));
es.onerror = () => {
  statusEl.className = 'down';
  statusEl.textContent = 'server connection lost — retrying…';
};
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
async def run(args):
    httpd = start_server(args.port)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Serving {url}")
    print(f"Expecting {args.expected} unit(s); Ctrl+C to stop.\n")
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    hub = Hub(args)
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
    parser.add_argument("--led", action="store_true",
                        help="light each unit's LED while streaming")
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open the browser automatically")
    args = parser.parse_args(argv)
    if args.expected < 1:
        parser.error("--expected must be >= 1")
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
