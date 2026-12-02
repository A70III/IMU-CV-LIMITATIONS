"""Tests for the live mounting state machine (`live_dashboard.RelativeState`).

    .venv/bin/python active/tests/test_relative_state.py

These exist because two bugs here were invisible on the page: the staleness check
compared milliseconds against milliseconds*1000 (so 38 ms of fresh data read as
"too old"), and the yaw compensation had no test at all until a static pair drifted
27 deg a minute on the bench. Both are cheap to pin down with a fake Store.

The quaternions are built the way the hardware behaves: a body that is not moving
still drifts in heading, `q_meas = q_true * Q(vertical, -bias*t)`, and the gyro
reports that bias along the measured vertical (`gyro . gravity_from_quat(q)`).
"""

import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ACTIVE_DIR = Path(__file__).resolve().parent.parent
if str(ACTIVE_DIR) not in sys.path:
    sys.path.insert(0, str(ACTIVE_DIR))

import angles as A  # noqa: E402
import live_dashboard as D  # noqa: E402

PROX, DIST = D.PROXIMAL_UNIT, D.DISTAL_UNIT    # 2 (proximal), 1 (distal)


def q_about(axis, deg):
    ax, ay, az = A.unit(axis)
    half = math.radians(deg) / 2.0
    s = math.sin(half)
    return (math.cos(half), ax * s, ay * s, az * s)


def to_csv(q):
    """Inverse of angles.quat_from_csv, with the device's 0.5 scale."""
    return (q[2] * 0.5, q[0] * 0.5, q[3] * 0.5, q[1] * 0.5)


class Bench:
    """A fake pair of units: fixed pose, optional per-unit yaw bias."""

    def __init__(self, q_prox=None, q_dist=None, bias_prox=0.0, bias_dist=0.0):
        self.info = SimpleNamespace(battery=2, lr=3, rec=0, auto_run=0, led=0,
                                    log_high=0, log_low=0,
                                    range=SimpleNamespace(acc=3, gyro=3))
        D.STORE.register("addr2", "unit_2", PROX, self.info, 92)
        D.STORE.register("addr1", "unit_1", DIST, self.info, 92)
        D.STORE.set_connected("addr2", True)
        D.STORE.set_connected("addr1", True)
        self.q_prox = q_prox or q_about((1, 0, 0), 0)
        self.q_dist = q_dist or q_about((0, 0, 1), 40)
        self.bias_prox = bias_prox
        self.bias_dist = bias_dist
        self.t = 0.0
        self.now = 1000.0
        self.state = D.RelativeState()

    def step(self, dt=0.1, gyro_extra=(0.0, 0.0, 0.0)):
        """Advance the simulated clock and feed one sample from each unit.

        `gyro_extra` is what a *real* movement adds to the gyro (a hinge rotation
        plus whatever vertical component the limb sweeps through). The quaternion is
        set explicitly instead of being integrated from it - the estimator is what
        these tests are about, and it only ever looks at the gyro.
        """
        self.t += dt
        self.now += dt
        quats = {}
        for unit, q_true, bias in ((PROX, self.q_prox, self.bias_prox),
                                   (DIST, self.q_dist, self.bias_dist)):
            q = A.qmul(q_true, A.q_from_axis_angle(A.WORLD_UP, -bias * self.t))
            up = A.rotate(q, A.WORLD_UP)
            quats[unit] = q
            D.STORE.set_quat(f"addr{unit}", *to_csv(q))
            D.STORE.set_acc(f"addr{unit}", *up)
            D.STORE.set_gyro(f"addr{unit}", *[bias * up[i] + gyro_extra[i]
                                              for i in range(3)])
        return self.state.update(D.STORE, now=self.now)

    def run(self, seconds, dt=0.1, then=None):
        block = None
        for _ in range(int(round(seconds / dt))):
            if then is not None and abs(self.t - then) < dt / 2:
                pass
            block = self.step(dt)
        return block


class TestYawCompensation(unittest.TestCase):
    def test_static_pair_does_not_drift(self):
        """The bug that started this: two motionless units drifted 27 deg/min."""
        bench = Bench(bias_prox=-0.30, bias_dist=+0.10)
        bench.run(6)                       # let the bias estimate settle
        block = bench.run(60)
        self.assertTrue(block["compensated"])
        self.assertAlmostEqual(block["drift_dps"], -0.40, places=2)
        self.assertLess(block["offset"], 1.0)

    def test_without_compensation_it_would_have_drifted(self):
        """Same scenario, seen without the correction: the test must be able to fail."""
        bench = Bench(bias_prox=-0.30, bias_dist=+0.10)
        bench.run(6)
        raw_first = A.relative(A.quat_from_csv(*D.STORE.relative_inputs((PROX,))[PROX]["quat"]),
                               A.quat_from_csv(*D.STORE.relative_inputs((DIST,))[DIST]["quat"]))
        bench.run(60)
        units = D.STORE.relative_inputs((PROX, DIST))
        raw_last = A.relative(A.quat_from_csv(*units[PROX]["quat"]),
                              A.quat_from_csv(*units[DIST]["quat"]))
        self.assertGreater(A.q_angle(A.relative(raw_first, raw_last)), 15.0)

    def test_no_bias_means_no_correction(self):
        bench = Bench()
        block = bench.run(30)
        self.assertLess(block["offset"], 0.5)


class TestSlowSweep(unittest.TestCase):
    """A slow sweep must not be mistaken for gyro bias.

    This is the failure that made a tare look right while flexing and wrong on the
    way back: the bias was an EMA with an 8 deg/s gate, so a 6 deg/s sweep fed the
    estimator, the correction drifted with it, and returning to the reference read
    ~40 deg off.
    """

    # A limb sweep that also turns the unit about the vertical: the hinge part is
    # invisible to the estimator, the vertical part is what corrupts it.
    SWEEP_GYRO = (0.0, 0.0, 3.0)            # 3 deg/s about the vertical, |gyro| ~ 3

    def _sweep_and_return(self, bench, rate_note):
        axis = (1.0, 0.0, 0.0)
        for deg in list(range(0, 91, 6)) + list(range(90, -1, -6)):
            bench.q_dist = A.qmul(q_about((0, 0, 1), 40), q_about(axis, deg))
            bench.step(1.0, gyro_extra=self.SWEEP_GYRO)   # 1 s per step: slow
        return bench.step(1.0)

    def test_sweeping_slowly_does_not_drag_the_bias(self):
        bench = Bench(bias_prox=-0.30, bias_dist=+0.10)
        bench.run(20)                       # 20 s of quiet: bias is known
        before = bench.state._bias.get(DIST)
        self._sweep_and_return(bench, "with movement on the gyro")
        after = bench.state._bias.get(DIST)
        self.assertAlmostEqual(before, after, places=2)

    def test_returning_to_the_reference_reads_zero(self):
        bench = Bench(bias_prox=-0.30, bias_dist=+0.10)
        bench.run(20)
        self.assertTrue(bench.state.tare()["ok"])
        block = self._sweep_and_return(bench, "slow sweep")
        self.assertLess(block["offset"], 3.0)
        self.assertLess(abs(block["signed"]), 3.0)

    def test_the_old_loose_gate_would_have_corrupted_the_bias(self):
        """Keeps the fix honest: with the old 8 deg/s gate this scenario fails."""
        bench = Bench(bias_prox=-0.30, bias_dist=+0.10)
        bench.run(20)
        true_bias = bench.state._bias.get(DIST)
        old_gate = D.BIAS_STILL_DPS
        D.BIAS_STILL_DPS = 8.0              # the setting that produced the bug
        try:
            self._sweep_and_return(bench, "old gate")
            dragged = bench.state._bias.get(DIST)
        finally:
            D.BIAS_STILL_DPS = old_gate
        self.assertGreater(abs(dragged - true_bias), 0.1)


class TestTare(unittest.TestCase):
    def test_tare_after_holding_still_sets_zero(self):
        bench = Bench()
        bench.run(2)
        result = bench.state.tare()
        self.assertTrue(result["ok"])
        self.assertLess(result["spread_deg"], 0.5)
        block = bench.step()
        self.assertLess(block["offset"], 0.5)

    def test_tare_refuses_while_the_joint_moves(self):
        bench = Bench()
        for i in range(12):
            bench.q_dist = q_about((0, 0, 1), 40 + 4 * i)   # 4 deg per sample
            bench.step()
        result = bench.state.tare()
        self.assertFalse(result["ok"])
        self.assertGreater(result["spread_deg"], 2.0)
        self.assertIn("hold still", result["error"])

    def test_reconnect_throws_the_reference_away(self):
        bench = Bench()
        bench.run(2)
        self.assertTrue(bench.state.tare()["ok"])
        D.STORE.set_connected("addr1", False)
        block = bench.step()
        self.assertIn("reconnected", block["tare_invalidated"] or "")
        self.assertFalse(block["tared"])
        self.assertFalse(block["compensated"])

        # ...and a fresh tare clears the note, so the panel stops nagging
        D.STORE.set_connected("addr1", True)
        bench.run(2)
        self.assertTrue(bench.state.tare()["ok"])
        self.assertIsNone(bench.state.update(D.STORE, now=bench.now)["tare_invalidated"])


class TestSign(unittest.TestCase):
    def test_flexion_up_and_down_are_told_apart(self):
        """Same |angle|, opposite sign - the whole point of tracking the axis."""
        bench = Bench()
        bench.run(2)
        bench.state.tare()
        axis = (1.0, 0.0, 0.0)
        for deg in range(0, 95, 5):        # flex up: enough sweep to fit the axis
            bench.q_dist = A.qmul(q_about((0, 0, 1), 40), q_about(axis, deg))
            block = bench.step()
        self.assertGreater(block["signed"], 80.0)
        self.assertEqual(block["axis_source"], "movement")
        self.assertEqual(block["state"], "FLEXED +")

        for deg in range(90, -95, -5):     # ...and the other way
            bench.q_dist = A.qmul(q_about((0, 0, 1), 40), q_about(axis, deg))
            block = bench.step()
        self.assertLess(block["signed"], -80.0)
        self.assertEqual(block["state"], "FLEXED -")

    def test_straight_pose_reads_straight(self):
        bench = Bench()
        bench.run(2)
        bench.state.tare()
        block = bench.run(1)
        self.assertLess(abs(block["offset"]), 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
