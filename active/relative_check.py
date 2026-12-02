"""Offline answer to "how are the two units mounted relative to each other?"

This is Phase 0: it takes a recorded take and reports the numbers *before* any of
them reach the dashboard. It exists to answer three questions that gate the live
version:

1. CONVENTION - does the quaternion field order in `angles.py` really match the
   accelerometer? (Per unit: degrees between quat-implied gravity and measured
   gravity. A good take gives a few degrees; tens of degrees means the mapping is
   wrong and every angle after it is meaningless.)
2. NOISE + DRIFT - on a take where the subject holds still, how much does the
   relative angle wander? This is the number that decides whether a live display
   is honest or just twitchy.
3. SIGN - can a flexion be told from an extension? The report estimates the joint
   axis from the movement and prints the signed angle, which is the only thing
   that carries direction.

Usage
-----
    .venv/bin/python active/relative_check.py                    # newest take
    .venv/bin/python active/relative_check.py active/data/recordings/<take>
    .venv/bin/python active/relative_check.py <take> --ref 12.5   # reference pose
    .venv/bin/python active/relative_check.py <take> --json

    # capture a bench take without the camera (IMU only, no video):
    .venv/bin/python active/record_session.py --seconds 600

Benchtake that makes the numbers meaningful (10 minutes, no code):
    a) lay both units flat on the table, same orientation, leave them 10 min
       -> CONVENTION and DRIFT sections
    b) strap both on, limb straight, hold still 5 s
       -> the reference pose
    c) flex the joint slowly 5x to ~90 deg and back
       -> AXIS / SIGN / SCATTER

Exit code is 1 when the convention check fails, so this can be a gate later.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import statistics
import sys
from pathlib import Path

ACTIVE_DIR = Path(__file__).resolve().parent
if str(ACTIVE_DIR) not in sys.path:
    sys.path.insert(0, str(ACTIVE_DIR))

import angles as A  # noqa: E402
from paths import SESSION_ROOT  # noqa: E402

# A sample pair is only usable when the two units' samples are this close in host
# time. At ~200 Hz one period is 5 ms; measured median gap on real takes is 6.4 ms,
# but only ~2/3 of unit_1's samples find a partner within 10 ms - the units do not
# stream at the same effective rate, which is why pairing by row index (the obvious
# wrong thing) produced nonsense 40-180 deg jumps.
MAX_PAIR_GAP_MS = 10.0
# Two writers produce takes, with different column names for the same quantities:
# recorder.py (dashboard) writes sensors/<unit>_raw.csv with ax_g/gx_dps, while
# record_session.py (headless, no camera) writes <unit>_raw.csv flat with
# ax/gx - already in g and deg/s, from the converted_* callbacks.
ACC_ALIASES = (("ax_g", "ay_g", "az_g"), ("ax", "ay", "az"))
GYRO_ALIASES = (("gx_dps", "gy_dps", "gz_dps"), ("gx", "gy", "gz"))
LONG_TERM_S = 10.0
PAIR_UNIT_2 = "unit_2"     # proximal: upper arm / thigh
PAIR_UNIT_1 = "unit_1"     # distal:   forearm / shank
QUIET_WINDOW_S = 2.0
CONVENTION_FAIL_DEG = 20.0
# Below this |gyro| a window can be called "held still"; above it, any drift we
# see is real motion, not sensor behaviour.
QUIET_GYRO_DPS = 15.0


# --------------------------------------------------------------------------- #
# reading a take
# --------------------------------------------------------------------------- #
def find_raw(take, unit):
    """Locate one unit's raw CSV, whichever writer produced the take."""
    for path in (take / "sensors" / f"{unit}_raw.csv", take / f"{unit}_raw.csv"):
        if path.exists():
            return path
    return None


def _pick(header, aliases):
    """First alias triple whose columns are all present in this CSV header."""
    for triple in aliases:
        if all(name in header for name in triple):
            return triple
    return None


def read_unit(take, unit):
    """Rows of (host_ms, quat, acc, |gyro|, |q| as stored) sorted by host time.

    The last field is the norm of the *raw* columns, before `quat_from_csv`
    normalises: it should be 0.5 on every take, which is the visible symptom of the
    device counts being q15 at 16384 while orphe_core divides by 32768.
    """
    path = find_raw(take, unit)
    if path is None:
        return []
    out = []
    with path.open() as handle:
        reader = csv.DictReader(handle)
        acc_cols = _pick(reader.fieldnames or [], ACC_ALIASES)
        gyro_cols = _pick(reader.fieldnames or [], GYRO_ALIASES)
        if acc_cols is None:
            return []           # no accelerometer in this take: nothing to check
        for row in reader:
            try:
                raw = [float(row[c]) for c in ("qw", "qx", "qy", "qz")]
                acc = tuple(float(row[c]) for c in acc_cols)
                gyro = (math.sqrt(sum(float(row[c]) ** 2 for c in gyro_cols))
                        if gyro_cols else 0.0)
                out.append((float(row["host_ms"]), A.quat_from_csv(*raw), acc, gyro,
                            math.sqrt(sum(c * c for c in raw))))
            except (KeyError, ValueError):
                continue          # a column this take does not have (older schema)
    out.sort(key=lambda r: r[0])
    return out


def pair_by_time(proximal, distal, max_gap_ms=MAX_PAIR_GAP_MS):
    """Pair the units by host time; row index pairing is meaningless (see above)."""
    times = [row[0] for row in distal]
    pairs = []
    for t_p, q_p, acc_p, gyro_p, _ in proximal:
        i = bisect.bisect_left(times, t_p)
        if i <= 0 or i >= len(times):
            continue
        j = min((i, i - 1), key=lambda k: abs(times[k] - t_p))
        gap = abs(times[j] - t_p)
        if gap <= max_gap_ms:
            t_d, q_d, acc_d, gyro_d, _ = distal[j]
            pairs.append((t_p, q_p, q_d, acc_p, acc_d, max(gyro_p, gyro_d), gap))
    return pairs


def quat_norm_stats(rows):
    """|q| of the stored values - 0.5 means the device counts are q15 at 16384."""
    norms = [row[4] for row in rows]
    if not norms:
        return None
    return round(statistics.fmean(norms), 5)


# --------------------------------------------------------------------------- #
# analysis
# --------------------------------------------------------------------------- #
def analyse(take, ref_s=None):
    proximal, distal = read_unit(take, PAIR_UNIT_2), read_unit(take, PAIR_UNIT_1)
    report = {"take": str(take), "sections": {}, "ok": False, "findings": []}
    if not proximal or not distal:
        report["error"] = ("need unit_1/unit_2 raw CSVs in the take - either "
                           "sensors/<unit>_raw.csv (dashboard) or <unit>_raw.csv "
                           "(record_session.py)")
        return report

    # -- 1. convention (what gates everything else) ------------------------- #
    conv = {}
    for unit, rows in ((PAIR_UNIT_2, proximal), (PAIR_UNIT_1, distal)):
        errors = sorted(A.gravity_error(q, acc) for _, q, acc, _, _ in rows)
        conv[unit] = {
            "gravity_median_deg": round(errors[len(errors) // 2], 2),
            "gravity_p90_deg": round(errors[9 * len(errors) // 10], 2),
            "stored_abs_q": quat_norm_stats(rows),
            "samples": len(rows),
        }
    conv["verdict"] = ("ok" if all(conv[u]["gravity_median_deg"] < CONVENTION_FAIL_DEG
                                   for u in (PAIR_UNIT_1, PAIR_UNIT_2)) else "FAILED")
    report["sections"]["convention"] = conv
    if conv["verdict"] != "ok":
        report["findings"].append(
            "the quaternion field order in angles.py does not match the "
            "accelerometer on this take - every angle below is meaningless")

    # -- 2. pairing --------------------------------------------------------- #
    pairs = pair_by_time(proximal, distal)
    if len(pairs) < 50:
        report["error"] = (f"only {len(pairs)} usable sample pairs - are the two "
                           f"units streaming at the same time?")
        return report
    gaps = sorted(p[6] for p in pairs)
    report["sections"]["pairing"] = {
        "pairs": len(pairs),
        "of_proximal_samples": len(proximal),
        "gap_median_ms": round(gaps[len(gaps) // 2], 2),
        "gap_p90_ms": round(gaps[9 * len(gaps) // 10], 2),
        "duration_s": round((pairs[-1][0] - pairs[0][0]) / 1000.0, 2),
    }

    # -- 3. relative rotation, and the joint axis --------------------------- #
    rel = [A.relative(p[1], p[2]) for p in pairs]        # proximal -> distal
    totals = [A.q_angle(q) for q in rel]
    t0 = pairs[0][0]

    if ref_s is None:
        ref = min(range(len(rel)), key=lambda i: totals[i])   # straightest sample
        ref_how = "auto (straightest sample in the take)"
    else:
        ref = min(range(len(pairs)), key=lambda i: abs((pairs[i][0] - t0) / 1000.0 - ref_s))
        ref_how = f"--ref {ref_s}s"
    ref_age = (pairs[ref][0] - t0) / 1000.0

    changes = [A.qmul(q, A.qconj(rel[ref])) for q in rel]
    axis = A.estimate_axis(changes)
    signed = []
    if axis["axis"] is not None:
        signed = [A.signed_angle(q, axis["axis"]) for q in changes]

    report["sections"]["geometry"] = {
        "reference": {"how": ref_how, "at_s": round(ref_age, 2),
                      "total_deg": round(totals[ref], 2)},
        "total_deg": {"min": round(min(totals), 2),
                      "median": round(statistics.median(totals), 2),
                      "max": round(max(totals), 2)},
        "axis": {"unit": [round(c, 3) for c in axis["axis"]] if axis["axis"] else None,
                 "scatter_deg": axis["scatter_deg"], "n": axis["n"]},
        "signed_deg": ({"min": round(min(signed), 2),
                        "median": round(statistics.median(signed), 2),
                        "max": round(max(signed), 2)} if signed else None),
        "gravity_tilt_deg": {
            "median": round(statistics.median(
                A.gravity_tilt(p[3], p[4]) for p in pairs), 2),
        },
    }

    # states, with the thresholds the UI should use (no flicker at 0 deg)
    if signed:
        straight = sum(1 for s in signed if abs(s) < 5.0)
        flexed = sum(1 for s in signed if s >= 60.0)
        extended = sum(1 for s in signed if s <= -60.0)
        big = sum(1 for s in signed if abs(s) > 170.0)
        report["sections"]["states"] = {
            "straight_pct": round(100.0 * straight / len(signed), 1),
            "one_way_pct": round(100.0 * flexed / len(signed), 1),
            "other_way_pct": round(100.0 * extended / len(signed), 1),
            "near_180_pct": round(100.0 * big / len(signed), 1),
        }
        if big > 0.2 * len(signed):
            report["findings"].append(
                f"{100.0 * big / len(signed):.0f}% of the take sits near 180 deg - "
                f"that is the signature of a flipped mount, not a movement")

    # -- 4. held still: noise and drift ------------------------------------- #
    window = max(2, int(QUIET_WINDOW_S * 200))
    best = None
    for i in range(0, len(pairs) - window):
        gyro = sum(p[5] for p in pairs[i:i + window]) / window
        if best is None or gyro < best[0]:
            best = (gyro, i)
    if best is not None:
        gyro, start = best
        seg_total = totals[start:start + window]
        seg_signed = signed[start:start + window] if signed else []
        quiet = {
            "mean_abs_gyro_dps": round(gyro, 1),
            "at_s": round((pairs[start][0] - t0) / 1000.0, 2),
            "total_std_deg": round(statistics.pstdev(seg_total), 2),
        }
        if seg_signed:
            quiet["signed_span_deg"] = round(max(seg_signed) - min(seg_signed), 2)
            quiet["signed_drift_deg"] = round(seg_signed[-1] - seg_signed[0], 2)
        quiet["held_still"] = gyro < QUIET_GYRO_DPS
        report["sections"]["quiet"] = quiet
        if not quiet["held_still"]:
            report["findings"].append(
                f"no window held still (quietest {gyro:.0f} deg/s |gyro|) - drift "
                f"cannot be measured from this take; record a static one")

    # -- 5. long-term drift (the number a 10 minute static take exists for) -- #
    span = int(LONG_TERM_S * 200)
    if len(pairs) > 4 * span:
        head = totals[:span]
        tail = totals[-span:]
        lt = {
            "window_s": LONG_TERM_S,
            "total_head_median_deg": round(statistics.median(head), 2),
            "total_tail_median_deg": round(statistics.median(tail), 2),
            "total_drift_deg": round(statistics.median(tail) - statistics.median(head), 2),
            "total_spread_deg": round(max(totals) - min(totals), 2),
        }
        if signed:
            lt["signed_head_median_deg"] = round(statistics.median(signed[:span]), 2)
            lt["signed_tail_median_deg"] = round(statistics.median(signed[-span:]), 2)
            lt["signed_drift_deg"] = round(
                statistics.median(signed[-span:]) - statistics.median(signed[:span]), 2)
        report["sections"]["drift"] = lt

    report["ok"] = conv["verdict"] == "ok"
    return report


# --------------------------------------------------------------------------- #
# printing
# --------------------------------------------------------------------------- #
def print_report(report):
    if "error" in report:
        print(f"  ! {report['error']}")
        for line in report["findings"]:
            print(f"  ! {line}")
        return
    print(f"\n{report['take']}")
    c = report["sections"]["convention"]
    print(f"\nCONVENTION (quat-implied gravity vs accelerometer; want < "
          f"{CONVENTION_FAIL_DEG:.0f} deg)")
    for unit in (PAIR_UNIT_2, PAIR_UNIT_1):
        u = c[unit]
        print(f"  {unit}: median {u['gravity_median_deg']:5.2f} deg  "
              f"p90 {u['gravity_p90_deg']:6.2f}  |q| stored {u['stored_abs_q']:.5f}  "
              f"({u['samples']} samples)")
    print(f"  -> {c['verdict']}")
    half = c[PAIR_UNIT_1]["stored_abs_q"]
    if half and abs(half - 0.5) < 0.01:
        print("     |q| 0.5 as stored is expected (device q15 at 16384, "
              "orphe_core divides by 32768); normalised before any angle")

    p = report["sections"]["pairing"]
    print(f"\nPAIRING  {p['pairs']} pairs of {p['of_proximal_samples']} proximal "
          f"samples over {p['duration_s']:.1f} s   "
          f"gap median {p['gap_median_ms']:.1f} ms / p90 {p['gap_p90_ms']:.1f} ms")

    g = report["sections"]["geometry"]
    print(f"\nRELATIVE ROTATION ({PAIR_UNIT_2} proximal -> {PAIR_UNIT_1} distal)")
    print(f"  total   min {g['total_deg']['min']:6.1f}  median {g['total_deg']['median']:6.1f}"
          f"  max {g['total_deg']['max']:6.1f} deg")
    print(f"  reference: {g['reference']['how']} at {g['reference']['at_s']:.1f} s "
          f"(total {g['reference']['total_deg']:.1f} deg)")
    if g["signed_deg"]:
        print(f"  signed  min {g['signed_deg']['min']:6.1f}  median "
              f"{g['signed_deg']['median']:6.1f}  max {g['signed_deg']['max']:6.1f} deg")
        a = g["axis"]
        print(f"  joint axis {a['unit']}  scatter {a['scatter_deg']} deg "
              f"from {a['n']} samples")
        s = report["sections"]["states"]
        print(f"  states  straight {s['straight_pct']:.0f}%   +side {s['one_way_pct']:.0f}%"
              f"   -side {s['other_way_pct']:.0f}%   near-180 {s['near_180_pct']:.0f}%")
    else:
        print("  joint axis: not enough movement to estimate (no sample rotated "
              "more than ~30 deg from the reference)")
    print(f"  gravity-only tilt between units: {g['gravity_tilt_deg']['median']:.1f} deg "
          f"(drift-free cross-check)")

    q = report["sections"].get("quiet")
    if q:
        print(f"\nHELD STILL (quietest {QUIET_WINDOW_S:.0f} s at {q['at_s']:.1f} s, "
              f"|gyro| {q['mean_abs_gyro_dps']:.1f} deg/s)")
        print(f"  total angle std {q['total_std_deg']:.2f} deg", end="")
        if "signed_span_deg" in q:
            print(f"   signed span {q['signed_span_deg']:.2f} deg   "
                  f"drift over window {q['signed_drift_deg']:+.2f} deg", end="")
        print(f"   {'held still' if q['held_still'] else 'WAS MOVING'}")

    d = report["sections"].get("drift")
    if d:
        print(f"\nLONG-TERM DRIFT (first vs last {d['window_s']:.0f} s)")
        print(f"  total  {d['total_head_median_deg']:6.2f} -> {d['total_tail_median_deg']:6.2f} deg"
              f"   ({d['total_drift_deg']:+.2f})   spread over the take "
              f"{d['total_spread_deg']:.2f} deg")
        if "signed_drift_deg" in d:
            print(f"  signed {d['signed_head_median_deg']:6.2f} -> "
                  f"{d['signed_tail_median_deg']:6.2f} deg   "
                  f"({d['signed_drift_deg']:+.2f})")

    for line in report["findings"]:
        print(f"\n  ! {line}")
    print()


def newest_take():
    takes = [p for p in SESSION_ROOT.iterdir() if p.is_dir()] if SESSION_ROOT.exists() else []
    return max(takes, key=lambda p: p.name) if takes else None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline mounting check between unit_2 (proximal) and "
                    "unit_1 (distal): convention, noise, joint axis and sign.")
    parser.add_argument("take", nargs="?", help="take directory (default: newest in "
                                               "active/data/recordings)")
    parser.add_argument("--ref", type=float, default=None, metavar="SECONDS",
                        help="reference (straight) pose at this offset from the start "
                             "of the take; default: the straightest sample")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    take = Path(args.take) if args.take else newest_take()
    if take is None:
        print(f"no takes in {SESSION_ROOT} - record one with the dashboard first")
        return 2
    if not take.exists():
        print(f"no such take: {take}")
        return 2

    report = analyse(take, ref_s=args.ref)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print_report(report)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
