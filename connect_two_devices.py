"""
Discover and connect to BOTH ORPHE CORE units at the same time.

Why this exists
---------------
`orphe_core.Orphe.connect()` scans once with the bleak default timeout (5 s)
and takes the first device whose name contains "CR-". With two units nearby
that is both unreliable (a single 5 s scan misses them often) and arbitrary
(it has no idea which unit it grabbed). This module fixes both problems:

* scanning accumulates advertisements over a window and retries until the
  requested number of units shows up (visibility of these units is bursty),
* every unit is connected by explicit address, so you always know which one
  you are talking to,
* the addresses are cached, so later runs skip the flaky scan entirely.

Hardware notes (measured on macOS, 2026-11)
-------------------------------------------
Full write-up incl. the two-unit mapping: ORPHE_TWO_UNITS.md

* The advertised name is "CR-3", the address is a macOS per-host UUID.
* The units advertise service `a54faa30-fff1-4d5c-9ff0-6ae76c13d966`.
  That is NOT `SERVICE_ORPHE_INFORMATION_UUID` (01a9d6b5-...) or
  `SERVICE_OTHER_UUID` (db1b7aca-...) from orphe_core.py, so filtering a
  scan on those constants matches nothing. We filter on the name instead.
* They stop advertising while connected and fall asleep after idle, so an
  empty scan usually means "press the button", not "code is broken".

Usage
-----
    python connect_two_devices.py                    # find 2, connect, identify
    python connect_two_devices.py --expected 1       # only one unit around
    python connect_two_devices.py --timeout 60       # scan longer
    python connect_two_devices.py --rescan           # ignore the cache
    python connect_two_devices.py --identify         # blink units one by one
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakBluetoothNotAvailableError

from orphe_core import CHARACTERISTIC_DEVICE_INFORMATION_UUID, Orphe

# The units advertise themselves as "CR-3"; matching on "CR-" keeps us
# tolerant of other CR-series firmware revisions.
NAME_KEYWORD = "CR-"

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
# `lr` is the value the unit reports in its device-information block. The two
# units differ (2 vs 3), which makes it the cheapest way to tell them apart
# without blinking. What LR *means* - left/right, mounting side, something
# else - is deliberately NOT decided yet, so `role` stays None. Set it when the
# experiment settles on a definition; nothing else in this file depends on it.
DEVICE_REGISTRY = {
    "4DCB8401-F9C9-FF00-4D8A-898312679635": {
        "label": "unit_a",
        "lr": 2,
        "role": None,  # TODO: assign once the role vocabulary is defined
    },
    "ED7B693F-B015-CDF7-E6A7-6905EF68002A": {
        "label": "unit_b",
        "lr": 3,
        "role": None,  # TODO: assign once the role vocabulary is defined
    },
}

# Placeholder for the flag LR is expected to carry. Keep as raw numbers until
# the vocabulary exists, so the scripts do not bake in a guess.
LR_UNIT_A = DEVICE_REGISTRY["4DCB8401-F9C9-FF00-4D8A-898312679635"]["lr"]
LR_UNIT_B = DEVICE_REGISTRY["ED7B693F-B015-CDF7-E6A7-6905EF68002A"]["lr"]


def unit_label(address):
    """Human label for an address: registry label, else a short fallback."""
    entry = DEVICE_REGISTRY.get(address)
    if entry:
        return entry["label"]
    return f"unit_{address[:8]}"


def registry_entry(address):
    """Registry entry for an address, or None for an unregistered unit."""
    return DEVICE_REGISTRY.get(address)

CACHE_PATH = Path(__file__).with_name("orphe_devices.json")

CONNECT_TIMEOUT_SEC = 20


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
            "name": meta.get("name", "?"),
            "last_seen": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        for addr, meta in devices.items()
    }
    try:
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
        found[device.address] = {"name": device.name, "rssi": adv.rssi}
        if is_new:
            print(f"  + {device.name:10} {device.address}  rssi={adv.rssi}")

    print(f"Scanning for {expected} device(s) named '*{NAME_KEYWORD}*' "
          f"(up to {timeout:.0f}s) ...")
    async with BleakScanner(detection_callback=on_detection):
        deadline = loop.time() + timeout
        while loop.time() < deadline and len(found) < expected:
            await asyncio.sleep(0.25)
        if len(found) >= expected:
            # keep listening briefly so all units get a fair RSSI reading
            await asyncio.sleep(2)

    return found


async def resolve_devices(expected, timeout, use_cache):
    """Pick the addresses to connect to: cache first, then a real scan."""
    devices = {}

    if use_cache:
        cached = load_cache()
        if cached:
            print(f"Cache: {len(cached)} known address(es) in {CACHE_PATH.name}")
            devices.update(cached)

    if len(devices) < expected:
        scanned = await scan_for_devices(expected - len(devices), timeout)
        for addr, meta in scanned.items():
            devices.setdefault(addr, meta)

    return devices


# --------------------------------------------------------------------------- #
# connection
# --------------------------------------------------------------------------- #
async def connect_one(addr):
    """Connect one unit. Returns (Orphe|None, error-or-None)."""
    orphe = Orphe()
    try:
        ok = await asyncio.wait_for(orphe.connect(addr), timeout=CONNECT_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        return None, f"connect timed out after {CONNECT_TIMEOUT_SEC}s"
    except Exception as exc:  # BleakError, CoreBluetooth errors, ...
        return None, f"{type(exc).__name__}: {exc}"

    if not ok or not orphe.is_connected():
        return None, "connect() reported failure"
    return orphe, None


async def connect_all(devices):
    """Connect every device concurrently. Returns [(addr, Orphe)] for the winners."""
    labels = [f"{unit_label(addr)} ({addr})" for addr in devices]
    print(f"\nConnecting to {len(devices)} device(s) concurrently ...")
    results = await asyncio.gather(*(connect_one(addr) for addr in devices))

    connected, dead = [], []
    for (addr, label), (orphe, err) in zip(zip(devices, labels), results):
        if orphe is None:
            print(f"  x {label}: {err}")
            dead.append(addr)
        else:
            print(f"  + {label}: connected")
            connected.append((addr, orphe))
    return connected, dead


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
        devices = await resolve_devices(args.expected, args.timeout, not args.rescan)
    except BleakBluetoothNotAvailableError:
        print("Bluetooth is off or not permitted for this terminal. "
              "Turn Bluetooth on and allow the app under "
              "System Settings > Privacy & Security > Bluetooth.")
        return 2

    if not devices:
        print("\nNo ORPHE unit found. Press the button on each unit to wake it, "
              "make sure no phone app is holding the connection, then retry.")
        return 1

    if len(devices) < args.expected:
        print(f"\n! Only {len(devices)} of {args.expected} device(s) found - "
              f"continuing with what is available.")
    save_cache(devices)

    connected, dead = await connect_all(devices)
    for addr in dead:
        devices.pop(addr, None)
    save_cache(devices)  # drop stale cached addresses

    if not connected:
        print("\nCould not connect to any device.")
        return 1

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
                        help="max seconds to keep scanning (default: 30)")
    parser.add_argument("--rescan", action="store_true",
                        help="ignore the cached addresses and scan from scratch")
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
