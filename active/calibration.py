"""Guided calibration: measure the four things a mounting check needs, one per pose.

Why this exists
---------------
The dashboard's calibration used to be a single click: a one-second average of
whatever the two units were doing when the button was pressed. That is enough for a
tare in a quiet room and nothing else. Measured on this pair, three separate things
need three separate poses and their own validation:

    step       pose                                 what it produces
    ------------------------------------------------------------------------
    bias       both units flat on the table, 45 s   gyro bias (3 axes) + noise
    reference  strapped on, limb straight, 5 s      the 0 deg pose (tare)
    axis       sweep the joint up ~90 deg, 3x       joint axis + scatter + sign
    verify     back to the straight pose, 3 s       return error / drift left

Every step is either accepted or refused with a reason, so a bad capture cannot
silently become "the calibration". What lands on disk is one JSON per profile:

    active/data/calibration/<profile>.json

applying it locks the gyro bias (the live estimator stops guessing), restores the
joint axis, and re-references the tare to the pose measured in `reference` - which
is why `signed` works immediately instead of after another sweep.

Frame note
----------
`rel` is the *corrected* relative rotation (yaw drift undone with the accumulated
`psi`), the same number the dashboard shows. The capture stores `psi` next to the
reference so applying it later restores exactly the state it was measured in;
`psi` accumulates from the moment the process starts, so the reference and the
current pose are always in the same frame.
"""

from __future__ import annotations

import json
import math
import statistics
import time

import angles as AN

# Which unit sits on which side of the joint: unit_2 proximal, unit_1 distal.
# Duplicated from live_dashboard on purpose - this module must stay importable on
# its own (tests, tooling), and swapping the pair is a one-line edit in both.
PROXIMAL = 2
DISTAL = 1

# Step definitions: target duration (s) and what the pass condition needs.
STEPS = {
    "bias": {"label": "วางนิ่ง (gyro bias)", "target_s": 45.0},
    "reference": {"label": "ท่า 0° (เหยียดตรง)", "target_s": 5.0},
    "axis": {"label": "กวาดขึ้น 90° (ทิศ +)", "target_s": 12.0},
    "verify": {"label": "กลับท่า 0°", "target_s": 3.0},
}
ORDER = ("bias", "reference", "axis", "verify")

# Pass conditions. Each one is a number read off the bench, not a feeling.
BIAS_MIN_S = 20.0
BIAS_MAX_MEAN_DPS = 5.0        # a bias bigger than this is a broken unit, not a bias
BIAS_MAX_STD_DPS = 0.6         # noise: a still unit measures ~0.1-0.3
BIAS_ACC_RANGE_G = (0.9, 1.1)
REF_MIN_S = 3.0
REF_MAX_SPREAD_DEG = 1.5       # a held pose is stable; a hand is not
AXIS_MIN_SWEEP_DEG = 60.0      # enough of a hinge to fit a line to
AXIS_MAX_SCATTER_DEG = 5.0     # 1-3 = clean hinge, > 5 = twisted/loose strap
AXIS_MIN_SAMPLES = 12
VERIFY_MIN_S = 2.0
VERIFY_MAX_RETURN_DEG = 3.0
CONVENTION_MAX_DEG = 20.0      # quat-implied gravity vs the accelerometer

FORMAT_VERSION = 1


def _stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class CalibrationSession:
    """One calibration run, driven by the page's four buttons.

    Not thread safe on its own: `sample()` is called from the asyncio loop and the
    HTTP threads only call `start`/`stop`/`reset`, which flip state between samples.
    """

    def __init__(self):
        self.reset()

    # -- control ---------------------------------------------------------- #
    def reset(self):
        self._step = None
        self._t0 = None
        self._t_last = None
        self._samples = []
        self._results = {}
        self._ref_rel = None        # reference pose (corrected rel)
        self._ref_psi = None        # psi at capture, so applying restores the frame
        self._axis = None
        self._profile = None
        self._message = None
        self._message_step = None

    def start(self, step, now=None):
        now = time.monotonic() if now is None else now
        if step not in STEPS:
            return {"ok": False, "error": f"unknown step {step!r}"}
        if step in ("axis", "verify") and self._ref_rel is None:
            return {"ok": False, "error": "measure the reference pose (ท่า 0°) first"}
        self._step = step
        self._t0 = now
        self._t_last = now
        self._samples = []
        self._message = None
        self._message_step = None
        return {"ok": True, "step": step}

    def stop(self, now=None):
        now = time.monotonic() if now is None else now
        if self._step is None:
            return {"ok": False, "error": "no step is collecting"}
        step, samples = self._step, self._samples
        self._message_step = step
        # 0.0 is a legitimate timestamp (the tests drive the clock from zero), so
        # compare against None - not against truthiness.
        duration = ((self._t_last - self._t0)
                    if self._t_last is not None and self._t0 is not None else 0.0)
        self._step = None
        result = getattr(self, f"_finish_{step}")(samples, duration)
        if result["ok"]:
            self._results[step] = result
            self._message = None
        else:
            self._message = result.get("error")
        return result

    # -- sampling --------------------------------------------------------- #
    def sample(self, inputs, now=None):
        """Collect one sample while a step is running; always returns the UI block."""
        now = time.monotonic() if now is None else now
        if self._step is not None and inputs is not None and inputs.get("ok"):
            self._t_last = now
            self._samples.append((now, inputs))
        return self.block(now)

    def block(self, now=None):
        now = time.monotonic() if now is None else now
        step = self._step
        block = {
            "step": step,
            "label": STEPS[step]["label"] if step else None,
            "target_s": STEPS[step]["target_s"] if step else None,
            "elapsed_s": round(now - self._t0, 2) if step and self._t0 else 0.0,
            "live": {},
            "results": self._results,
            "message": self._message,
            "message_step": self._message_step if self._step is None else None,
            "ready": {name: name in self._results for name in ORDER},
            "axis_known": self._axis is not None,
            "profile": self._profile,
            "complete": all(name in self._results for name in ORDER),
        }
        if step:
            block["progress"] = round(min(1.0, block["elapsed_s"]
                                           / STEPS[step]["target_s"]), 3)
            block["live"] = getattr(self, f"_live_{step}")(self._samples)
        else:
            block["progress"] = 0.0
        return block

    # -- per-step live metrics (what the page shows while collecting) ------ #
    def _live_bias(self, samples):
        if not samples:
            return {}
        recent = samples[-10:]           # ~1 s at 10 Hz
        out = {}
        for number in (PROXIMAL, DISTAL):
            gyros = [inputs["units"][number]["gyro"] for _, inputs in recent
                     if number in inputs["units"]]
            if not gyros:
                continue
            mean = [statistics.fmean(g[i] for g in gyros) for i in range(3)]
            magnitude = math.sqrt(sum(c * c for c in mean))
            out[str(number)] = {"gyro_dps": round(magnitude, 2),
                               "still": magnitude < 2.0}
        return out

    def _live_reference(self, samples):
        if len(samples) < 2:
            return {}
        return {"spread_deg": round(AN.spread([inputs["rel"] for _, inputs in samples]), 2)}

    def _live_axis(self, samples):
        if not samples or self._ref_rel is None:
            return {}
        offsets = [AN.q_angle(AN.qmul(inputs["rel"], AN.qconj(self._ref_rel)))
                   for _, inputs in samples]
        return {"offset_deg": round(offsets[-1], 1), "max_deg": round(max(offsets), 1)}

    def _live_verify(self, samples):
        if not samples or self._ref_rel is None:
            return {}
        offsets = [AN.q_angle(AN.qmul(inputs["rel"], AN.qconj(self._ref_rel)))
                   for _, inputs in samples]
        return {"return_deg": round(statistics.median(offsets[-10:]), 2)}

    # -- acceptance criteria ---------------------------------------------- #
    @staticmethod
    def _convention(samples):
        worst = 0.0
        for _, s in samples:
            for number in (PROXIMAL, DISTAL):
                unit = s["units"].get(number)
                if unit:
                    worst = max(worst, AN.gravity_error(unit["quat"], unit["acc"]))
        return worst

    def _finish_bias(self, samples, duration):
        if duration < BIAS_MIN_S:
            return {"ok": False,
                    "error": f"เก็บได้ {duration:.0f} วิ - ต้องนิ่งอย่างน้อย "
                             f"{BIAS_MIN_S:.0f} วิ"}
        convention = self._convention(samples)
        if convention > CONVENTION_MAX_DEG:
            return {"ok": False,
                    "error": f"quat กับ acc ไม่ตรงกัน {convention:.0f}° - "
                             f"convention ผิด ตรวจก่อนวัดอะไรอื่น"}
        units = {}
        for number in (PROXIMAL, DISTAL):
            rows = [s["units"][number] for _, s in samples if number in s["units"]]
            if len(rows) < 50:
                return {"ok": False, "error": f"unit_{number}: ตัวอย่างน้อยเกินไป"}
            gyro = [[r["gyro"][i] for r in rows] for i in range(3)]
            mean = [statistics.fmean(axis) for axis in gyro]
            std = [statistics.pstdev(axis) for axis in gyro]
            acc_mean = [statistics.fmean(r["acc"][i] for r in rows) for i in range(3)]
            up = AN.rotate(AN.mean_quat([r["quat"] for r in rows]), AN.WORLD_UP)
            vertical = sum(a * b for a, b in zip(mean, up))
            acc_norm = math.sqrt(sum(c * c for c in acc_mean))
            entry = {
                "gyro_bias_dps": [round(v, 4) for v in mean],
                "gyro_std_dps": [round(v, 3) for v in std],
                "vertical_dps": round(vertical, 4),
                "noise_dps": round(math.sqrt(sum(v * v for v in std)), 3),
                "acc_mean_g": [round(v, 4) for v in acc_mean],
                "acc_norm_g": round(acc_norm, 4),
                "quat_mean": [round(c, 6) for c in AN.mean_quat([r["quat"] for r in rows])],
            }
            if math.sqrt(sum(c * c for c in mean)) > BIAS_MAX_MEAN_DPS:
                return {"ok": False,
                        "error": f"unit_{number}: gyro เฉลี่ย "
                                 f"{math.sqrt(sum(c*c for c in mean)):.1f} °/s - "
                                 f"เครื่องยังขยับอยู่"}
            if entry["noise_dps"] > BIAS_MAX_STD_DPS:
                return {"ok": False,
                        "error": f"unit_{number}: noise {entry['noise_dps']:.2f} °/s "
                                 f"- ยังไม่นิ่ง"}
            if not BIAS_ACC_RANGE_G[0] <= acc_norm <= BIAS_ACC_RANGE_G[1]:
                return {"ok": False,
                        "error": f"unit_{number}: |acc| = {acc_norm:.3f} g "
                                 f"(ควร ~1.00) - วางไม่ราบหรือเครื่องผิดปกติ"}
            units[str(number)] = entry
        return {"ok": True, "step": "bias", "duration_s": round(duration, 1),
                "convention_deg": round(convention, 2),
                "units": units, "at": _stamp()}

    def _finish_reference(self, samples, duration):
        if duration < REF_MIN_S:
            return {"ok": False,
                    "error": f"เก็บได้ {duration:.1f} วิ - ถือนิ่งอย่างน้อย "
                             f"{REF_MIN_S:.0f} วิ"}
        rels = [s["rel"] for _, s in samples]
        spread = AN.spread(rels)
        if spread > REF_MAX_SPREAD_DEG:
            return {"ok": False,
                    "error": f"ท่าระหว่างเก็บแกว่ง {spread:.1f}° (ต้อง < "
                             f"{REF_MAX_SPREAD_DEG}°) - ถือนิ่ง ๆ"}
        convention = self._convention(samples)
        if convention > CONVENTION_MAX_DEG:
            return {"ok": False, "error": f"quat กับ acc ไม่ตรงกัน {convention:.0f}°"}
        last = samples[-1][1]
        self._ref_rel = AN.mean_quat(rels)
        self._ref_psi = dict(last.get("psi") or {})
        return {"ok": True, "step": "reference", "duration_s": round(duration, 1),
                "rel_quat": [round(c, 8) for c in self._ref_rel],
                "spread_deg": round(spread, 2),
                "psi": {str(k): round(v, 3) for k, v in self._ref_psi.items()},
                "tilt_deg": round(AN.gravity_tilt(samples[-1][1]["units"][PROXIMAL]["acc"],
                                                  samples[-1][1]["units"][DISTAL]["acc"]), 2),
                "at": _stamp()}

    def _finish_axis(self, samples, duration):
        if self._ref_rel is None:
            return {"ok": False, "error": "ยังไม่มีท่า 0°"}
        changes = [AN.qmul(s["rel"], AN.qconj(self._ref_rel)) for _, s in samples]
        offsets = [AN.q_angle(c) for c in changes]
        if not offsets:
            return {"ok": False, "error": "ไม่มีตัวอย่าง"}
        if max(offsets) < AXIS_MIN_SWEEP_DEG:
            return {"ok": False,
                    "error": f"กวาดได้แค่ {max(offsets):.0f}° - ต้องอย่างน้อย "
                             f"{AXIS_MIN_SWEEP_DEG:.0f}°"}
        fit = AN.estimate_axis(changes)
        if fit["axis"] is None or fit["n"] < AXIS_MIN_SAMPLES:
            return {"ok": False,
                    "error": f"หาแกนไม่ได้ (มีตัวอย่างที่ชัด {fit['n']} จุด) - "
                             f"กวาดช้า ๆ ให้ชัดกว่านี้"}
        if fit["scatter_deg"] > AXIS_MAX_SCATTER_DEG:
            return {"ok": False,
                    "error": f"แกนส่าย {fit['scatter_deg']:.1f}° (ต้อง < "
                             f"{AXIS_MAX_SCATTER_DEG}°) - strap บิดหรือหลวม"}
        self._axis = fit["axis"]
        # how many separate sweeps: count the returns to (near) the reference
        sweeps, was_low = 0, True
        for offset in offsets:
            if was_low and offset > 30.0:
                sweeps += 1
                was_low = False
            elif not was_low and offset < 10.0:
                was_low = True
        return {"ok": True, "step": "axis", "duration_s": round(duration, 1),
                "axis": [round(c, 5) for c in fit["axis"]],
                "scatter_deg": fit["scatter_deg"], "samples": fit["n"],
                "max_deg": round(max(offsets), 1), "sweeps": sweeps,
                "sign": "ทิศ + คือทิศที่กวาด (ตามคำสั่ง: งอขึ้น)",
                "at": _stamp()}

    def _finish_verify(self, samples, duration):
        if self._ref_rel is None:
            return {"ok": False, "error": "ยังไม่มีท่า 0°"}
        if duration < VERIFY_MIN_S:
            return {"ok": False, "error": f"เก็บได้ {duration:.1f} วิ - ต้อง "
                                          f"{VERIFY_MIN_S:.0f} วิ"}
        offsets = [AN.q_angle(AN.qmul(s["rel"], AN.qconj(self._ref_rel)))
                   for _, s in samples]
        error = statistics.median(offsets[-10:])
        ref = self._results.get("reference") or {}
        elapsed = None
        if ref.get("at"):
            try:
                elapsed = (time.mktime(time.strptime(_stamp(), "%Y-%m-%dT%H:%M:%S"))
                           - time.mktime(time.strptime(ref["at"], "%Y-%m-%dT%H:%M:%S")))
            except (ValueError, OverflowError):
                elapsed = None
        result = {"ok": True, "step": "verify", "duration_s": round(duration, 1),
                  "return_error_deg": round(error, 2),
                  "pass": error <= VERIFY_MAX_RETURN_DEG,
                  "elapsed_s": elapsed,
                  "gravity_deg": round(AN.gravity_tilt(
                      samples[-1][1]["units"][PROXIMAL]["acc"],
                      samples[-1][1]["units"][DISTAL]["acc"]), 2),
                  "at": _stamp()}
        if elapsed:
            result["implied_drift_dps"] = round(error / elapsed, 4) if elapsed else None
        if not result["pass"]:
            result["error"] = (f"วกกลับมาแล้วยังห่าง {error:.1f}° (ต้อง < "
                               f"{VERIFY_MAX_RETURN_DEG}°) - เก็บ reference/axis ใหม่ "
                               f"หรือดูว่า drift สูงเกินไป")
        return result

    # -- output ------------------------------------------------------------ #
    def payload(self):
        """The calibration document (what gets written to disk)."""
        if not all(name in self._results for name in ORDER):
            missing = [name for name in ORDER if name not in self._results]
            return {"ok": False, "error": f"ยังไม่ได้วัด: {', '.join(missing)}"}
        ref = self._results["reference"]
        axis = self._results["axis"]
        return {
            "format": FORMAT_VERSION,
            "profile": self._profile,
            "saved": _stamp(),
            "units": {"proximal": PROXIMAL, "distal": DISTAL},
            "bias": self._results["bias"],
            "reference": ref,
            "axis": axis,
            # what the dashboard needs to start from a good place
            "apply": {
                "bias_dps": {str(number): entry["vertical_dps"]
                             for number, entry in self._results["bias"]["units"].items()},
                "reference_rel": ref["rel_quat"],
                "psi": ref["psi"],
                "axis": axis["axis"],
            },
            "raw": {name: self._results[name] for name in ORDER},
        }


# --------------------------------------------------------------------------- #
# profiles on disk
# --------------------------------------------------------------------------- #
def sanitize_profile(name):
    """A file-safe profile name (`elbow-left`, `knee_right`, ...)."""
    cleaned = "".join(c for c in (name or "").strip().lower().replace(" ", "-")
                      if c.isalnum() or c in "-_")
    return cleaned[:40]


def save(directory, payload):
    """Write one calibration json. Returns the path written."""
    import pathlib
    directory = pathlib.Path(directory)
    name = sanitize_profile(payload.get("profile"))
    if not name:
        raise ValueError("profile name is empty (allowed: a-z, 0-9, '-', '_')")
    payload = dict(payload)
    payload["profile"] = name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return path


def load(directory, name):
    import pathlib
    path = pathlib.Path(directory) / f"{sanitize_profile(name)}.json"
    if not path.exists():
        raise FileNotFoundError(f"no calibration profile {name!r}")
    return json.loads(path.read_text())


def profiles(directory):
    """[{name, saved, profile, steps}] for the page's profile picker."""
    import pathlib
    directory = pathlib.Path(directory)
    if not directory.exists():
        return []
    out = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except ValueError:
            continue
        out.append({
            "name": path.stem,
            "saved": data.get("saved"),
            "units": data.get("units"),
            "scatter_deg": (data.get("axis") or {}).get("scatter_deg"),
            "return_error_deg": (data.get("raw", {}).get("verify") or {}).get(
                "return_error_deg"),
        })
    return out


# --------------------------------------------------------------------------- #
# applying a calibration to the live state
# --------------------------------------------------------------------------- #
def apply(relative, payload):
    """Lock the measured bias/axis/reference into a `RelativeState`.

    Locking matters: the live estimator is a fallback that trades accuracy for not
    needing a calibration. Once a 45 s measurement exists, letting a 30 s median
    overwrite it is a downgrade.
    """
    apply_block = payload.get("apply") or {}
    bias = apply_block.get("bias_dps") or {}
    axis = apply_block.get("axis")
    reference = apply_block.get("reference_rel")
    psi = apply_block.get("psi") or {}
    if not bias or axis is None or reference is None:
        return {"ok": False, "error": "ไฟล์ calibration ไม่ครบ"}

    with relative._lock:
        relative._bias = {int(k): float(v) for k, v in bias.items()}
        relative._bias_n = {int(k): 10 ** 6 for k in bias}     # "already converged"
        relative._bias_locked = True
        relative._psi = {int(k): float(v) for k, v in psi.items()}
        relative._tare_rel = tuple(float(c) for c in reference)
        relative._tare_at = time.monotonic()
        relative._axis = tuple(float(c) for c in axis)
        relative._hist.clear()
        relative._first_total = None
        relative._tare_invalidated = None
    return {"ok": True, "bias_dps": bias, "axis": axis}
