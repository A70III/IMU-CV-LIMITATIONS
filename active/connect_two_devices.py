"""
Discover and connect to BOTH ORPHE CORE units at the same time.

Why this exists
---------------
`orphe_core.Orphe.connect()` scans once with the bleak default timeout (5 s)
and takes the first device whose name contains "CR-". With two units nearby
that is both unreliable (a single 5 s scan misses them often) and arbitrary
(it has no idea which unit it grabbed). This module fixes both problems:

* scanning accumulates advertisements over a window instead of trusting one
  pass (visibility of these units is bursty),
* every unit is connected by explicit address, so you always know which one
  you are talking to,
* the addresses are kept in a registry (and cached), so the common case does
  not even need a scan, and a unit that is asleep gets one rescan instead of
  twenty seconds of dead waiting.

Hardware notes (measured on macOS, 2026-11)
-------------------------------------------
Full write-up incl. the two-unit mapping: docs/ORPHE_TWO_UNITS.md

* The advertised name is "CR-3", the address is a macOS per-host UUID.
* The units advertise service `a54faa30-fff1-4d5c-9ff0-6ae76c13d966`.
  That is NOT `SERVICE_ORPHE_INFORMATION_UUID` (01a9d6b5-...) or
  `SERVICE_OTHER_UUID` (db1b7aca-...) from orphe_core.py, so filtering a
  scan on those constants matches nothing. We filter on the name instead.
* They stop advertising while connected and fall asleep after idle, so an
  empty scan usually means "press the button", not "code is broken".

Usage
-----
    .venv/bin/python active/connect_two_devices.py            # find 2, connect, identify
    .venv/bin/python active/connect_two_devices.py -n 1       # only one unit around
    .venv/bin/python active/connect_two_devices.py -t 60      # scan longer
    .venv/bin/python active/connect_two_devices.py --rescan   # ignore the cache
    .venv/bin/python active/connect_two_devices.py --identify # blink units one by one

Run from the repository root; the shared virtualenv lives there too.
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

# orphe_core.py is the driver from the original ORPHE-CORE-visdata project; it
# lives under legacy/ so the old scripts stay runnable in place. Reuse it rather
# than forking a copy. active/ goes on the path too, for the local modules
# (`paths`, `sensor_bus`, ...) when this file is imported from somewhere else.
ACTIVE_DIR = Path(__file__).resolve().parent
LEGACY_DIR = ACTIVE_DIR.parent / "legacy"
for _p in (ACTIVE_DIR, LEGACY_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from bleak import BleakClient, BleakScanner  # noqa: E402
from bleak.exc import BleakBluetoothNotAvailableError  # noqa: E402

from orphe_core import CHARACTERISTIC_DEVICE_INFORMATION_UUID, Orphe  # noqa: E402

# The units advertise themselves as "CR-3"; matching on "CR-" keeps us
# tolerant of other CR-series firmware revisions.
NAME_KEYWORD = "CR-"

# Layout: .py stays at the top of active/ (documented commands keep working); the
# scan cache lives under active/data/ (gitignored) - see paths.py.
from paths import DEVICE_CACHE as CACHE_PATH  # noqa: E402

# bleak's own connect timeout (10 s on CoreBluetooth). It must be allowed to
# expire on its own: on timeout the backend cancels the pending
# cancelPeripheralConnection_ properly. Wrapping the call in asyncio.wait_for
# instead aborts it before that cleanup runs and leaves a half-open link that
# makes every subsequent connect attempt time out too.
CONNECT_TIMEOUT_SEC = 10
# Last-resort guard, only for a backend that hangs without ever timing out.
CONNECT_HARD_LIMIT_SEC = 30

SETTLE_SEC = 2.0

# --------------------------------------------------------------------------- #
# unit registry
# --------------------------------------------------------------------------- #
# Physical mapping confirmed on the bench: blinking one unit at a time with
# --identify matched the address order above, twice, with no swap.
#
# Addresses are macOS per-host UUIDs, not hardware MACs - they stay stable on
# this machine but will differ on another one. Re-run --identify there and edit
# this table. `orphe_devices.json` (the scan cache) is local and gitignored;
# this table is the committed source of truth.
#
# `number` is the label the hardware carries on the bench ("เครื่อง 1" = unit 1).
# It is a naming decision, not a measurement: unit 1 is the LR=3 unit, unit 2 is
# the LR=2 unit.
#
# `lr` is the value the unit reports in its device-information block. The two
# units differ (2 vs 3), which makes it the cheapest way to tell them apart
# without blinking. What LR *means* - left/right, mounting side, something
# else - is deliberately NOT decided yet, so `role` stays None. Set it when the
# experiment settles on a definition; nothing else in this file depends on it.
DEVICE_REGISTRY = {
    "ED7B693F-B015-CDF7-E6A7-6905EF68002A": {
        "label": "unit_1",
        "number": 1,
        "lr": 3,
        "role": None,  # TODO: assign once the role vocabulary is defined
    },
    "4DCB8401-F9C9-FF00-4D8A-898312679635": {
        "label": "unit_2",
        "number": 2,
        "lr": 2,
        "role": None,  # TODO: assign once the role vocabulary is defined
    },
}

# Placeholder for the flag LR is expected to carry. Keep as raw numbers until
# the vocabulary exists, so the scripts do not bake in a guess.
LR_UNIT_1 = DEVICE_REGISTRY["ED7B693F-B015-CDF7-E6A7-6905EF68002A"]["lr"]
LR_UNIT_2 = DEVICE_REGISTRY["4DCB8401-F9C9-FF00-4D8A-898312679635"]["lr"]


def unit_label(address):
    """Human label for an address: registry label, else a short fallback."""
    entry = DEVICE_REGISTRY.get(address)
    if entry:
        return entry["label"]
    return f"unit_{address[:8]}"


def unit_number(address):
    """Bench number of a unit (1-based), or None if the address is unknown."""
    entry = DEVICE_REGISTRY.get(address)
    return entry.get("number") if entry else None


def registry_entry(address):
    """Registry entry for an address, or None for an unregistered unit."""
    return DEVICE_REGISTRY.get(address)


# --------------------------------------------------------------------------- #
# device cache
# --------------------------------------------------------------------------- #
def load_cache():
    """Return {address: {...}} from the cache file, or {} if unusable."""
    try:
        data = json.loads(CACHE_PATH.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def save_cache(devices):
    payload = {
        addr: {
            "name": meta.get("name", "CR-3"),
            "last_seen": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        for addr, meta in devices.items()
    }
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        print(f"  ! could not write cache {CACHE_PATH.name}: {exc}")


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #
async def scan_for_devices(expected, timeout):
    """Accumulate advertisements until `expected` units are seen or timeout.

    A plain `BleakScanner.discover()` returns whatever it happened to hear in
    its window; these units are heard in bursts, so we keep listening until we
    have what we need (plus a short settle period) instead of trusting one pass.
    """
    found = {}
    loop = asyncio.get_running_loop()

    def on_detection(device, adv):
        if not device.name or NAME_KEYWORD not in device.name:
            return
        is_new = device.address not in found
        # keep the BLEDevice: handing it to BleakClient skips bleak's internal
        # "find_device_by_address" scan, which has no timeout (see connect_one)
        found[device.address] = {"name": device.name, "rssi": adv.rssi,
                                 "device": device}
        if is_new:
            print(f"  + {unit_label(device.address):18} {device.address}  rssi={adv.rssi}")

    print(f"Scanning for {expected} device(s) named '*{NAME_KEYWORD}*' "
          f"(up to {timeout:.0f}s) ...")
    async with BleakScanner(detection_callback=on_detection):
        deadline = loop.time() + timeout
        while loop.time() < deadline and len(found) < expected:
            await asyncio.sleep(0.25)
        if len(found) >= expected:
            # keep listening briefly so every unit gets a fair RSSI reading
            await asyncio.sleep(SETTLE_SEC)

    return found


def known_devices(use_cache):
    """Seed the candidate list from the registry, then the local cache."""
    devices = {addr: {"name": "CR-3"} for addr in DEVICE_REGISTRY}
    if use_cache:
        for addr, meta in load_cache().items():
            devices.setdefault(addr, {"name": meta.get("name", "CR-3")})
    if devices:
        print(f"Known addresses: {len(devices)} "
              f"({len(DEVICE_REGISTRY)} from registry, cache "
              f"{'on' if use_cache else 'off'})")
    return devices


# --------------------------------------------------------------------------- #
# connection
# --------------------------------------------------------------------------- #
async def release(orphe):
    """Tear down a half-open client so it does not linger in CoreBluetooth.

    A connect attempt that timed out keeps a pending request on the macOS side;
    leaving it around makes the *next* attempt fail too, so failed connects have
    to be closed explicitly instead of just dropped.
    """
    client = getattr(orphe, "client", None)
    if client is None:
        return
    try:
        if client.is_connected:
            await client.disconnect()
    except Exception:
        pass


async def find_device(addr, timeout=None):
    """Resolve an address to a BLEDevice with a bounded scan.

    BleakClient(address) resolves the address with its own internal scan whose
    timeout is `None` (BleakClient's default), so connecting to a unit that is
    not advertising right now hangs forever instead of failing. Scanning here
    first turns that into a fast, explicit "not advertising".
    """
    return await BleakScanner.find_device_by_filter(
        lambda d, ad: d.address.lower() == addr.lower(),
        timeout=CONNECT_TIMEOUT_SEC if timeout is None else timeout,
    )


async def connect_one(addr, device=None):
    """Connect one unit. Returns (Orphe|None, error-or-None)."""
    if device is None:
        try:
            device = await find_device(addr)
        except Exception as exc:
            return None, f"scan failed: {type(exc).__name__}: {exc}"
        if device is None:
            return None, "not advertising (asleep, or still linked to the OS)"

    orphe = Orphe()
    try:
        ok = await asyncio.wait_for(orphe.connect(device), timeout=CONNECT_HARD_LIMIT_SEC)
    except asyncio.TimeoutError:
        await release(orphe)
        return None, f"connect hung for more than {CONNECT_HARD_LIMIT_SEC}s"
    except Exception as exc:  # bleak timeouts, BleakError, CoreBluetooth errors
        await release(orphe)
        return None, f"{type(exc).__name__}: {exc}"

    if not ok or not orphe.is_connected():
        await release(orphe)
        return None, "connect() reported failure"
    return orphe, None


async def connect_all(devices):
    """Connect every given device concurrently. Returns ([(addr, Orphe)], [failed addr])."""
    if not devices:
        return [], []

    print(f"\nConnecting to {len(devices)} device(s) concurrently ...")
    results = await asyncio.gather(*(connect_one(addr) for addr in devices))

    connected, dead = [], []
    for addr, (orphe, err) in zip(devices, results):
        if orphe is None:
            print(f"  x {unit_label(addr):18} {addr}: {err}")
            dead.append(addr)
        else:
            print(f"  + {unit_label(addr):18} {addr}: connected")
            connected.append((addr, orphe))
    return connected, dead


async def collect_units(args):
    """Return ([(addr, Orphe)], {address: meta}) reaching up to args.expected units.

    Two passes: the known addresses first (usually instant), then one scan for
    whatever is still missing. Avoids the old behaviour where a single sleeping
    unit cost a full connect timeout and the awake unit was never found.
    """
    devices = known_devices(use_cache=not args.rescan)
    connected, dead = await connect_all(devices)
    for addr in dead:
        devices.pop(addr, None)

    missing = args.expected - len(connected)
    if missing > 0:
        print(f"\n{missing} unit(s) still missing - scanning ...")
        scanned = await scan_for_devices(missing, args.timeout)
        connected_addrs = {addr for addr, _ in connected}
        fresh = {addr: meta for addr, meta in scanned.items()
                 if addr not in connected_addrs and addr not in devices}
        if fresh:
            devices.update(fresh)
            more, _ = await connect_all(fresh)
            connected.extend(more)

    return connected, devices


async def describe(addr, orphe):
    """Read and print the device information block for one unit."""
    info = await orphe.read_device_information()
    print(f"\n[{unit_label(addr)}] {addr}")
    print(f"  battery={info.battery}  LED={info.led}  LR={info.lr}  REC={info.rec}")
    print(f"  auto_run={info.auto_run}  log={info.log_high}/{info.log_low}")
    print(f"  acc_range={info.range.acc}  gyro_range={info.range.gyro}")
    print(f"  mtu={orphe.client.mtu_size}")

    entry = registry_entry(addr)
    if entry is None:
        print("  ! not in DEVICE_REGISTRY - run --identify, then add it there")
    elif entry["lr"] != info.lr:
        print(f"  ! LR mismatch: registry says {entry['lr']}, unit says {info.lr} "
              f"- addresses may have shifted, re-run --identify")
    return info


async def identify(connected, cycles=4, period=0.4):
    """Blink one unit at a time so you can tell the physical units apart."""
    print("\nIdentifying units one at a time - watch which unit blinks:")
    for addr, orphe in connected:
        entry = registry_entry(addr) or {}
        print(f"  >>> BLINKING NOW: {unit_label(addr)}  (LR registry={entry.get('lr')})  {addr}")
        try:
            await orphe.set_led_brightness(255)
            for _ in range(cycles):
                await orphe.set_led(1, 0)
                await asyncio.sleep(period)
                await orphe.set_led(0, 0)
                await asyncio.sleep(period)
            await orphe.set_led(0, 0)
        except Exception as exc:
            print(f"      LED failed: {type(exc).__name__}: {exc}")
        await asyncio.sleep(0.5)


async def disconnect_all(connected):
    print("\nDisconnecting ...")
    for addr, orphe in connected:
        try:
            await orphe.disconnect()
            print(f"  - {unit_label(addr)} ({addr})")
        except Exception as exc:
            print(f"  ! {addr}: {type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
async def run(args):
    try:
        connected, devices = await collect_units(args)
    except BleakBluetoothNotAvailableError:
        print("Bluetooth is off or not permitted for this terminal. "
              "Turn Bluetooth on and allow the app under "
              "System Settings > Privacy & Security > Bluetooth.")
        return 2

    if devices:
        save_cache(devices)

    if not connected:
        print("\nNo ORPHE unit reachable. Press the button on each unit to wake it, "
              "make sure no phone app is holding the connection, then retry.")
        return 1

    if len(connected) < args.expected:
        print(f"\n! Only {len(connected)} of {args.expected} device(s) connected - "
              f"continuing with what is available.")

    try:
        for addr, orphe in connected:
            await describe(addr, orphe)
        if args.identify:
            await identify(connected)
    finally:
        await disconnect_all(connected)

    return 0 if len(connected) == args.expected else 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Discover and connect to multiple ORPHE CORE units at once.")
    parser.add_argument("-n", "--expected", type=int, default=2,
                        help="how many units you expect (default: 2)")
    parser.add_argument("-t", "--timeout", type=float, default=30.0,
                        help="max seconds per scan pass (default: 30)")
    parser.add_argument("--rescan", action="store_true",
                        help="ignore the cached addresses when seeding, scan first")
    parser.add_argument("--identify", action="store_true",
                        help="blink each unit in turn to identify it physically")
    args = parser.parse_args(argv)
    if args.expected < 1:
        parser.error("--expected must be >= 1")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nCtrl+C - exiting.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
