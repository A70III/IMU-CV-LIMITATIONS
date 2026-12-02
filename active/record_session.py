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
import bisect
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace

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
from paths import SESSION_ROOT  # noqa: E402   one take root for every writer

# `serial` = the unit's packet counter (v3 only; 0 for v2 frames),
# `sample_in_packet` = index within that packet (0-3 for v3, always 0 for v2).
#
# `device_ms` is what orphe_core derives for each sample, and it is NOT monotonic:
# measured on hardware, one packet runs base+0, +14, +24, +29 ms while the next
# packet starts at base+20, so the last samples of a packet sit *after* the next
# packet's timestamp. The reliable part is the per-packet timestamp itself.
# Sampling time is therefore reconstructed from `serial` and `sample_in_packet`
# (see fit_clock), and device_ms is kept only as an audit trail.
# v3 packs four samples per packet every ~20 ms, i.e. one sample per 5 ms. The
# per-sample offsets that orphe_core reports are not usable (they overrun the
# next packet), so spacing is rebuilt from this constant.
SAMPLE_PERIOD_MS = 5.0

RAW_COLUMNS = [
    "seq", "serial", "sample_in_packet", "packet_ms", "device_ms", "host_ms",
    "ax", "ay", "az", "gx", "gy", "gz", "qw", "qx", "qy", "qz",
]
FPS_COLUMNS = [
    "frame", "t_rel_s", "host_ms", "dev_index", "src_seq", "ndist_ms",
    "ax", "ay", "az", "gx", "gy", "gz", "qw", "qx", "qy", "qz",
]
NUMERIC = RAW_COLUMNS[6:]


# --------------------------------------------------------------------------- #
# capture
# --------------------------------------------------------------------------- #
class UnitRecorder:
    """Collects one unit's samples into a raw CSV, joined per sample.

    `SensorValuesData` fires its callbacks in a fixed order for every sample
    (acc -> gyro -> quat), so the quat callback is the point where a row is
    complete. Joining that way keeps one CSV row per sample instead of three.
    """

    def __init__(self, address, orphe, raw_path, t0_host):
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
        # shared session origin (same value for every unit): otherwise each unit
        # would count from its own first packet and the two traces would be
        # offset by the difference of their arrival times - tens of ms, which is
        # most of a 60 fps frame.
        self._t0_host = t0_host
        self.rows = 0
        self.first_device_ms = None
        self.last_device_ms = None
        self.dropped_packets = 0

    def _host_ms(self):
        return (time.monotonic() - self._t0_host) * 1000.0

    def on_acc(self, acc):
        sip = int(getattr(acc, "packet_number", 0))
        if sip == 0 or self._packet_base is None:
            # the first sample of a packet carries the packet's own timestamp;
            # later samples carry offsets that overrun the next packet, so keep
            # the base and rebuild spacing ourselves (SAMPLE_PERIOD_MS per slot).
            self._packet_base = acc.timestamp
        self._pending = {
            "serial": int(getattr(acc, "serial_number", 0) or 0),
            "sample_in_packet": sip,
            "packet_ms": self._packet_base,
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
            self._seq, p["serial"], p["sample_in_packet"], p["packet_ms"],
            p["device_ms"], p["host_ms"],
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

    orphes, recorders, infos = {}, [], {}
    for addr, (orphe, err) in zip(targets, results):
        if orphe is None:
            print(f"  x {unit_label(addr)}: {err}")
            continue
        orphes[addr] = orphe
        infos[addr] = await orphe.read_device_information()
        print(f"  + {unit_label(addr)} ({addr}) LR={infos[addr].lr}")

    if not orphes:
        print("nothing connected")
        return 1

    try:
        if args.sync_flash:
            print("\nSync flash (record the LEDs in the video):")
            await sync_flash([SimpleNamespace(orphe=o, label=unit_label(a))
                              for a, o in orphes.items()])
            await asyncio.sleep(1.0)

        # t0 is the shared origin for the whole session: frame 0 of the fps grid
        # is this instant, for every unit. Start every stream right after it.
        t0_host = time.monotonic()
        t_start = time.time()
        for addr, orphe in orphes.items():
            rec = UnitRecorder(addr, orphe,
                               session_dir / f"{unit_label(addr)}_raw.csv",
                               t0_host=t0_host)
            rec.attach()
            rec.info = infos[addr]
            recorders.append(rec)
        for r in recorders:
            await r.orphe.start_sensor_values_notification()

        print(f"\nRecording {args.seconds:.1f}s ... (Ctrl+C to stop early)")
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
        "interp": args.interp,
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
    resample_session(session_dir, args.fps,
                     tolerance=args.tolerance, interp=args.interp)
    print(f"\nSession: {session_dir}")
    return 0


# --------------------------------------------------------------------------- #
# resampling
# --------------------------------------------------------------------------- #
def load_raw(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def sample_axis(row, basis):
    """Sample time on the chosen device axis (before the linear fit)."""
    if basis == "device_pkt":
        return float(row["packet_ms"]) + SAMPLE_PERIOD_MS * float(row["sample_in_packet"])
    if basis == "serial":
        return float(row["serial"]) * 4 + float(row["sample_in_packet"])
    if basis == "device_ms":
        return float(row["device_ms"])
    return float(row["seq"])


def fit_clock(rows):
    """Least-squares fit host_ms = a * x + b for one unit.

    `x` is the device clock when it behaves like a clock (v3 frames), because
    that makes the fit immune to lost packets: a dropped packet removes a row
    without moving the time axis, so the rest of the recording is not shifted.
    For v2 frames - whose "timestamp" is a counter, not a clock - and for
    anything non-monotonic we fall back to the sample index.

    The residual RMS says how much the arrivals wander around the fitted line
    (BLE bursts). It does not directly limit the fps grid: what matters there is
    the distance from a grid point to the nearest sample, which is reported per
    frame as ndist_ms.
    """
    n = len(rows)
    if n < 2:
        return None
    hosts = [float(r["host_ms"]) for r in rows]
    seqs = [float(r["seq"]) for r in rows]
    devs = [float(r["device_ms"]) for r in rows]

    def non_decreasing(values):
        return all(b >= a for a, b in zip(values, values[1:]))

    host_span = hosts[-1] - hosts[0]

    # Best: the device's own packet clock. Packet timestamps are 1 ms resolved and
    # do not move with BLE jitter, so the fitted line is the true sample spacing.
    basis, xs, packet_rows = "seq", seqs, []
    bases = [r.get("packet_ms") for r in rows]
    if bases and all(x not in (None, "") for x in bases):
        base_vals = [float(x) for x in bases]
        if non_decreasing(base_vals) and base_vals[-1] > base_vals[0]:
            dev_span = base_vals[-1] - base_vals[0]
            if host_span > 0 and abs(dev_span - host_span) <= 0.25 * host_span:
                basis, xs = "device_pkt", base_vals
                packet_rows = [i for i, r in enumerate(rows)
                               if float(r["sample_in_packet"]) == 0.0]

    # Next best: serial * 4 + sample_in_packet - monotonic and does not advance
    # on lost packets, unlike the row index.
    if basis == "seq":
        serials = [r.get("serial") for r in rows]
        if serials and all(x not in (None, "") for x in serials):
            idx = [float(r["serial"]) * 4 + float(r["sample_in_packet"]) for r in rows]
            if non_decreasing(idx) and idx[-1] > idx[0]:
                basis, xs = "serial", idx
    if basis == "seq" and non_decreasing(devs):
        host_span = hosts[-1] - hosts[0]
        dev_span = devs[-1] - devs[0]
        if host_span > 0 and abs(dev_span - host_span) <= 0.25 * host_span:
            basis, xs = "device_ms", devs

    # Fit on packet-start rows only when using the packet clock: the four samples
    # of a packet share one timestamp, so including them would fake precision.
    fit_pairs = [(xs[i], hosts[i]) for i in packet_rows] if basis == "device_pkt" \
        else list(zip(xs, hosts))
    if len(fit_pairs) < 2:
        return None
    mx, my = statistics.fmean(x for x, _ in fit_pairs), statistics.fmean(y for _, y in fit_pairs)
    sxx = sum((x - mx) ** 2 for x, _ in fit_pairs)
    if sxx == 0:
        return None
    a = sum((x - mx) * (y - my) for x, y in fit_pairs) / sxx
    b = my - a * mx
    resid = [y - (a * x + b) for x, y in fit_pairs]
    rms = (sum(r * r for r in resid) / len(fit_pairs)) ** 0.5
    first = a * sample_axis(rows[0], basis) + b
    last = a * sample_axis(rows[-1], basis) + b
    span = last - first
    return {"a": a, "b": b, "rms_ms": rms, "basis": basis, "n": n,
            "fit_points": len(fit_pairs),
            "first_ms": first, "last_ms": last,
            "hz": (n - 1) / (span / 1000.0) if span > 0 else 0.0}


def resample_session(session_dir, fps, tolerance=0.5, interp="linear"):
    """Project every unit's raw stream onto one shared fps grid.

    Frame k sits at k / fps seconds after the session origin (t0 taken in
    capture()), which is the instant recording started - so frame k is the
    sample the video frame k should be paired with.
    """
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
        if len(u["rows"]) < 10 or not (10.0 <= fit["hz"] <= 2000.0):
            broken.append(u)
        else:
            usable.append(u)
    for u in broken:
        print(f"  ! {u['name']}: only {len(u['rows'])} sample(s), "
              f"{u['fit']['hz']:.0f} Hz - excluded (link died?); "
              f"its fps file will be empty")

    if not usable:
        print("no unit produced enough data to resample")
        return {}

    # Union grid: frame 0 is the session origin, the end is the longest capture.
    # A short trace becomes blank frames instead of shortening the video.
    g_end = max(u["fit"]["last_ms"] for u in usable)
    frames = max(1, int(g_end / period_ms) + 1)
    print(f"Grid: {frames} frames @ {fps:g} fps ({frames / fps:.2f}s from session start, "
          f"tolerance {tolerance * period_ms:.1f} ms, interp={interp})")

    summary = {}
    for u in usable:
        rows, fit = u["rows"], u["fit"]
        def axis_value(r):
            return sample_axis(r, fit["basis"])

        # keep rows aligned with their fitted times
        pairs = sorted((fit["a"] * axis_value(r) + fit["b"], r) for r in rows)
        times = [t for t, _ in pairs]

        out_path = session_dir / f"{u['name']}_{fps:g}fps.csv"
        missing = 0
        gap = 0
        max_gap = 0
        dists = []
        with open(out_path, "w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(FPS_COLUMNS)
            for k in range(frames):
                t = k * period_ms
                i = bisect.bisect_left(times, t)
                nearest = None
                for j in (i - 1, i):
                    if 0 <= j < len(times):
                        if nearest is None or abs(times[j] - t) < abs(times[nearest] - t):
                            nearest = j

                row = None
                dist = None
                src = ""
                dev_out = None
                if (interp == "linear" and 0 < i < len(times)
                        and times[i] - times[i - 1] <= 2 * tolerance * period_ms):
                    t_lo, t_hi = times[i - 1], times[i]
                    w = 0.0 if t_hi == t_lo else (t - t_lo) / (t_hi - t_lo)
                    lo, hi = pairs[i - 1][1], pairs[i][1]
                    row = {c: float(lo[c]) + (float(hi[c]) - float(lo[c])) * w
                           for c in NUMERIC}
                    dev_out = axis_value(lo) + (axis_value(hi) - axis_value(lo)) * w
                    dist = min(t - t_lo, t_hi - t)
                    src = lo["seq"]

                if row is None and nearest is not None and abs(times[nearest] - t) <= tolerance * period_ms:
                    r = pairs[nearest][1]
                    row = {c: float(r[c]) for c in NUMERIC}
                    dev_out = axis_value(r)
                    dist = abs(times[nearest] - t)
                    src = r["seq"]

                if row is None:
                    missing += 1
                    gap += 1
                    max_gap = max(max_gap, gap)
                    writer.writerow([k, f"{k / fps:.4f}", f"{t:.3f}", "", "", ""] + [""] * 10)
                    continue

                gap = 0
                dists.append(dist)
                writer.writerow([k, f"{k / fps:.4f}", f"{t:.3f}",
                                 f"{dev_out:.3f}", src, f"{dist:.3f}"]
                                + [f"{row[c]:.6f}" for c in NUMERIC])

        coverage = 100.0 * (frames - missing) / frames
        summary[u["name"]] = {
            "frames": frames, "missing": missing,
            "coverage_pct": round(coverage, 2),
            "max_gap_frames": max_gap,
            "ndist_ms_mean": round(statistics.fmean(dists), 3) if dists else None,
            "ndist_ms_max": round(max(dists), 3) if dists else None,
            "fit_basis": fit["basis"],
            "fit_rms_ms": round(fit["rms_ms"], 2),
            "measured_hz": round(fit["hz"], 2),
        }
        print(f"  {u['name']}: {len(rows)} raw samples "
              f"({fit['hz']:.1f} Hz, fit on {fit['basis']}, RMS {fit['rms_ms']:.2f} ms) "
              f"-> {frames - missing}/{frames} frames ({coverage:.1f}%), "
              f"max gap {max_gap}, nearest sample within "
              f"{summary[u['name']]['ndist_ms_max']} ms")
        if coverage < 90.0:
            print(f"      ! {u['name']} covers only {coverage:.1f}% of the grid - "
                  f"check its link before trusting the pairing")

    (session_dir / f"resample_{fps:g}fps.json").write_text(
        json.dumps({"fps": fps, "interp": interp, "tolerance_frames": tolerance,
                    "grid_frames": frames,
                    "units": summary}, indent=2) + "\n")
    return summary


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Record both ORPHE units and resample them to a camera fps grid.")
    parser.add_argument("--fps", type=float, default=60.0,
                        help="target frame rate of the output grid; default 60 = "
                             "iPhone 13 video")
    parser.add_argument("--seconds", type=float, default=10.0,
                        help="recording length in seconds (default: 10)")
    parser.add_argument("--units", type=int, default=2,
                        help="how many units to record (default: 2)")
    parser.add_argument("--out", default=str(SESSION_ROOT),
                        help="output directory for a new take "
                             f"(default: {SESSION_ROOT})")
    parser.add_argument("--sync-flash", action="store_true",
                        help="blink both LEDs before recording as a video sync marker")
    parser.add_argument("--interp", choices=("linear", "nearest"), default="linear",
                        help="how to fill a grid frame: linear interpolation between "
                             "the two bracketing samples, or the nearest sample "
                             "(default: linear)")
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
        resample_session(args.resample_only, args.fps,
                         tolerance=args.tolerance, interp=args.interp)
        return 0
    try:
        return asyncio.run(capture(args))
    except KeyboardInterrupt:
        print("\nCtrl+C - stopped.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
