"""Tests for the guided calibration session.

    .venv/bin/python active/tests/test_calibration.py

The point of the session is to *refuse* bad captures, so most of these tests are
about the refusals: too short, still moving, an axis that does not exist, a return
to the reference that is not zero. A calibration that silently accepts a bad pose is
worse than no calibration, because every number after it inherits the mistake.
"""

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ACTIVE_DIR = Path(__file__).resolve().parent.parent
if str(ACTIVE_DIR) not in sys.path:
    sys.path.insert(0, str(ACTIVE_DIR))

import angles as A  # noqa: E402
import calibration as C  # noqa: E402
import live_dashboard as D  # noqa: E402

IDENTITY = (1.0, 0.0, 0.0, 0.0)
# with q = identity, `rotate(q, WORLD_UP)` is (0,0,-1), so this acc is consistent
ACC_UP = (0.0, 0.0, -1.0)


def make_inputs(rel, gyro_p=(0.0, 0.0, 0.0), gyro_d=(0.0, 0.0, 0.0),
                psi=None, q_p=IDENTITY, q_d=IDENTITY):
    return {
        "ok": True,
        "units": {
            2: {"label": "unit_2", "quat": q_p, "acc": ACC_UP, "gyro": gyro_p,
                "age_ms": 5.0},
            1: {"label": "unit_1", "quat": q_d, "acc": ACC_UP, "gyro": gyro_d,
                "age_ms": 5.0},
        },
        "rel": rel,
        "psi": psi if psi is not None else {2: 0.0, 1: 0.0},
    }


def run(session, step, seconds, make, start_at=0.0, dt=0.1):
    """Drive one step from 0..seconds with a synthetic clock."""
    session.start(step, now=start_at)
    t = 0.0
    while t < seconds:
        t = round(t + dt, 6)
        session.sample(make(t), now=start_at + t)
    return session.stop(now=start_at + t)


class TestBiasStep(unittest.TestCase):
    def test_accepts_a_still_pair_and_recovers_the_bias(self):
        s = C.CalibrationSession()
        # unit_2 drifting +0.35 about -z (its up axis), unit_1 +0.10
        out = run(s, "bias", 45, lambda t: make_inputs(
            IDENTITY, gyro_p=(0.0, 0.0, -0.35), gyro_d=(0.0, 0.0, -0.10)))
        self.assertTrue(out["ok"], out.get("error"))
        self.assertAlmostEqual(out["units"]["2"]["vertical_dps"], 0.35, places=3)
        self.assertAlmostEqual(out["units"]["1"]["vertical_dps"], 0.10, places=3)
        self.assertAlmostEqual(out["units"]["2"]["acc_norm_g"], 1.0, places=6)

    def test_refuses_a_short_capture(self):
        s = C.CalibrationSession()
        out = run(s, "bias", 5, lambda t: make_inputs(IDENTITY))
        self.assertFalse(out["ok"])
        self.assertIn("ต้องนิ่งอย่างน้อย", out["error"])

    def test_refuses_a_unit_that_is_being_moved(self):
        s = C.CalibrationSession()
        out = run(s, "bias", 45,
                  lambda t: make_inputs(IDENTITY, gyro_p=(10.0, 0.0, 0.0)))
        self.assertFalse(out["ok"])
        self.assertIn("ยังขยับ", out["error"])

    def test_refuses_a_wobbling_unit(self):
        """A hand resting on the table has a mean near zero but a std that is not."""
        s = C.CalibrationSession()
        out = run(s, "bias", 45,
                  lambda t: make_inputs(IDENTITY, gyro_p=(3.0 * math.sin(t), 0.0, 0.0)))
        self.assertFalse(out["ok"])
        self.assertIn("ยังไม่นิ่ง", out["error"])

    def test_refuses_a_wrong_convention(self):
        s = C.CalibrationSession()
        bad = lambda t: dict(make_inputs(IDENTITY), units={
            **make_inputs(IDENTITY)["units"],
            2: {"label": "u2", "quat": IDENTITY, "acc": (0.0, 1.0, 0.0),
                "gyro": (0, 0, 0), "age_ms": 1.0},
        })
        out = run(s, "bias", 45, bad)
        self.assertFalse(out["ok"])
        self.assertIn("convention", out["error"])


class TestReferenceAndAxis(unittest.TestCase):
    def _reference(self, s):
        return run(s, "reference", 5, lambda t: make_inputs(A.q_from_axis_angle((0, 0, 1), 30)))

    def test_reference_is_the_mean_of_a_held_pose(self):
        s = C.CalibrationSession()
        out = self._reference(s)
        self.assertTrue(out["ok"], out.get("error"))
        self.assertLess(out["spread_deg"], 0.01)
        self.assertAlmostEqual(A.q_angle(tuple(out["rel_quat"])), 30.0, places=3)

    def test_reference_refuses_a_wobbly_pose(self):
        s = C.CalibrationSession()
        out = run(s, "reference", 5,
                  lambda t: make_inputs(A.q_from_axis_angle((1, 0, 0), 10 * math.sin(3 * t))))
        self.assertFalse(out["ok"])
        self.assertIn("แกว่ง", out["error"])

    def test_axis_needs_the_reference_first(self):
        s = C.CalibrationSession()
        out = s.start("axis")
        self.assertFalse(out["ok"])
        self.assertIn("ท่า 0", out["error"])

    def test_axis_is_fitted_from_a_clean_sweep(self):
        s = C.CalibrationSession()
        self._reference(s)
        ref = A.q_from_axis_angle((0, 0, 1), 30)

        def sweep(t):
            # A hinge rotation of the distal segment happens *in the proximal frame*:
            # rel(t) = A(t) * rel_ref (left), which is why `change = rel*conj(ref)`
            # comes out as A itself and the fitted axis is the joint axis, not a
            # version of it conjugated by the reference pose.
            phase = (t % 4.0) / 4.0
            angle = 90.0 * (2 * phase if phase < 0.5 else 2 * (1 - phase))
            return make_inputs(A.qmul(A.q_from_axis_angle((1, 0, 0), angle), ref))

        out = run(s, "axis", 12, sweep, start_at=10)
        self.assertTrue(out["ok"], out.get("error"))
        self.assertLess(out["scatter_deg"], 1.0)
        self.assertGreater(out["max_deg"], 80.0)
        self.assertGreaterEqual(out["sweeps"], 2)
        self.assertAlmostEqual(abs(out["axis"][0]), 1.0, places=3)

    def test_axis_refuses_too_small_a_sweep(self):
        s = C.CalibrationSession()
        self._reference(s)
        ref = A.q_from_axis_angle((0, 0, 1), 30)
        out = run(s, "axis", 6, lambda t: make_inputs(
            A.qmul(A.q_from_axis_angle((1, 0, 0), 25.0), ref)), start_at=10)
        self.assertFalse(out["ok"])
        self.assertIn("กวาดได้แค่", out["error"])

    def test_axis_refuses_a_wobbling_axis(self):
        s = C.CalibrationSession()
        self._reference(s)
        ref = A.q_from_axis_angle((0, 0, 1), 30)

        def wobbly(t):
            axis = A.unit((1.0, 0.5 * math.sin(2 * t), 0.0))
            return make_inputs(A.qmul(A.q_from_axis_angle(axis, 90.0 * (t % 2) / 2), ref))

        out = run(s, "axis", 10, wobbly, start_at=10)
        self.assertFalse(out["ok"])
        self.assertIn("ส่าย", out["error"])


class TestVerifyAndPayload(unittest.TestCase):
    def _full(self):
        s = C.CalibrationSession()
        run(s, "bias", 30, lambda t: make_inputs(
            IDENTITY, gyro_p=(0.0, 0.0, -0.35), gyro_d=(0.0, 0.0, -0.10)))
        ref = A.q_from_axis_angle((0, 0, 1), 30)
        run(s, "reference", 5, lambda t: make_inputs(ref), start_at=40)
        run(s, "axis", 12, lambda t: make_inputs(
            A.qmul(A.q_from_axis_angle((1, 0, 0), 90.0 * (t % 2) / 2), ref)),
            start_at=50)
        return s, ref

    def test_verify_passes_when_it_returns(self):
        s, ref = self._full()
        out = run(s, "verify", 3, lambda t: make_inputs(ref), start_at=70)
        self.assertTrue(out["pass"], out)
        self.assertLess(out["return_error_deg"], 1.0)

    def test_verify_fails_when_it_does_not_return(self):
        s, ref = self._full()
        drifted = A.qmul(ref, A.q_from_axis_angle((0, 0, 1), 8.0))
        out = run(s, "verify", 3, lambda t: make_inputs(drifted), start_at=70)
        self.assertFalse(out["pass"])
        self.assertIn("วกกลับมาแล้วยังห่าง", out["error"])

    def test_payload_is_incomplete_until_every_step_ran(self):
        s = C.CalibrationSession()
        self.assertFalse(s.payload()["ok"])
        s, _ = self._full()
        run(s, "verify", 3, lambda t: make_inputs(IDENTITY), start_at=70)
        payload = s.payload()
        self.assertIn("apply", payload)          # complete: it is the document itself
        self.assertNotIn("error", payload)
        self.assertEqual(payload["format"], C.FORMAT_VERSION)
        self.assertEqual(set(payload["apply"]["bias_dps"]), {"2", "1"})
        self.assertAlmostEqual(payload["apply"]["bias_dps"]["2"], 0.35, places=3)

    def test_save_and_load_round_trip(self):
        s, _ = self._full()
        run(s, "verify", 3, lambda t: make_inputs(IDENTITY), start_at=70)
        payload = s.payload()
        payload["profile"] = "Elbow Left!"          # sanitised on the way in
        with tempfile.TemporaryDirectory() as tmp:
            path = C.save(tmp, payload)
            self.assertEqual(path.name, "elbow-left.json")
            self.assertEqual(C.profiles(tmp)[0]["name"], "elbow-left")
            loaded = C.load(tmp, "elbow left")
            self.assertEqual(loaded["apply"]["axis"], payload["apply"]["axis"])
            with self.assertRaises(FileNotFoundError):
                C.load(tmp, "nope")

    def test_apply_locks_the_bias_and_restores_the_reference(self):
        s, ref = self._full()
        run(s, "verify", 3, lambda t: make_inputs(IDENTITY), start_at=70)
        payload = s.payload()
        state = D.RelativeState()
        result = C.apply(state, payload)
        self.assertTrue(result["ok"], result)
        self.assertTrue(state._bias_locked)
        self.assertAlmostEqual(state._bias[2], 0.35, places=3)
        self.assertAlmostEqual(A.q_angle(A.relative(state._tare_rel, ref)), 0.0, places=5)
        self.assertAlmostEqual(abs(state._axis[0]), 1.0, places=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
