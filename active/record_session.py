"""
Record both ORPHE units and resample them onto a fixed frame grid.

Why this exists
---------------
The units stream at their own fixed rate (~200 Hz: 4 samples per BLE packet at
~50 packets/s). Nothing in the device-information block can change that, so
"collect at the camera's fps" has to happen on our side:

    raw 200 Hz stream  ->  clock fit (kill BLE burst jitter)  ->  fps grid

That gives one row per video frame, which is what an IMU/CV pipeline needs. The
raw stream is kept next to the resampled data, so nothing is lost and the
resampling can be redone later with different settings (`--resample-only`).

Time base
---------
Two clocks are involved:

* device clock - `AccData.timestamp`, epoch milliseconds built from the unit's
  time-of-day plus its 1 ms counter. Good spacing, but it is per-unit: two
  independent devices do not share a time base.
* host clock - `time.monotonic()` when the sample reaches us. Common to both
  units, but jittery: packets arrive in 20 ms bursts.

Neither is good enough alone. So each unit gets a least-squares fit of host time
against sample index (a linear clock model). That removes the burst jitter while
keeping both units on one time base. The residual RMS is reported: if it is
large, the link is late and the data is worth less.

Usage
-----
    # 10 s, resample to 30 fps (camera fps), both units
    .venv/bin/python active/record_session.py --fps 30 --seconds 10

    # flash the LEDs first so the phone camera can see the sync marker
    .venv/bin/python active/record_session.py --fps 60 --seconds 20 --sync-flash

    # redo the fps grid of an earlier session with different settings
    .venv/bin/python active/record_session.py --resample-only recordings/<ts> --fps 25

Output layout
-------------
    recordings/<timestamp>/
        meta.json                 what was recorded, from which addresses
        unit_1_raw.csv            every sample, device + host timestamps
        unit_2_raw.csv
        unit_1_30fps.csv          one row per frame on the shared grid
        unit_2_30fps.csv
"""

import argparse
import asyncio
import csv
import json
import statistics
import sys
import time
from pathlib import Path

ACTIVE_DIR = Path(__file__).resolve().parent
LEGACY_DIR = ACTIVE_DIR.parent / "legacy"
for _p in (ACTIVE_DIR, LEGACY_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from connect_two_devices import (  # noqa: E402
    connect_one,
    known_devices,
    unit_label,
    unit_number,
)
from orphe_core import Orphe  # noqa: E402

# `sample_in_packet` is SensorValuesData.payload index within the BLE packet
# (0-3 for the v3 frame, always 0 for the v2 frame). The frame type itself is not
# exposed by the callbacks; it can be inferred from the spacing of device_ms
# (v3 = 5 ms apart, v2 = a small counter).
RAW_COLUMNS = [
    "seq", "sample_in_packet", "device_ms", "host_ms",
    "ax", "ay", "az", "gx", "gy", "gz", "qw", "qx", "qy", "qz",
]
FPS_COLUMNS = [
    "frame", "t_rel_s", "host_ms", "device_ms", "src_seq",
    "ax", "ay", "az", "gx", "gy", "gz", "qw", "qx", "qy", "qz",
]
NUMERIC = RAW_COLUMNS[4:]


# --------------------------------------------------------------------------- #
# capture
# --------------------------------------------------------------------------- #
class UnitRecorder:
    """Collects one unit's samples into a raw CSV, joined per sample.

    `SensorValuesData` fires its callbacks in a fixed order for every sample
    (acc -> gyro -> quat), so the quat callback is the point where a row is
    complete. Joining that way keeps one CSV row per sample instead of three.
    """

    def __init__(self, address, orphe, raw_path):
        self.address = address
        self.label = unit_label(address)
        self.number = unit_number(address)
        self.orphe = orphe
        self.raw_path = raw_path
        self._fh = open(raw_path, "w", newline="")
        self._writer = csv.writer(self._fh)
        self._writer.writerow(RAW_COLUMNS)
        self._seq = 0
        self._pending = None
        self._t0_host = None
        self.rows = 0
        self.first_device_ms = None
        self.last_device_ms = None
        self.dropped_packets = 0

    def _host_ms(self):
        now = time.monotonic()
        if self._t0_host is None:
            self._t0_host = now
        return (now - self._t0_host) * 1000.0

    def on_acc(self, acc):
        self._pending = {
            "sample_in_packet": getattr(acc, "packet_number", 0),
            "device_ms": acc.timestamp,
            "host_ms": self._host_ms(),
            "ax": acc.x, "ay": acc.y, "az": acc.z,
        }

    def on_gyro(self, gyro):
        if self._pending is not None:
            self._pending.update(gx=gyro.x, gy=gyro.y, gz=gyro.z)

    def on_quat(self, quat):
        p = self._pending
        if p is None:
            return  # gyro/quat without acc: nothing to anchor the row to
        self._pending = None
        if "gx" not in p:
            p.update(gx=0.0, gy=0.0, gz=0.0)
        self._writer.writerow([
            self._seq, p["sample_in_packet"], p["device_ms"], p["host_ms"],
            p["ax"], p["ay"], p["az"], p["gx"], p["gy"], p["gz"],
            quat.w, quat.x, quat.y, quat.z,
        ])
        self._seq += 1
        self.rows += 1
        if self.last_device_ms is not None and p["device_ms"] < self.last_device_ms:
            self.dropped_packets += 1  # device clock went backwards: resync/counter wrap
        if self.first_device_ms is None:
            self.first_device_ms = p["device_ms"]
        self.last_device_ms = p["device_ms"]

    def attach(self):
        self.orphe.set_got_converted_acc_callback(self.on_acc)
        self.orphe.set_got_converted_gyro_callback(self.on_gyro)
        self.orphe.set_got_quat_callback(self.on_quat)

    def close(self):
        try:
            self._fh.close()
        except OSError:
            pass

    @property
    def duration_s(self):
        if self.first_device_ms is None or self.last_device_ms is None:
            return 0.0
        return max(0.0, (self.last_device_ms - self.first_device_ms) / 1000.0)


async def sync_flash(recorders, blinks=3, period=0.35):
    """Blink every LED in unison - visible in the phone video as a sync marker."""
    if not recorders:
        return
    for r in recorders:
        try:
            await r.orphe.set_led_brightness(255)
        except Exception as exc:
            print(f"  ! {r.label}: LED setup failed ({type(exc).__name__}: {exc})")
    for i in range(blinks):
        for r in recorders:
            try:
                await r.orphe.set_led(1, 0)
            except Exception:
                pass
        await asyncio.sleep(period)
        for r in recorders:
            try:
                await r.orphe.set_led(0, 0)
            except Exception:
                pass
        await asyncio.sleep(period)
        print(f"  blink {i + 1}/{blinks}")


async def capture(args):
    session_dir = Path(args.out) / time.strftime("%Y%m%d-%H%M%S")
    session_dir.mkdir(parents=True, exist_ok=True)

    candidates = known_devices(use_cache=not args.rescan)
    targets = list(candidates)[: args.units]
    if not targets:
        print("no known addresses - run active/connect_two_devices.py --identify first")
        return 1

    print(f"\nConnecting {len(targets)} unit(s) ...")
    results = await asyncio.gather(*(connect_one(a) for a in targets))

    orphes, recorders = {}, []
    for addr, (orphe, err) in zip(targets, results):
        if orphe is None:
            print(f"  x {unit_label(addr)}: {err}")
            continue
        orphes[addr] = orphe
        info = await orphe.read_device_information()
        rec = UnitRecorder(addr, orphe, session_dir / f"{unit_label(addr)}_raw.csv")
        rec.attach()
        rec.info = info
        recorders.append(rec)
        print(f"  + {unit_label(addr)} ({addr}) LR={info.lr}")

    if not recorders:
        print("nothing connected")
        return 1

    for r in recorders:
        await r.orphe.start_sensor_values_notification()

    try:
        if args.sync_flash:
            print("\nSync flash (record the LEDs in the video):")
            await sync_flash(recorders)
            await asyncio.sleep(1.0)

        print(f"\nRecording {args.seconds:.1f}s ... (Ctrl+C to stop early)")
        t_start = time.time()
        try:
            await asyncio.sleep(args.seconds)
        except asyncio.CancelledError:
            pass
        t_end = time.time()
        print(f"Recorded {(t_end - t_start):.2f}s of wall clock")
    finally:
        for r in recorders:
            try:
                await r.orphe.stop_sensor_values_notification()
            except Exception:
                pass
        for r in recorders:
            r.close()
            try:
                await r.orphe.disconnect()
            except Exception:
                pass

    meta = {
        "session": session_dir.name,
        "fps": args.fps,
        "requested_seconds": args.seconds,
        "wall_clock_start": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t_start)),
        "wall_clock_end": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t_end)),
        "sync_flash": bool(args.sync_flash),
        "units": [
            {
                "label": r.label,
                "number": r.number,
                "address": r.address,
                "samples": r.rows,
                "duration_s": round(r.duration_s, 3),
                "lr": r.info.lr,
                "battery": r.info.battery,
                "acc_range": [2, 4, 8, 16][r.info.range.acc],
                "gyro_range": [250, 500, 1000, 2000][r.info.range.gyro],
            }
            for r in recorders
        ],
    }
    (session_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")

    print()
    resample_session(session_dir, args.fps, tolerance=args.tolerance)
    print(f"\nSession: {session_dir}")
    return 0


# --------------------------------------------------------------------------- #
# resampling
# --------------------------------------------------------------------------- #
def load_raw(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def fit_clock(rows):
    """Least-squares fit host_ms = a * seq + b over the whole capture.

    Sample index is monotonic by construction, so this models the real sample
    period and averages out the BLE burst jitter (packets land every ~20 ms, so
    raw arrival times alone are far too coarse to cut into 30 fps frames).
    """
    n = len(rows)
    if n < 2:
        return None
    xs = [float(r["seq"]) for r in rows]
    ys = [float(r["host_ms"]) for r in rows]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    b = my - a * mx
    resid = [y - (a * x + b) for x, y in zip(xs, ys)]
    rms = (sum(r * r for r in resid) / n) ** 0.5
    return {"slope_ms": a, "offset_ms": b, "rms_ms": rms, "n": n}


def resample_session(session_dir, fps, tolerance=0.5):
    """Project every unit's raw stream onto one shared fps grid."""
    session_dir = Path(session_dir)
    raw_files = sorted(session_dir.glob("*_raw.csv"))
    if not raw_files:
        print(f"no *_raw.csv in {session_dir}")
        return {}

    period_ms = 1000.0 / fps
    units = []
    for path in raw_files:
        rows = load_raw(path)
        if not rows:
            print(f"{path.name}: empty, skipped")
            continue
        fit = fit_clock(rows)
        if fit is None:
            print(f"{path.name}: too few samples, skipped")
            continue
        units.append({"name": path.name.replace("_raw.csv", ""), "rows": rows, "fit": fit})

    if not units:
        return {}

    # A unit that delivered almost nothing (dead battery, dropped link) must not
    # shrink the grid for everyone else: keep it as an empty trace instead.
    usable, broken = [], []
    for u in units:
        fit = u["fit"]
        hz = 1000.0 / fit["slope_ms"] if fit["slope_ms"] else 0.0
        if len(u["rows"]) < 10 or not (10.0 <= hz <= 2000.0):
            broken.append(u)
        else:
            u["hz"] = hz
            usable.append(u)
    for u in broken:
        print(f"  ! {u['name']}: only {len(u['rows'])} sample(s) - excluded "
              f"(link died?); its fps file will be empty")

    if not usable:
        print("no unit produced enough data to resample")
        return {}

    # Shared grid: every unit on one clock, spanning the longest capture (union,
    # not intersection) so a short trace becomes blank frames, not a short video.
    firsts = [u["fit"]["offset_ms"] for u in usable]
    lasts = [u["fit"]["slope_ms"] * (len(u["rows"]) - 1) + u["fit"]["offset_ms"]
             for u in usable]
    g_start = max(0.0, max(firsts))
    g_end = max(lasts)
    frames = max(0, int((g_end - g_start) / period_ms) + 1)
    print(f"Grid: {frames} frames @ {fps} fps "
          f"({(frames / fps if fps else 0):.2f}s window, tolerance {tolerance * period_ms:.1f} ms)")

    summary = {}
    for u in usable:
        rows, fit = u["rows"], u["fit"]
        fitted = [(fit["slope_ms"] * float(r["seq"]) + fit["offset_ms"], r) for r in rows]
        fitted.sort(key=lambda t: t[0])
        times = [t for t, _ in fitted]

        import bisect
        out_path = session_dir / f"{u['name']}_{fps:g}fps.csv"
        missing = 0
        with open(out_path, "w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(FPS_COLUMNS)
            for k in range(frames):
                t = g_start + k * period_ms
                i = bisect.bisect_left(times, t)
                best = None
                for j in (i - 1, i):
                    if 0 <= j < len(times):
                        if best is None or abs(times[j] - t) < abs(best[0] - t):
                            best = (times[j], fitted[j][1])
                if best is None or abs(best[0] - t) > tolerance * period_ms:
                    missing += 1
                    writer.writerow([k, f"{k / fps:.4f}", f"{t:.3f}", "", ""] + [""] * 10)
                    continue
                r = best[1]
                writer.writerow([k, f"{k / fps:.4f}", f"{t:.3f}", r["device_ms"], r["seq"]]
                                + [r[c] for c in NUMERIC])

        coverage = 100.0 * (frames - missing) / frames if frames else 0.0
        summary[u["name"]] = {
            "frames": frames, "missing": missing, "coverage_pct": round(coverage, 2),
        }
        print(f"  {u['name']}: {len(rows)} raw samples "
              f"({fit['slope_ms']:.3f} ms/sample = {u['hz']:.1f} Hz, "
              f"fit residual RMS {fit['rms_ms']:.2f} ms) "
              f"-> {frames - missing}/{frames} frames filled ({coverage:.1f}%)")
        if coverage < 90.0:
            print(f"      ! {u['name']} covers only {coverage:.1f}% of the grid - "
                  f"check its link before trusting the pairing")

    (session_dir / f"resample_{fps:g}fps.json").write_text(
        json.dumps({"fps": fps, "tolerance_frames": tolerance,
                    "grid_start_ms": round(g_start, 3),
                    "grid_end_ms": round(g_end, 3),
                    "units": summary}, indent=2) + "\n")
    return summary


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Record both ORPHE units and resample them to a camera fps grid.")
    parser.add_argument("--fps", type=float, default=30.0,
                        help="target frame rate of the output grid (default: 30)")
    parser.add_argument("--seconds", type=float, default=10.0,
                        help="recording length in seconds (default: 10)")
    parser.add_argument("--units", type=int, default=2,
                        help="how many units to record (default: 2)")
    parser.add_argument("--out", default="recordings",
                        help="output directory (default: recordings/)")
    parser.add_argument("--sync-flash", action="store_true",
                        help="blink both LEDs before recording as a video sync marker")
    parser.add_argument("--tolerance", type=float, default=0.5,
                        help="max distance to the nearest sample, in frames "
                             "(default: 0.5 = half a frame)")
    parser.add_argument("--rescan", action="store_true",
                        help="ignore the address cache when choosing units")
    parser.add_argument("--resample-only", metavar="SESSION_DIR",
                        help="do not record; re-derive the fps grid of an existing session")
    args = parser.parse_args(argv)
    if args.fps <= 0:
        parser.error("--fps must be > 0")
    if args.seconds <= 0 and not args.resample_only:
        parser.error("--seconds must be > 0")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.resample_only:
        resample_session(args.resample_only, args.fps, tolerance=args.tolerance)
        return 0
    try:
        return asyncio.run(capture(args))
    except KeyboardInterrupt:
        print("\nCtrl+C - stopped.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
