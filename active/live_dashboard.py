"""
Live web dashboard for the two ORPHE CORE units.

Streams accelerometer / gyroscope / quaternion values from both units into a
browser page, in real time, over Server-Sent Events.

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

from connect_two_devices import (  # noqa: E402
    connect_one,
    known_devices,
    scan_for_devices,
    unit_label,
)
from bleak.exc import BleakError  # noqa: E402

from orphe_core import Orphe  # noqa: E402

DEFAULT_PORT = 8765
DEFAULT_UNITS = 2
RETRY_SEC = 4.0        # how often the manager retries a missing unit
STALE_SEC = 1.5        # UI marks a unit stale after this long without samples
PUSH_MIN_INTERVAL = 0.03   # cap SSE pushes at ~33 Hz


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
    def register(self, address, label, lr, acc_range, gyro_range):
        with self._lock:
            unit = self._units.setdefault(address, {})
            unit.update({
                "address": address,
                "label": label,
                "lr": lr,
                "acc_range": acc_range,
                "gyro_range": gyro_range,
                "connected": False,
                "acc": (0.0, 0.0, 0.0),
                "gyro": (0.0, 0.0, 0.0),
                "quat": (1.0, 0.0, 0.0, 0.0),
                "samples": 0,
                "rate": 0.0,
                "lost": 0,
                "last_seen": 0.0,
            })
            self._version += 1

    def set_connected(self, address, connected):
        with self._lock:
            if address in self._units:
                self._units[address]["connected"] = connected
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

    def mark_stale(self):
        """Force a version bump so clients redraw connection flags."""
        with self._lock:
            self._version += 1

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
                    "lr": unit["lr"],
                    "acc_range": [2, 4, 8, 16][unit["acc_range"]]
                    if 0 <= unit["acc_range"] <= 3 else None,
                    "gyro_range": [250, 500, 1000, 2000][unit["gyro_range"]]
                    if 0 <= unit["gyro_range"] <= 3 else None,
                    "connected": unit["connected"],
                    "acc": list(unit["acc"]),
                    "gyro": list(unit["gyro"]),
                    "quat": list(unit["quat"]),
                    "samples": unit["samples"],
                    "rate": round(unit["rate"], 1),
                    "lost": unit["lost"],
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
        STORE.register(address, label, info.lr,
                       info.range.acc % 4, info.range.gyro % 4)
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
        print(f"  streaming {label} ({address}) LR={info.lr} "
              f"acc_range={info.range.acc} gyro_range={info.range.gyro}")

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
        results = await asyncio.gather(*(connect_one(a) for a in missing))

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
        if not new:
            return False
        self.candidates.update(new)
        return True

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


# --------------------------------------------------------------------------- #
# HTTP side
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "OrpheDashboard/1.0"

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
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; padding: 20px; background: #0d1117; color: #e6edf3;
         font: 14px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace; }
  header { display: flex; align-items: baseline; gap: 14px; margin-bottom: 16px; }
  h1 { font-size: 16px; margin: 0; font-weight: 600; letter-spacing: .04em; }
  #status { font-size: 12px; color: #8b949e; }
  #status.live { color: #3fb950; }
  #status.down { color: #f85149; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 16px; }
  .card { background: #161b22; border: 1px solid #30363d; border-radius: 10px;
          padding: 14px 16px; transition: opacity .3s, border-color .3s; }
  .card.stale { opacity: .45; border-color: #f85149; }
  .card h2 { font-size: 13px; margin: 0 0 2px; letter-spacing: .06em; text-transform: uppercase; }
  .meta { font-size: 11px; color: #8b949e; margin-bottom: 10px; word-break: break-all; }
  .row { display: flex; justify-content: space-between; padding: 3px 0; }
  .row span:first-child { color: #8b949e; }
  .val { font-variant-numeric: tabular-nums; }
  canvas { width: 100%; height: 110px; display: block; margin: 10px 0 4px;
           background: #0d1117; border: 1px solid #21262d; border-radius: 6px; }
  .legend { font-size: 11px; color: #8b949e; display: flex; gap: 12px; }
  .legend i { font-style: normal; }
  .dots { display: flex; gap: 10px; }
  .badge { font-size: 11px; padding: 1px 7px; border-radius: 999px;
           border: 1px solid #30363d; color: #8b949e; }
  .badge.on { color: #3fb950; border-color: #238636; }
  .badge.off { color: #f85149; border-color: #da3633; }
  .wait { color: #8b949e; padding: 30px 0; }
</style>
</head>
<body>
<header>
  <h1>ORPHE CORE — live sensor stream</h1>
  <span id="status">connecting…</span>
</header>
<div id="grid" class="grid"></div>
<div id="wait" class="wait">Waiting for a unit. Wake it with its button.</div>
<script>
const HISTORY = 150;           // points kept per trace
const STALE_MS = 1500;
const cards = new Map();      // label -> {el, canvas, hist, lastSeen}

const grid = document.getElementById('grid');
const waitBox = document.getElementById('wait');
const statusEl = document.getElementById('status');

function buildCard(u) {
  const el = document.createElement('div');
  el.className = 'card';
  el.innerHTML = `
    <h2>${u.label}</h2>
    <div class="meta">${u.address}<br>
      LR=${u.lr} · acc ±${u.acc_range}g · gyro ±${u.gyro_range}°/s</div>
    <div class="dots">
      <span class="badge link">link</span>
      <span class="badge flow">flow</span>
    </div>
    <canvas width="760" height="220"></canvas>
    <div class="legend"><i style="color:#58a6ff">acc x</i>
      <i style="color:#3fb950">acc y</i><i style="color:#f0883e">acc z</i></div>
    <div class="row"><span>acc [g]</span><span class="val" data-f="acc">—</span></div>
    <div class="row"><span>|acc|</span><span class="val" data-f="amag">—</span></div>
    <div class="row"><span>gyro [°/s]</span><span class="val" data-f="gyro">—</span></div>
    <div class="row"><span>quat w x y z</span><span class="val" data-f="quat">—</span></div>
    <div class="row"><span>rate / samples</span><span class="val" data-f="rate">—</span></div>
    <div class="row"><span>lost packets</span><span class="val" data-f="lost">—</span></div>`;
  el.querySelector('.link').textContent = 'link';
  el.querySelector('.flow').textContent = 'flow';
  grid.appendChild(el);
  const card = {
    el,
    canvas: el.querySelector('canvas'),
    hist: { x: [], y: [], z: [] },
    lastSeen: 0,
  };
  el.dataset.label = u.label;
  return card;
}

function draw(card) {
  const c = card.canvas, ctx = c.getContext('2d');
  const w = c.width, h = c.height;
  ctx.clearRect(0, 0, w, h);
  const mid = h / 2;
  ctx.strokeStyle = '#21262d';
  ctx.beginPath(); ctx.moveTo(0, mid); ctx.lineTo(w, mid); ctx.stroke();

  // scale to the visible range so small movements stay readable
  let peak = 0.5;
  for (const k of ['x', 'y', 'z']) {
    for (const v of card.hist[k]) peak = Math.max(peak, Math.abs(v));
  }
  const scale = (h / 2 - 6) / peak;
  const colors = { x: '#58a6ff', y: '#3fb950', z: '#f0883e' };
  for (const k of ['x', 'y', 'z']) {
    const data = card.hist[k];
    if (data.length < 2) continue;
    ctx.strokeStyle = colors[k];
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    data.forEach((v, i) => {
      const px = (i / (HISTORY - 1)) * w;
      const py = mid - v * scale;
      i ? ctx.lineTo(px, py) : ctx.moveTo(px, py);
    });
    ctx.stroke();
  }
}

function fmt(v, d = 2) { return (v >= 0 ? ' ' : '') + v.toFixed(d); }

function render(snap) {
  waitBox.style.display = snap.units.length ? 'none' : 'block';

  const now = performance.now();
  for (const u of snap.units) {
    let card = cards.get(u.address);
    if (!card) { card = buildCard(u); cards.set(u.address, card); }
    const el = card.el;

    card.lastSeen = u.age_ms === null ? 0 : now - u.age_ms;
    const stale = !u.connected || u.age_ms === null || u.age_ms > STALE_MS;
    el.classList.toggle('stale', stale);

    const [ax, ay, az] = u.acc, [gx, gy, gz] = u.gyro, [qw, qx, qy, qz] = u.quat;
    el.querySelector('[data-f=acc]').textContent =
      `${fmt(ax)}, ${fmt(ay)}, ${fmt(az)}`;
    el.querySelector('[data-f=amag]').textContent =
      Math.hypot(ax, ay, az).toFixed(3) + ' g';
    el.querySelector('[data-f=gyro]').textContent =
      `${fmt(gx, 1)}, ${fmt(gy, 1)}, ${fmt(gz, 1)}`;
    el.querySelector('[data-f=quat]').textContent =
      [qw, qx, qy, qz].map(v => v.toFixed(3)).join(' ');
    el.querySelector('[data-f=rate]').textContent =
      `${u.rate.toFixed(1)} Hz / ${u.samples}`;
    el.querySelector('[data-f=lost]').textContent = u.lost;

    const link = el.querySelector('.link');
    link.className = 'badge link ' + (u.connected ? 'on' : 'off');
    link.textContent = u.connected ? 'link ok' : 'link down';
    const flow = el.querySelector('.flow');
    flow.className = 'badge flow ' + (stale ? 'off' : 'on');
    flow.textContent = stale ? 'no data' : 'streaming';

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
  statusEl.className = live ? 'live' : 'down';
  statusEl.textContent = live
    ? `${live}/${snap.units.length} unit streaming · uptime ${snap.uptime_s}s`
    : 'no live data — wake a unit with its button';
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
    manager = asyncio.create_task(hub.run())
    rate_task = asyncio.create_task(sample_rate_task(hub))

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
        for task in (manager, rate_task):
            task.cancel()
        await asyncio.gather(manager, rate_task, return_exceptions=True)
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
