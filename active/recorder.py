"""
Session recorder - one folder per take, IMU CSVs and the camera video together.

Why a folder and not a file
---------------------------
An experiment session is useless unless the IMU rows and the video frames can be
put back on one timeline, so everything that belongs to one "take" is written
side by side and described by one `meta.json`.

    recordings/<name>_<YYYYmmdd-HHMMSS>/
        meta.json                    what was recorded, from which unit, with what ranges
        sensors/unit_1_raw.csv       every sample: counts + physical units + quaternion
        sensors/unit_1_200hz.csv     nearest sample on the configured-hz grid
        sensors/unit_2_raw.csv
        sensors/unit_2_200hz.csv
        packets/unit_1_packets.csv   raw BLE payloads (hex) - audit only, --no-hex to drop
        packets/unit_2_packets.csv
        video/camera.mp4             H.264 from AVAssetWriter (hardware encode)
        video/camera_index.csv       one row per frame: pts + host time, the sync ground truth
        sync/markers.json            LED flash times (start x3, end x1) for clock validation
        relative.csv                 the live "angle between the units" numbers, 10 Hz

Value levels, deliberately all three
------------------------------------
`counts` is the lossless channel: `converted = count / 32768 * range` and both
operations are exact in float64, so counts and physical units carry the same
information - keeping both costs six integer columns and removes any doubt about
what a downstream reader's float32 conversion did to the data.

Quaternion has no range scaling, so it is stored normalised only (its counts are
`value * 32768` by construction - storing them would be four redundant columns).

Time base
---------
Three clocks, none usable alone (see `record_session.py` for the original
analysis). Per row we keep:

    t_ms        reconstructed device time: packet_ms + 5 ms * sample_in_packet
    device_ms   what orphe_core derived - NOT monotonic, kept as an audit trail
    host_ms     time.monotonic() at arrival, relative to the session origin

`host_ms` is the one both units share, so the clock fit (`host = a*x + b`) and
the LED markers in `sync/markers.json` are what ultimately line the IMU up with
the video.
"""

import csv
import json
import platform
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import sensor_bus
from paths import REPO_ROOT, SESSION_ROOT   # layout lives in exactly one place

# v3 packs four samples per BLE packet, one packet every ~20 ms.
SAMPLE_PERIOD_MS = 5.0
COUNTS = 32768.0
ACC_GAIN = (2, 4, 8, 16)          # g, indexed by device_information.range.acc
GYRO_GAIN = (250, 500, 1000, 2000)  # deg/s, indexed by range.gyro

# Columns shared by the raw file and the hz grid, so both open the same way.
VALUE_COLUMNS = [
    "serial", "sample_in_packet", "t_ms", "device_ms", "host_ms",
    "ax_cnt", "ay_cnt", "az_cnt", "gx_cnt", "gy_cnt", "gz_cnt",
    "ax_g", "ay_g", "az_g", "gx_dps", "gy_dps", "gz_dps",
    "qw", "qx", "qy", "qz",
]
RAW_COLUMNS = ["seq", "acc_range_g", "gyro_range_dps"] + VALUE_COLUMNS
GRID_COLUMNS = ["grid_index", "t_grid_ms", "ndist_ms", "src_seq"] + VALUE_COLUMNS
PACKET_COLUMNS = ["host_ms", "len", "type", "serial", "hex"]

# `relative.csv`: the number the page shows, one row per `RELATIVE.update()`.
# `_p` = proximal unit, `_d` = distal unit; which number that is comes from
# meta.json ("relative": {"units": {...}}), because swapping the mounts swaps the
# sign of every angle in this file and nothing else.
RELATIVE_COLUMNS = [
    "host_ms", "ok", "reason", "stale",
    "offset_deg", "total_deg", "total_raw_deg", "signed_deg",
    "axis_x", "axis_y", "axis_z", "axis_source", "scatter_deg", "state",
    "gravity_deg", "convention_deg",
    "drift_deg", "tared", "tare_age_s", "tare_invalidated",
    "compensated", "bias_locked", "drift_dps",
    "bias_p_dps", "bias_d_dps", "psi_p_deg", "psi_d_deg",
    "quiet_p", "quiet_d",
    "age_p_ms", "age_d_ms", "skew_ms",
    "quat_host_ms_p", "quat_host_ms_d",
    "rel_w", "rel_x", "rel_y", "rel_z",
    "qw_p", "qx_p", "qy_p", "qz_p",
    "qw_d", "qx_d", "qy_d", "qz_d",
]

_SAFE = re.compile(r"[^\w.-]+", re.UNICODE)


def session_name(raw, fallback="session"):
    """Filesystem-safe, still recognisable name for one take."""
    name = _SAFE.sub("-", (raw or "").strip()).strip("-._")
    return (name[:60] or fallback)


def _cnt(value):
    """int16 counts from the normalised value - exact, see the module docstring."""
    return int(round(float(value) * COUNTS))


def _num(value):
    return "{:.6f}".format(float(value))


def _fmt(value, digits=3):
    """Fixed-point text, empty when the value does not exist in this row.

    `relative.csv` is mostly diagnostics, so "no axis yet" has to be visibly
    different from "axis = 0": an empty cell, never 0.
    """
    return "" if value is None else f"{float(value):.{digits}f}"


class UnitSink:
    """Writes one unit's samples.

    `orphe_core` fires the callbacks in a fixed order per sample
    (acc -> converted acc -> gyro -> converted gyro -> quat), so the quat
    callback is the point where a row is complete - one CSV row per sample
    instead of five.
    """

    def __init__(self, address, label, number, info, sensors_dir, hz,
                 hex_packets, t0):
        self.address = address
        self.label = label
        self.number = number
        self.hz = hz
        self.grid_period = 1000.0 / hz if hz > 0 else 0.0
        self.t0 = t0
        self.acc_range = self._gain(ACC_GAIN, getattr(info.range, "acc", 0))
        self.gyro_range = self._gain(GYRO_GAIN, getattr(info.range, "gyro", 0))
        self.info = info

        stem = label
        self.raw_path = sensors_dir / f"{stem}_raw.csv"
        self.grid_path = sensors_dir / f"{stem}_{hz:g}hz.csv"
        self._raw_fh = open(self.raw_path, "w", newline="")
        self._raw = csv.writer(self._raw_fh)
        self._raw.writerow(RAW_COLUMNS)
        self._grid_fh = open(self.grid_path, "w", newline="")
        self._grid = csv.writer(self._grid_fh)
        self._grid.writerow(GRID_COLUMNS)

        self._pkt_fh = None
        self._pkt = None
        self.packet_path = None
        if hex_packets:
            self.packet_path = sensors_dir.parent / "packets" / f"{stem}_packets.csv"
            self.packet_path.parent.mkdir(parents=True, exist_ok=True)
            self._pkt_fh = open(self.packet_path, "w", newline="")
            self._pkt = csv.writer(self._pkt_fh)
            self._pkt.writerow(PACKET_COLUMNS)

        # per-sample scratch
        self._p = None
        self._packet_ms = None
        self._seq = 0

        # counters reported in meta.json / on the dashboard
        self.rows = 0
        self.grid_rows = 0
        self.packets = 0
        self.lost_events = 0
        self.lost_samples = 0
        self.serial_gaps = 0
        self.reconnects = 0
        self.first_host_ms = None
        self.last_host_ms = None
        self.first_t_ms = None
        self.last_t_ms = None
        self._serial_prev = None

        # grid state
        self._next_grid = None
        self._grid_prev = None      # (t_ms, seq, values) of the previous sample
        self._grid_last_seq = None
        self.grid_clipped = False   # hz above the sample rate: slots repeat a sample

    # -- config helpers ---------------------------------------------------- #
    @staticmethod
    def _gain(table, index):
        return table[index] if isinstance(index, int) and 0 <= index < len(table) else None

    # -- callbacks (called from the BLE engine, on the asyncio thread) ------ #
    def on_acc(self, acc):
        self._p = {"ax_cnt": _cnt(acc.x), "ay_cnt": _cnt(acc.y), "az_cnt": _cnt(acc.z)}

    def on_cacc(self, acc):
        if self._p is not None:
            self._p.update(ax_g=_num(acc.x), ay_g=_num(acc.y), az_g=_num(acc.z))

    def on_gyro(self, gyro):
        if self._p is not None:
            self._p.update(gx_cnt=_cnt(gyro.x), gy_cnt=_cnt(gyro.y), gz_cnt=_cnt(gyro.z))

    def on_cgyro(self, gyro):
        if self._p is not None:
            self._p.update(gx_dps=_num(gyro.x), gy_dps=_num(gyro.y), gz_dps=_num(gyro.z))

    def on_quat(self, quat):
        p = self._p
        if p is None:
            return
        self._p = None

        sip = int(getattr(quat, "packet_number", 0) or 0)
        serial = int(getattr(quat, "serial_number", 0) or 0)
        device_ms = int(getattr(quat, "timestamp", 0) or 0)
        # sample 0 of a packet carries the packet timestamp; the deltas attached
        # to samples 1-3 overrun the next packet, so rebuild spacing from the
        # constant instead (measured on hardware, see record_session.py).
        if sip == 0 or self._packet_ms is None:
            self._packet_ms = device_ms
        t_ms = self._packet_ms + SAMPLE_PERIOD_MS * sip
        host_ms = (time.monotonic() - self.t0) * 1000.0

        for key in ("ax_cnt", "ay_cnt", "az_cnt", "gx_cnt", "gy_cnt", "gz_cnt"):
            p.setdefault(key, 0)
        for key in ("ax_g", "ay_g", "az_g", "gx_dps", "gy_dps", "gz_dps"):
            p.setdefault(key, "0.000000")

        self._raw.writerow([
            self._seq, self.acc_range, self.gyro_range, serial, sip, f"{t_ms:.3f}",
            device_ms, f"{host_ms:.3f}",
            p["ax_cnt"], p["ay_cnt"], p["az_cnt"],
            p["gx_cnt"], p["gy_cnt"], p["gz_cnt"],
            p["ax_g"], p["ay_g"], p["az_g"],
            p["gx_dps"], p["gy_dps"], p["gz_dps"],
            _num(quat.w), _num(quat.x), _num(quat.y), _num(quat.z),
        ])

        values = [
            serial, sip, f"{t_ms:.3f}", device_ms, f"{host_ms:.3f}",
            p["ax_cnt"], p["ay_cnt"], p["az_cnt"],
            p["gx_cnt"], p["gy_cnt"], p["gz_cnt"],
            p["ax_g"], p["ay_g"], p["az_g"],
            p["gx_dps"], p["gy_dps"], p["gz_dps"],
            _num(quat.w), _num(quat.x), _num(quat.y), _num(quat.z),
        ]
        self._feed_grid(t_ms, self._seq, values)

        self._seq += 1
        self.rows += 1
        if self._serial_prev is not None:
            if serial < self._serial_prev:
                self.reconnects += 1      # counter restarted: link was re-established
            elif serial - self._serial_prev > 1:
                self.serial_gaps += 1
        self._serial_prev = serial
        if self.first_host_ms is None:
            self.first_host_ms = host_ms
            self.first_t_ms = t_ms
        self.last_host_ms = host_ms
        self.last_t_ms = t_ms

    def on_packet(self, data):
        if self._pkt is None:
            return
        host_ms = (time.monotonic() - self.t0) * 1000.0
        serial = int.from_bytes(data[1:3], "big") if len(data) >= 3 and data[0] == 50 else 0
        self._pkt.writerow([f"{host_ms:.3f}", len(data), data[0] if data else -1,
                            serial, bytes(data).hex()])
        self.packets += 1

    def note_loss(self, prev_serial, cur_serial):
        self.lost_events += 1
        missing = int(cur_serial) - int(prev_serial) - 1
        if missing > 0:
            self.lost_samples += missing

    # -- hz grid ----------------------------------------------------------- #
    def _feed_grid(self, t_ms, seq, values):
        """Emit the sample nearest to each grid slot.

        The raw stream runs at ~200 Hz whatever the dashboard says; the grid is
        what makes 'expected = hz * seconds' a meaningful number, because the
        grid is the only file that actually is at `hz`.
        """
        if self.grid_period <= 0:
            return
        if self._next_grid is None:
            self._next_grid = t_ms
        while self._next_grid <= t_ms + 1e-9:
            prev = self._grid_prev
            if prev is not None and abs(prev[0] - self._next_grid) < abs(t_ms - self._next_grid):
                use_t, use_seq, use_values = prev
            else:
                use_t, use_seq, use_values = t_ms, seq, values
            ndist = abs(use_t - self._next_grid)
            if use_seq == self._grid_last_seq:
                # hz is faster than the sensors: do not invent samples
                self._grid.writerow([self.grid_rows, f"{self._next_grid:.3f}",
                                     f"{ndist:.3f}", ""] + [""] * len(VALUE_COLUMNS))
                self.grid_clipped = True
            else:
                self._grid.writerow([self.grid_rows, f"{self._next_grid:.3f}",
                                     f"{ndist:.3f}", use_seq] + use_values)
                self._grid_last_seq = use_seq
            self.grid_rows += 1
            self._next_grid += self.grid_period
        self._grid_prev = (t_ms, seq, values)

    # -- lifecycle --------------------------------------------------------- #
    def flush(self):
        for fh in (self._raw_fh, self._grid_fh, self._pkt_fh):
            if fh is not None:
                try:
                    fh.flush()
                except OSError:
                    pass

    def close(self):
        self.flush()
        for fh in (self._raw_fh, self._grid_fh, self._pkt_fh):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        self._pkt_fh = None

    @property
    def duration_s(self):
        if self.first_host_ms is None or self.last_host_ms is None:
            return 0.0
        return max(0.0, (self.last_host_ms - self.first_host_ms) / 1000.0)

    def stats(self, wall_s):
        span = self.duration_s
        # expected is config-driven on purpose: `hz` (the dashboard's nominal
        # field) times the seconds the take has been open. The grid file is the
        # only stream that actually is at `hz`, so this is the number that says
        # whether the take is keeping up - the raw stream runs at ~200 Hz
        # regardless and is reported separately as measured_hz.
        expected = max(0, int(round(self.hz * wall_s)))
        # Device-clock span is the honest sampling rate: it does not care how
        # jittery the BLE arrivals were. Host span is the fallback for a
        # reconnect that reset the counter.
        if self.first_t_ms is not None and self.last_t_ms is not None \
                and self.last_t_ms > self.first_t_ms:
            dev_span = (self.last_t_ms - self.first_t_ms) / 1000.0
            measured_hz = (self.rows - 1) / dev_span if dev_span > 0 else 0.0
        else:
            measured_hz = self.rows / span if span > 0 else 0.0
        return {
            "label": self.label,
            "number": self.number,
            "address": self.address,
            "lr": getattr(self.info, "lr", None),
            "battery": getattr(self.info, "battery", None),
            "acc_range_g": self.acc_range,
            "gyro_range_dps": self.gyro_range,
            "samples": self.rows,
            "packets": self.packets,
            "measured_hz": round(measured_hz, 2),
            "duration_s": round(span, 3),
            "grid_hz": self.hz,
            "grid_rows": self.grid_rows,
            "grid_expected": expected,
            "grid_coverage_pct": round(100.0 * self.grid_rows / expected, 2)
            if expected and wall_s >= 0.5 else None,
            "grid_clipped": self.grid_clipped,
            "packet_loss_events": self.lost_events,
            "packet_loss_samples": self.lost_samples,
            "serial_gaps": self.serial_gaps,
            "reconnects": self.reconnects,
            "session_seconds": round(wall_s, 3),
        }


class RelativeSink:
    """Writes the live relative-orientation numbers into the take folder.

    One row per `RelativeState.update()` (10 Hz, the same tick the page reads), so
    the CSV and what the operator saw on screen cannot be different numbers.

    Why this file exists at all: every number in it is *derived* - the angle
    between the two units, the fitted joint axis, the flexion sign, the gyro-bias
    estimates and the yaw correction they integrate into. Without it a take only
    has raw IMU + video, and reproducing "the dashboard said 34 deg" means re-running
    the whole live estimator against the CSVs and hoping the tuning matches.

    Time base: `host_ms` is the take origin, the same one in `sensors/*.csv` and
    `video/camera_index.csv`, so a row lines up with both. The two quaternions a row
    was computed from arrived at *different* instants - `quat_host_ms_p`/`_d` and
    `skew_ms` say by how much, and `age_p_ms`/`age_d_ms` say the same thing from the
    session's side. That is the difference between a real 20 deg and a 20 deg that
    came from one unit's stale sample looking confident.
    """

    def __init__(self, directory, t0):
        self.path = Path(directory) / "relative.csv"
        self.t0 = t0
        self._fh = open(self.path, "w", newline="")
        self._csv = csv.writer(self._fh)
        self._csv.writerow(RELATIVE_COLUMNS)
        self.rows = 0
        self.ok_rows = 0
        self.stale_rows = 0
        self.first_host_ms = None
        self.last_host_ms = None
        self.max_skew_ms = None
        self.proximal = None
        self.distal = None

    def _rel_ms(self, stamp):
        """A monotonic stamp on the take's own axis (host_ms), or None."""
        return None if not stamp else (float(stamp) - self.t0) * 1000.0

    def write(self, block):
        """Append one row from a `RelativeState` block (dict)."""
        if self._fh is None:
            return
        host_ms = (time.monotonic() - self.t0) * 1000.0
        numbers = block.get("numbers") or {}
        if numbers:
            self.proximal = numbers.get("proximal", self.proximal)
            self.distal = numbers.get("distal", self.distal)
        key_p, key_d = str(self.proximal or 2), str(self.distal or 1)
        ages = block.get("ages_ms") or {}
        stamps = block.get("quat_t") or {}
        host_p = self._rel_ms(stamps.get(key_p))
        host_d = self._rel_ms(stamps.get(key_d))
        skew = (host_p - host_d) if host_p is not None and host_d is not None else None
        axis = (block.get("axis") or [None, None, None]) + [None, None, None]
        bias = block.get("bias_dps") or {}
        psi = block.get("psi_deg") or {}
        quiet = block.get("quiet_samples") or {}
        rel = block.get("rel_quat") or (None,) * 4
        quat_p = block.get("quat_p") or (None,) * 4
        quat_d = block.get("quat_d") or (None,) * 4
        ok = bool(block.get("ok"))
        stale = bool(block.get("stale"))

        self._csv.writerow([
            f"{host_ms:.3f}", int(ok), block.get("reason") or "", int(stale),
            _fmt(block.get("offset")), _fmt(block.get("total")),
            _fmt(block.get("total_raw")), _fmt(block.get("signed")),
            _fmt(axis[0]), _fmt(axis[1]), _fmt(axis[2]),
            block.get("axis_source") or "", _fmt(block.get("scatter")),
            block.get("state") or "",
            _fmt(block.get("gravity")), _fmt(block.get("convention")),
            _fmt(block.get("drift")), int(bool(block.get("tared"))),
            _fmt(block.get("tare_age_s"), 1), block.get("tare_invalidated") or "",
            int(bool(block.get("compensated"))), int(bool(block.get("bias_locked"))),
            _fmt(block.get("drift_dps"), 4),
            _fmt(bias.get(key_p), 4), _fmt(bias.get(key_d), 4),
            _fmt(psi.get(key_p), 3), _fmt(psi.get(key_d), 3),
            quiet.get(key_p, ""), quiet.get(key_d, ""),
            _fmt(ages.get(key_p), 1), _fmt(ages.get(key_d), 1), _fmt(skew, 1),
            _fmt(host_p, 1), _fmt(host_d, 1),
        ] + [_num(v) if v is not None else "" for v in rel]
          + [_num(v) if v is not None else "" for v in quat_p]
          + [_num(v) if v is not None else "" for v in quat_d])

        self.rows += 1
        self.ok_rows += int(ok)
        self.stale_rows += int(stale)
        self.first_host_ms = host_ms if self.first_host_ms is None else self.first_host_ms
        self.last_host_ms = host_ms
        if skew is not None:
            self.max_skew_ms = (abs(skew) if self.max_skew_ms is None
                                else max(self.max_skew_ms, abs(skew)))

    def flush(self):
        if self._fh is not None:
            try:
                self._fh.flush()
            except OSError:
                pass

    def close(self):
        self.flush()
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
        self._fh = None

    def stats(self):
        span = 0.0
        if self.first_host_ms is not None and self.last_host_ms is not None:
            span = max(0.0, (self.last_host_ms - self.first_host_ms) / 1000.0)
        return {
            "file": str(self.path),
            "rows": self.rows,
            "ok_rows": self.ok_rows,
            "stale_rows": self.stale_rows,
            "measured_hz": (round((self.rows - 1) / span, 2)
                            if span >= 0.5 and self.rows > 1 else None),
            "duration_s": round(span, 3),
            "max_skew_ms": round(self.max_skew_ms, 1) if self.max_skew_ms is not None else None,
            "units": {"proximal": self.proximal, "distal": self.distal},
            "columns": RELATIVE_COLUMNS,
        }


class SessionRecorder:
    """Owns one recording: the folder, the sinks, the video and meta.json."""
    def __init__(self, root=SESSION_ROOT, hz=200.0, hex_packets=True,
                 max_seconds=0.0, note=""):
        self.root = Path(root)
        self.hz = float(hz)
        self.hex_packets = bool(hex_packets)
        self.max_seconds = float(max_seconds or 0.0)
        self.note = note
        self.warning = None
        self.recording = False
        self.name = None
        self.dir = None
        self.t0 = None
        self.started_wall = None
        self.started_monotonic = None
        self.sinks = {}
        self.markers = []
        self.camera = None
        self.relative = None
        self.video_stats = None
        self.sensor_only = None
        self.error = None
        self._unit_info = {}
        self._relative_stats = None
        self._final = None

    # -- start / stop ------------------------------------------------------ #
    def start(self, units, camera=None, name=""):
        """`units` = {address: {"label","number","info"}}.

        Returns the session dictionary. Raises on an unwritable destination -
        better to fail before the user thinks a take is being recorded.
        """
        if self.recording:
            raise RuntimeError("already recording")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.name = session_name(name)
        self.dir = self.root / f"{self.name}_{stamp}"
        suffix = 1
        while self.dir.exists():
            self.dir = self.root / f"{self.name}_{stamp}_{suffix}"
            suffix += 1
        sensors_dir = self.dir / "sensors"
        sensors_dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "sync").mkdir(parents=True, exist_ok=True)
        if camera is not None:
            # no camera, no empty folder pretending one was expected
            (self.dir / "video").mkdir(parents=True, exist_ok=True)

        self.t0 = time.monotonic()
        self.started_monotonic = self.t0
        self.started_wall = datetime.now(timezone.utc).astimezone()
        self.recording = True
        self.error = None
        self.markers = []
        self.video_stats = None
        self._unit_info = units
        # "video": null in meta.json means this take is sensor-only - a fact the
        # reader needs, not something to infer from an empty folder.
        self.sensor_only = camera is None

        for address, meta in units.items():
            self._open_unit(address, meta)

        # The relative-orientation numbers get their own file from the first
        # second, even when no tare has been taken yet: "the estimator had no
        # number here, and this is what it said" is data too.
        self.relative = RelativeSink(self.dir, self.t0)

        if camera is not None:
            self.camera = camera
            try:
                camera.start_recording(self.dir / "video", t0=self.t0)
            except Exception as exc:
                self.error = f"camera: {type(exc).__name__}: {exc}"

        self._write_meta(complete=False)
        return self.status()

    def _open_unit(self, address, meta):
        label = meta.get("label") or address[:8]
        if not meta.get("info"):
            return None
        sink = UnitSink(address, label, meta.get("number"), meta["info"],
                        self.dir / "sensors", self.hz, self.hex_packets, self.t0)
        self.sinks[address] = sink
        sensor_bus.subscribe(address, "acc", sink.on_acc)
        sensor_bus.subscribe(address, "cacc", sink.on_cacc)
        sensor_bus.subscribe(address, "gyro", sink.on_gyro)
        sensor_bus.subscribe(address, "cgyro", sink.on_cgyro)
        sensor_bus.subscribe(address, "quat", sink.on_quat)
        sensor_bus.subscribe(address, "packet", sink.on_packet)
        return sink

    def write_relative(self, block):
        """Append one relative-orientation row (called from the 10 Hz task)."""
        if self.relative is not None:
            self.relative.write(block)

    def attach_unit(self, address, label, number, info):
        """Open a sink for a unit that came up after the take started."""
        if not self.recording or address in self.sinks or info is None:
            return None
        self._unit_info[address] = {"label": label, "number": number, "info": info}
        print(f"  record: {label} joined the open take")
        return self._open_unit(address, self._unit_info[address])

    def on_unit_lost(self, prev_serial, cur_serial):
        for sink in self.sinks.values():
            sink.note_loss(prev_serial, cur_serial)

    def add_marker(self, kind, host_ms):
        self.markers.append({"kind": kind, "host_ms": round(float(host_ms), 3),
                             "wall": datetime.now(timezone.utc).astimezone().isoformat(
                                 timespec="milliseconds")})

    def elapsed_s(self):
        if self.started_monotonic is None:
            return 0.0
        return time.monotonic() - self.started_monotonic

    def stop(self):
        if not self.recording:
            return None
        self.recording = False
        wall_s = self.elapsed_s()
        # snapshot the per-unit numbers while the sinks still exist
        units = [sink.stats(wall_s) for sink in self.sinks.values()]

        if self.camera is not None:
            try:
                self.video_stats = self.camera.stop_recording()
            except Exception as exc:
                self.error = f"camera stop: {type(exc).__name__}: {exc}"
                self.video_stats = {"error": str(exc)}
            self.camera = None

        for address, sink in self.sinks.items():
            for kind, fn in (("acc", sink.on_acc), ("cacc", sink.on_cacc),
                             ("gyro", sink.on_gyro), ("cgyro", sink.on_cgyro),
                             ("quat", sink.on_quat), ("packet", sink.on_packet)):
                sensor_bus.unsubscribe(address, kind, fn)
            sink.close()

        relative_stats = None
        if self.relative is not None:
            relative_stats = self._relative_stats = self.relative.stats()
            self.relative.close()
            self.relative = None

        (self.dir / "sync" / "markers.json").write_text(
            json.dumps({"markers": self.markers, "hz": self.hz}, indent=2) + "\n")
        self._write_meta(complete=True, wall_s=wall_s)
        self._final = {
            "recording": False,
            "name": self.name,
            "dir": str(self.dir),
            "hz": self.hz,
            "elapsed_s": round(wall_s, 2),
            "max_seconds": self.max_seconds,
            "hex": self.hex_packets,
            "units": units,
            "video": self.video_stats,
            "sensor_only": self.sensor_only,
            "relative": relative_stats,
            "error": self.error,
            "warning": self.warning,
        }
        self.sinks = {}
        return self._final

    def flush(self):
        for sink in self.sinks.values():
            sink.flush()
        if self.relative is not None:
            self.relative.flush()
        camera = self.camera
        if camera is not None:
            try:
                camera.flush_recording()
            except Exception:
                pass

    def overrun(self):
        """True when --max-seconds has elapsed (safety stop)."""
        return self.max_seconds > 0 and self.elapsed_s() >= self.max_seconds

    # -- reporting --------------------------------------------------------- #
    def status(self):
        if not self.recording:
            return getattr(self, "_final", None)
        wall_s = self.elapsed_s()
        units = [sink.stats(wall_s) for sink in self.sinks.values()]
        video = None
        if self.camera is not None:
            try:
                video = self.camera.recording_status()
            except Exception:
                video = None
        return {
            "recording": True,
            "name": self.name,
            "dir": str(self.dir),
            "hz": self.hz,
            "elapsed_s": round(wall_s, 2),
            "max_seconds": self.max_seconds,
            "hex": self.hex_packets,
            "units": units,
            "video": video,
            "sensor_only": self.sensor_only,
            "relative": self.relative.stats() if self.relative is not None else None,
            "error": self.error,
            "warning": self.warning,
        }

    def _write_meta(self, complete, wall_s=None):
        def git_rev():
            try:
                return subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
                    capture_output=True, text=True, timeout=2).stdout.strip() or None
            except Exception:
                return None

        wall_s = self.elapsed_s() if wall_s is None else wall_s
        meta = {
            "session": self.dir.name,
            "name": self.name,
            "note": self.note,
            "complete": complete,
            "grid_hz": self.hz,
            "hex_packets": self.hex_packets,
            "max_seconds": self.max_seconds,
            "started": self.started_wall.isoformat(timespec="milliseconds"),
            "duration_s": round(wall_s, 3),
            "host": platform.node(),
            "python": platform.python_version(),
            "git_rev": git_rev(),
            "units": [sink.stats(wall_s) for sink in self.sinks.values()],
            "video": self.video_stats if complete else None,
            "sensor_only": self.sensor_only,
            "relative": (self.relative.stats() if self.relative is not None
                         else self._relative_stats),
            "markers": self.markers,
            "error": self.error,
            "warning": self.warning,
            "columns": {
                "raw": RAW_COLUMNS,
                "grid": GRID_COLUMNS,
                "packets": PACKET_COLUMNS if self.hex_packets else [],
                "relative": RELATIVE_COLUMNS,
            },
            "notes": [
                "counts are int16 raw values; g/dps = counts / 32768 * range",
                "t_ms = packet_ms + 5 ms * sample_in_packet (device_ms is not monotonic)",
                "host_ms is time.monotonic() relative to the session origin, shared by units",
                "camera_index.csv pairs each video frame with host_ms; markers.json holds LED flashes",
                "relative.csv is the live angle file: offset_deg is the number on the page, "
                "total_raw_deg is it before yaw-drift compensation, skew_ms is how far apart "
                "the two quaternions used for that row were",
            ],
        }
        try:
            (self.dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        except OSError as exc:
            print(f"! cannot write meta.json: {exc}", file=sys.stderr)
