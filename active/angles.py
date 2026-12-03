"""Relative orientation between the two units - and the three traps it hides.

The dashboard already streams a quaternion per unit. The question "how are these
two mounted relative to each other" is about the rotation *between* them, and
three things measured on the seven takes in `active/data/recordings` (2 units,
~200 Hz, 2026-11) are why this is not a one-liner:

1. **Field order.** `orphe_core` reads the four int16 quaternion fields as
   (w, x, y, z). They are not in that order: reconstructing gravity from the
   quaternion and comparing it against the measured accelerometer gives a median
   error of 55-78 deg with (w, x, y, z), but **1.3-3.2 deg** (p90 <= 10) with
   `q = normalize((qx, qz, qw, qy))` and `WORLD_UP = (0, 0, -1)`. That mapping is
   what `quat_from_csv` applies. It is an empirical fit, not a datasheet - treat
   it as a hypothesis until a bench take with known poses confirms it, which is
   exactly what `relative_check.py` reports as CONVENTION.

2. **Scale.** |q| = 0.49997 in every take and every unit (sd 1e-5): the device
   counts are q15 at 16384, while `orphe_core` divides by 32768. Never feed a
   stored quaternion to `acos()` without normalising - a half-length quaternion
   turns "90 deg apart" into "151 deg apart" and the number still looks plausible.

3. **The angle alone is unsigned.** `2*acos|w|` cannot tell a 90 deg flexion from
   a 90 deg extension; both give the same `w`. The sign lives in the vector part
   (`q_axis`) projected onto the joint axis (`signed_angle`), which is why a
   mounting check needs both numbers, not just the total.

Degenerate cases worth knowing: near 0 deg the axis is undefined (u -> 0), and
near 180 deg `w -> 0` so +180 and -180 are indistinguishable. A hinge joint never
sits at 180, but a flipped mount does - report those as AMBIGUOUS, not as a sign.

Conventions
-----------
    q           quaternion (w, x, y, z), unit length. It maps a world vector into
                the body frame: v_body = q * v_world * q^-1. The sense is not a
                free choice - it is fixed by the field-order fit in (1), i.e. by
                `rotate(q, WORLD_UP)` matching the accelerometer.
    WORLD_UP    (0, 0, -1) - gravity direction in the device's world frame, with
                the field order above
    relative(a, b)  conj(a) * b: the rotation that takes frame a to frame b, so
                `relative(proximal, distal)` is the joint rotation and its
                components are expressed in the proximal unit's frame
"""

from __future__ import annotations

import math

# Gravity direction in the device's world frame, for the field order below.
WORLD_UP = (0.0, 0.0, -1.0)

# CSV columns are (qw, qx, qy, qz); the usable quaternion is (qx, qz, qw, qy).
# See trap 1 in the module docstring. Changing this changes every angle computed.
QUAT_FIELD_ORDER = ("qx", "qz", "qw", "qy")

DEG = 180.0 / math.pi


# --------------------------------------------------------------------------- #
# quaternion primitives (no numpy: a few dozen float ops, called ~30x/s)
# --------------------------------------------------------------------------- #
def qnorm(q):
    """Unit-length copy of `q`. Returns identity for a zero/near-zero quaternion."""
    w, x, y, z = (float(v) for v in q)
    n = math.sqrt(w * w + x * x + y * y + z * z)
    if n < 1e-9:
        return (1.0, 0.0, 0.0, 0.0)
    return (w / n, x / n, y / n, z / n)


def qmul(a, b):
    """Hamilton product a*b (apply b first, then a)."""
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (
        aw * bw - ax * bx - ay * by - az * bz,
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
    )


def qconj(q):
    """Inverse of a unit quaternion."""
    w, x, y, z = q
    return (w, -x, -y, -z)


def quat_from_csv(qw, qx, qy, qz):
    """Turn the four stored columns into a usable unit quaternion.

    Applies the field order and the normalisation that fixes both trap 1 and
    trap 2, so callers never see the raw device layout.
    """
    src = {"qw": qw, "qx": qx, "qy": qy, "qz": qz}
    return qnorm(tuple(src[key] for key in QUAT_FIELD_ORDER))


def rotate(q, v):
    """Map a world vector into the body frame: q * v * q^-1.

    With the field order in `quat_from_csv`, `rotate(q, WORLD_UP)` is gravity in
    the body frame, which is what the accelerometer measures - that agreement is
    what fixes the sense of the quaternion (see the module docstring).
    """
    r = qmul(qmul(q, (0.0,) + tuple(v)), qconj(q))
    return (r[1], r[2], r[3])


def relative(a, b):
    """Rotation taking frame a to frame b (conj(a) * b)."""
    return qmul(qconj(a), b)


def q_angle(q):
    """Unsigned rotation angle in degrees, 0..180.

    Uses |w| on purpose: the sign is not in the total angle (trap 3). Callers that
    need direction must use `signed_angle`.
    """
    w = min(1.0, abs(q[0]))
    return 2.0 * math.acos(w) * DEG


def mean_quat(quats):
    """Sign-aligned mean of unit quaternions, normalised (no numpy here).

    q and -q are the same rotation, so the sum has to flip the ones pointing the
    other way first - otherwise a pose oscillating around a large angle averages to
    the identity. Used for the tare reference and for calibration captures, where
    the whole point is to average a *held* pose.
    """
    quats = list(quats)
    if not quats:
        return (1.0, 0.0, 0.0, 0.0)
    ref = quats[0]
    acc = [0.0, 0.0, 0.0, 0.0]
    for q in quats:
        sign = 1.0 if sum(a * b for a, b in zip(q, ref)) >= 0 else -1.0
        for i in range(4):
            acc[i] += sign * q[i]
    return qnorm(tuple(acc))


def spread(quats):
    """Max angle (deg) of a set of quaternions from their mean - capture quality."""
    quats = list(quats)
    if not quats:
        return None
    mean = mean_quat(quats)
    return max(q_angle(relative(mean, q)) for q in quats)


def q_axis(q):
    """Unit rotation axis, or None when degenerate (angle ~0 or ~180)."""
    w, x, y, z = q
    s = math.sqrt(x * x + y * y + z * z)
    if s < 1e-6:          # ~0 deg: no axis. If w < 0 this is ~360 deg, also no axis
        return None
    return (x / s, y / s, z / s)


def signed_angle(q, axis):
    """Signed rotation angle in degrees about `axis`, in (-180, 180].

    This is the number that tells a flexion from an extension: both are +-90 deg
    about the same joint axis, and `q_angle` cannot distinguish them.

        theta = 2 * atan2(u . axis, w)

    `axis` must be a unit vector in the same frame as `q` (for a joint: the
    rotation from the reference pose, expressed in the proximal unit's frame).
    Near 0 deg the value is unstable by nature (u -> 0); near 180 it is ambiguous
    (w -> 0), not wrong.
    """
    w, x, y, z = q
    dot = x * axis[0] + y * axis[1] + z * axis[2]
    return 2.0 * math.atan2(dot, w) * DEG


# --------------------------------------------------------------------------- #
# yaw drift (both units spin about the vertical on their own)
# --------------------------------------------------------------------------- #
def q_from_axis_angle(axis, deg):
    """Quaternion for a rotation of `deg` about `axis` (right-hand rule)."""
    ax, ay, az = unit(axis)
    half = math.radians(deg) / 2.0
    s = math.sin(half)
    return (math.cos(half), ax * s, ay * s, az * s)


def undo_yaw_drift(rel, psi_prox_deg, psi_dist_deg):
    """Remove each unit's accumulated yaw drift from the relative rotation.

    A 6-axis fusion has no absolute heading: every unit integrates its gyro bias
    into yaw, so two static units drift apart. Measured on this pair (2026-12, both
    on a table): unit_2 ~0.35 deg/s, unit_1 ~0.09 deg/s, i.e. ~0.45 deg/s of
    relative drift - 27 deg after a minute, which is why a tare has a shelf life.
    Gravity cannot see it (the drift is a spin about the vertical), so it has to
    come from the gyro.

    With B = world->body, the drift makes the estimated heading rotate in the world:
    B_meas = B_true * Rz(-psi). Since `rel` is a product of two such B's, the drift
    lands on both ends as a *world-side* spin:

        rel_meas = Rz(psi_prox) * rel_true * Rz(-psi_dist)

    so the correction is the same spin, undone, and the axis is the world vertical -
    not the body's own z, which is why no per-unit gravity vector is needed:

        rel_true = Rz(-psi_prox) * rel_meas * Rz(psi_dist)

    `psi_*` are *accumulated* angles in degrees (integrate the bias), and their sign
    is + about WORLD_UP as seen by the gyro (`gyro . gravity_from_quat(q)`).
    """
    return qmul(qmul(q_from_axis_angle(WORLD_UP, -psi_prox_deg), rel),
                q_from_axis_angle(WORLD_UP, psi_dist_deg))


# --------------------------------------------------------------------------- #
# gravity: the drift-free second opinion
# --------------------------------------------------------------------------- #
def unit(v):
    n = math.sqrt(sum(c * c for c in v))
    return (v[0] / n, v[1] / n, v[2] / n) if n > 1e-9 else (0.0, 0.0, 0.0)


def angle_between(a, b):
    """Angle between two directions, in degrees (0..180)."""
    a, b = unit(a), unit(b)
    d = max(-1.0, min(1.0, a[0] * b[0] + a[1] * b[1] + a[2] * b[2]))
    return math.acos(d) * DEG


def gravity_from_quat(q):
    """Gravity direction in the body frame, implied by the quaternion."""
    return rotate(q, WORLD_UP)


def gravity_error(q, acc):
    """Degrees between the quaternion's gravity and the measured accelerometer.

    This is the test that pinned down the field order: a correct convention gives
    a few degrees (linear acceleration adds noise while walking), a wrong one
    gives tens of degrees. `relative_check.py` reports it per unit, and the live
    dashboard should show it next to any quaternion-derived angle.
    """
    return angle_between(gravity_from_quat(q), acc)


def gravity_tilt(acc_a, acc_b):
    """Angle between the two units' measured gravity vectors, in degrees.

    Drift-free and mounting-only: it sees roll/pitch differences (strap tilted or
    twisted when the bone is not vertical) but not rotation about gravity. Use it
    as the cross-check for anything derived from the quaternions.
    """
    return angle_between(acc_a, acc_b)


# --------------------------------------------------------------------------- #
# joint axis from a movement
# --------------------------------------------------------------------------- #
def estimate_axis(changes, min_sin=0.25):
    """Estimate the joint axis from a sweep of relative rotations.

    `changes` are rotations from the reference pose (see `relative` /
    `signed_angle`). A hinge rotates about one fixed line, so the vector parts all
    point along that line - up to sign, because the sign is exactly what we do not
    know yet. The first clearly rotated sample defines the positive direction, the
    rest are flipped onto it and averaged.

    Returns {"axis": unit vector or None, "scatter_deg": float, "n": int}, where
    scatter is the median angle between each sample's axis and the estimate. A
    good mount gives a scatter of 1-3 deg; a twisted or loose strap wanders, which
    is the cheapest mounting-quality signal available.
    """
    ref = None
    vectors = []
    for q in changes:
        if abs(math.sin(0.5 * min(math.pi, q_angle(q) / DEG))) < min_sin:
            continue
        u = q_axis(q)
        if u is None:
            continue
        if ref is None:
            ref = u
        sign = 1.0 if sum(a * b for a, b in zip(u, ref)) >= 0 else -1.0
        vectors.append(tuple(sign * c for c in u))
    if not vectors:
        return {"axis": None, "scatter_deg": None, "n": 0}
    mean = unit(tuple(sum(v[i] for v in vectors) / len(vectors) for i in range(3)))
    devs = sorted(angle_between(v, mean) for v in vectors)
    return {
        "axis": mean,
        "scatter_deg": round(devs[len(devs) // 2], 2),
        "n": len(vectors),
    }
