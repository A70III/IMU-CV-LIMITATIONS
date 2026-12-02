"""Tests for angles.py - run with the venv, no pytest needed:

    .venv/bin/python active/tests/test_angles.py

The point is that quaternion sign/order bugs are silent: the numbers stay in a
plausible range and nothing crashes. So every check here compares against a
value constructed by hand.
"""

import math
import sys
import unittest
from pathlib import Path

ACTIVE_DIR = Path(__file__).resolve().parent.parent
if str(ACTIVE_DIR) not in sys.path:
    sys.path.insert(0, str(ACTIVE_DIR))

import angles as A  # noqa: E402


def q_about(axis, deg):
    """Quaternion of an active rotation by `deg` about the world `axis`.

    A.rotate(q, v) computes exactly that active rotation (q v q^-1), so this helper
    and `rotate` are the same operation - which is what makes these tests readable:
    q_about(x, 90) is "the body turned 90 deg about x", no sign puzzles.
    """
    ax, ay, az = A.unit(axis)
    half = math.radians(deg) / 2.0
    s = math.sin(half)
    return (math.cos(half), ax * s, ay * s, az * s)


class TestPrimitives(unittest.TestCase):
    def test_qnorm(self):
        self.assertEqual(A.qnorm((0.0, 0.0, 0.0, 0.0)), (1.0, 0.0, 0.0, 0.0))
        q = A.qnorm((2.0, 0.0, 0.0, 0.0))
        self.assertAlmostEqual(sum(c * c for c in q), 1.0, places=12)
        # the measured device scale: |q| = 0.5 must normalise to 1
        half = A.qnorm((0.25, 0.25, 0.25, 0.25))
        self.assertAlmostEqual(sum(c * c for c in half), 1.0, places=12)

    def test_qmul_identity(self):
        q = A.qnorm((0.7, 0.1, -0.3, 0.2))
        ident = (1.0, 0.0, 0.0, 0.0)
        self.assertEqual(A.qmul(q, ident), q)
        self.assertEqual(A.qmul(ident, q), q)

    def test_qconj_is_inverse(self):
        q = A.qnorm((0.7, 0.1, -0.3, 0.2))
        prod = A.qmul(q, A.qconj(q))
        self.assertAlmostEqual(abs(prod[0]), 1.0, places=12)
        for c in prod[1:]:
            self.assertAlmostEqual(c, 0.0, places=12)

    def test_rotate_matches_the_fitted_sense(self):
        """Turn the body +90 deg about x -> gravity lands on +y in the body frame.

        The sign is not arbitrary: it is the sense that made `rotate(q, WORLD_UP)`
        agree with the accelerometer on the recorded takes (1.3-3.2 deg median).
        If someone flips it, every angle still "works" - and is mirrored.
        """
        g = A.rotate(q_about((1, 0, 0), 90), (0.0, 0.0, -1.0))
        self.assertAlmostEqual(g[0], 0.0, places=9)
        self.assertAlmostEqual(g[1], 1.0, places=9)
        self.assertAlmostEqual(g[2], 0.0, places=9)


class TestRelative(unittest.TestCase):
    def test_relative_to_self_is_identity(self):
        q = A.qnorm((0.3, -0.5, 0.8, 0.1))
        rel = A.relative(q, q)
        self.assertAlmostEqual(A.q_angle(rel), 0.0, places=6)
        self.assertIsNone(A.q_axis(rel))

    def test_half_turn_about_x(self):
        a = q_about((1, 0, 0), 0)
        b = q_about((1, 0, 0), 90)
        rel = A.relative(a, b)
        self.assertAlmostEqual(A.q_angle(rel), 90.0, places=6)
        axis = A.q_axis(rel)
        self.assertAlmostEqual(abs(axis[0]), 1.0, places=6)

    def test_angle_is_unsigned_but_signed_angle_is_not(self):
        """The whole reason this module exists: +90 and -90 differ only in sign."""
        a = q_about((1, 0, 0), 0)
        plus = A.relative(a, q_about((1, 0, 0), 90))
        minus = A.relative(a, q_about((1, 0, 0), -90))
        self.assertAlmostEqual(A.q_angle(plus), 90.0, places=6)
        self.assertAlmostEqual(A.q_angle(minus), 90.0, places=6)   # identical!
        self.assertAlmostEqual(A.signed_angle(plus, (1, 0, 0)), 90.0, places=6)
        self.assertAlmostEqual(A.signed_angle(minus, (1, 0, 0)), -90.0, places=6)

    def test_signed_angle_axis_direction_flips_sign(self):
        rel = A.relative(q_about((1, 0, 0), 0), q_about((1, 0, 0), 60))
        self.assertAlmostEqual(A.signed_angle(rel, (1, 0, 0)), 60.0, places=6)
        self.assertAlmostEqual(A.signed_angle(rel, (-1, 0, 0)), -60.0, places=6)

    def test_hinge_with_a_twisted_reference_still_reads_the_joint_angle(self):
        """A bent/twisted reference pose must not change the hinge geometry."""
        proximal = q_about((0, 0, 1), 25)          # mounted with a 25 deg twist
        ref = A.relative(proximal, q_about((0, 0, 1), 40))     # reference: 15 deg bent
        now = A.relative(q_about((0, 0, 1), 25), q_about((0, 0, 1), 130))
        delta = A.qmul(now, A.qconj(ref))                      # change since reference
        self.assertAlmostEqual(A.q_angle(delta), 90.0, places=6)


class TestGravity(unittest.TestCase):
    def test_gravity_error_is_zero_when_consistent(self):
        q = q_about((1, 1, 0), 37)
        acc = A.gravity_from_quat(q)
        self.assertAlmostEqual(A.gravity_error(q, acc), 0.0, places=6)

    def test_gravity_error_ignores_scale(self):
        q = q_about((0, 1, 0), 120)
        acc = tuple(c * 3.0 for c in A.gravity_from_quat(q))
        self.assertAlmostEqual(A.gravity_error(q, acc), 0.0, places=6)

    def test_gravity_tilt_between_units(self):
        a = A.gravity_from_quat(q_about((1, 0, 0), 0))
        b = A.gravity_from_quat(q_about((1, 0, 0), 30))
        self.assertAlmostEqual(A.gravity_tilt(a, b), 30.0, places=6)


class TestYawDrift(unittest.TestCase):
    """The compensation must invert the drift exactly, including its sign."""

    @staticmethod
    def drifted(q_true, psi_deg):
        """A unit whose fusion has spun by psi about the vertical (world side)."""
        return A.qmul(q_true, A.q_from_axis_angle(A.WORLD_UP, -psi_deg))

    def test_undo_recovers_the_true_relative_rotation(self):
        up = (0.0, 0.0, -1.0)
        q_prox_true = q_about((1, 0, 0), 0)
        q_dist_true = q_about((0, 1, 0), 50)
        rel_true = A.relative(q_prox_true, q_dist_true)
        psi_p, psi_d = 12.0, -7.0
        q_prox = self.drifted(q_prox_true, psi_p)
        q_dist = self.drifted(q_dist_true, psi_d)
        rel_meas = A.relative(q_prox, q_dist)
        self.assertGreater(abs(A.q_angle(rel_meas) - A.q_angle(rel_true)), 1.0)

        rel_fixed = A.undo_yaw_drift(rel_meas, psi_p, psi_d)
        self.assertLess(A.q_angle(A.relative(rel_fixed, rel_true)), 1e-4)

    def test_no_drift_is_a_no_op(self):
        rel = A.relative(q_about((1, 0, 0), 20), q_about((1, 0, 0), 70))
        fixed = A.undo_yaw_drift(rel, 0.0, 0.0)
        # q_angle goes through acos, which cannot resolve below ~1e-6 deg; compare
        # with a tolerance instead of "places".
        self.assertLess(A.q_angle(A.relative(fixed, rel)), 1e-4)

    def test_drift_axis_is_the_vertical_not_the_body_z(self):
        """A tilted unit's drift spins about gravity, not about its own z axis."""
        q_true = q_about((1, 0, 0), 40)          # unit tilted 40 deg
        psi = 15.0
        q_meas = self.drifted(q_true, psi)
        rel_true = A.relative(q_true, q_true)    # both units identical
        rel_meas = A.relative(q_meas, q_meas)
        self.assertAlmostEqual(A.q_angle(rel_meas), 0.0, places=6)
        # a single unit's own gravity must not move under yaw drift
        self.assertAlmostEqual(
            A.angle_between(A.gravity_from_quat(q_true), A.gravity_from_quat(q_meas)),
            0.0, places=6)


class TestFieldOrder(unittest.TestCase):
    def test_quat_from_csv_applies_the_permutation_and_normalises(self):
        # stored columns are (qw, qx, qy, qz) = (a, b, c, d); usable order is
        # (qx, qz, qw, qy) = (b, d, a, c)
        q = A.quat_from_csv(0.5, 0.25, 0.125, 0.0625)
        expect = A.qnorm((0.25, 0.0625, 0.5, 0.125))
        for got, want in zip(q, expect):
            self.assertAlmostEqual(got, want, places=12)

    def test_quat_from_csv_handles_the_half_scale(self):
        # every recorded take has |q| = 0.5; the cursor must come out unit length
        q = A.quat_from_csv(0.25, 0.25, 0.25, 0.25)
        self.assertAlmostEqual(sum(c * c for c in q), 1.0, places=12)


class TestAxisEstimate(unittest.TestCase):
    def test_axis_from_a_clean_hinge(self):
        changes = [A.relative(q_about((1, 0, 0), 0), q_about((1, 0, 0), d))
                   for d in range(0, 120, 5)]
        est = A.estimate_axis(changes)
        self.assertIsNotNone(est["axis"])
        self.assertAlmostEqual(abs(est["axis"][0]), 1.0, places=6)
        self.assertLess(est["scatter_deg"], 1.0)

    def test_axis_from_a_wobbling_mount_has_large_scatter(self):
        changes = []
        for d in range(0, 120, 5):
            axis = A.unit((1.0, 0.3 * math.sin(math.radians(d * 4)), 0.0))
            changes.append(A.relative(q_about(axis, 0), q_about(axis, d)))
        est = A.estimate_axis(changes)
        self.assertGreater(est["scatter_deg"], 5.0)

    def test_no_movement_means_no_axis(self):
        self.assertIsNone(A.estimate_axis([(1.0, 0.0, 0.0, 0.0)] * 10)["axis"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
