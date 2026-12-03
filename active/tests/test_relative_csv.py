"""Tests for `relative.csv` - the live angle numbers written into a take.

    .venv/bin/python active/tests/test_relative_csv.py

Why this file exists: the whole point of the CSV is that a take can explain what
the screen said while it was recorded. That only holds if (a) every number the
page shows reaches a column, (b) a missing number is an *empty cell* and not a
zero, (c) the two quaternions a row was computed from are named on the take's own
time axis, and (d) `meta.json` documents the schema that was used. Each of those
has its own test below, and the block comes from a real `RelativeState` so a
renamed field in `live_dashboard.py` cannot quietly empty a column.
"""

import asyncio
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ACTIVE_DIR = Path(__file__).resolve().parent.parent
if str(ACTIVE_DIR) not in sys.path:
    sys.path.insert(0, str(ACTIVE_DIR))

import recorder as R  # noqa: E402
import live_dashboard as D  # noqa: E402
import angles as A  # noqa: E402

PROX, DIST = D.PROXIMAL_UNIT, D.DISTAL_UNIT


def q_about(axis, deg):
    ax, ay, az = A.unit(axis)
    half = A.math.radians(deg) / 2.0
    s = A.math.sin(half)
    return (A.math.cos(half), ax * s, ay * s, az * s)


def to_csv(q):
    """Field order the store keeps (device order), same as the CSV columns."""
    return (q[2] * 0.5, q[0] * 0.5, q[3] * 0.5, q[1] * 0.5)


class Pair:
    """A minimal two-unit store: fixed poses, a constant yaw bias per unit.

    The bias is what makes `bias_p_dps`/`psi_p_deg` non-empty after the warm-up
    (20 quiet samples), i.e. the columns that explain why `total_raw_deg` and
    `total_deg` differ.
    """

    BIAS = {PROX: 0.25, DIST: -0.30}

    def __init__(self):
        self.info = SimpleNamespace(battery=2, lr=3, rec=0, auto_run=0, led=0,
                                    log_high=0, log_low=0,
                                    range=SimpleNamespace(acc=3, gyro=3))
        D.STORE.register("addr2", "unit_2", PROX, self.info, 92)
        D.STORE.register("addr1", "unit_1", DIST, self.info, 92)
        D.STORE.set_connected("addr2", True)
        D.STORE.set_connected("addr1", True)
        self.state = D.RelativeState()
        self.now = 1000.0

    def feed(self, flex_deg=40.0):
        q_prox = q_about((1, 0, 0), 0)
        q_dist = q_about((0, 0, 1), flex_deg)
        for unit, q in ((PROX, q_prox), (DIST, q_dist)):
            up = A.rotate(q, A.WORLD_UP)
            bias = self.BIAS[unit]
            D.STORE.set_quat(f"addr{unit}", *to_csv(q))
            D.STORE.set_acc(f"addr{unit}", *up)
            D.STORE.set_gyro(f"addr{unit}", *[bias * up[i] for i in range(3)])
        self.now += 0.1
        return self.state.update(D.STORE, now=self.now)


class RelativeCsvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.pair = Pair()
        # warm up past BIAS_WARMUP (20 quiet samples) so the bias/psi columns are
        # populated, then move once: the first update has no reference yet
        self.pair.feed(0.0)
        for _ in range(25):
            self.pair.feed(0.0)
        self.block = self.pair.feed(40.0)

    def tearDown(self):
        for path in sorted(self.tmp.rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        self.tmp.rmdir()

    # -- the block carries what the columns need -------------------------- #
    def test_block_has_every_input_the_csv_writes(self):
        for key in ("numbers", "quat_t", "total_raw", "quat_p", "quat_d"):
            self.assertIn(key, self.block, f"relative block lost {key!r}")
        self.assertEqual(self.block["numbers"], {"proximal": PROX, "distal": DIST})
        self.assertEqual(sorted(self.block["quat_t"]), sorted([str(PROX), str(DIST)]))
        # per-unit dicts are keyed by *string* everywhere; an int key looks fine in
        # Python and silently empties the CSV column (this bug happened)
        self.assertEqual(sorted(self.block["ages_ms"]), sorted([str(PROX), str(DIST)]))

    def test_json_snapshot_keeps_the_tuples_out(self):
        snap = D.RELATIVE.snapshot()
        self.assertNotIn("rel_quat", snap)
        # the block under test is a live dict, not the published one; the published
        # one must not carry quaternion tuples into json.dumps
        json.dumps(snap)
        for key in ("quat_p", "quat_d"):
            self.assertNotIn(key, snap)

    # -- the file --------------------------------------------------------- #
    def test_rows_land_in_the_right_columns(self):
        rec = R.SessionRecorder(root=self.tmp, hz=100.0)
        rec.start({}, name="rel-test")
        rec.write_relative(self.block)
        final = rec.stop()

        path = Path(final["dir"]) / "relative.csv"
        self.assertTrue(path.exists())
        with path.open() as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 1)
        self.assertEqual(list(rows[0]), R.RELATIVE_COLUMNS)

        row = rows[0]
        self.assertEqual(row["ok"], "1")
        self.assertEqual(row["reason"], "")
        self.assertAlmostEqual(float(row["total_deg"]), self.block["total"], places=3)
        self.assertAlmostEqual(float(row["total_raw_deg"]), self.block["total_raw"], places=3)
        self.assertAlmostEqual(float(row["bias_p_dps"]),
                               self.block["bias_dps"][str(PROX)], places=4)
        # both quaternions of the pair are in the row, in CSV field order
        self.assertAlmostEqual(float(row["qw_p"]), self.block["quat_p"][0], places=5)
        self.assertAlmostEqual(float(row["qz_d"]), self.block["quat_d"][3], places=5)
        # the two samples were taken microseconds apart by the fake store
        self.assertLess(abs(float(row["skew_ms"])), 20.0)
        # both ages present: the staleness evidence a reader needs
        self.assertNotEqual(row["age_p_ms"], "")
        self.assertNotEqual(row["age_d_ms"], "")
        self.assertLess(float(row["age_p_ms"]), 500.0)
        self.assertLess(abs(float(row["quat_host_ms_p"])), 2000.0)

    def test_missing_numbers_are_empty_cells_not_zero(self):
        block = {"ok": True, "numbers": {"proximal": PROX, "distal": DIST},
                 "total": 12.5}
        sink = R.RelativeSink(self.tmp, t0=0.0)
        sink.write(block)
        sink.close()
        with (self.tmp / "relative.csv").open() as fh:
            row = next(csv.DictReader(fh))
        self.assertAlmostEqual(float(row["total_deg"]), 12.5, places=3)
        for column in ("signed_deg", "axis_x", "scatter_deg", "state", "skew_ms",
                       "bias_p_dps", "psi_p_deg", "age_p_ms", "rel_w", "qw_d"):
            self.assertEqual(row[column], "", f"{column} invented a value")

    def test_a_gap_is_recorded_with_its_reason(self):
        rec = R.SessionRecorder(root=self.tmp, hz=100.0)
        rec.start({}, name="gap-test")
        rec.write_relative({"ok": False, "stale": True,
                            "reason": "waiting for recent samples from both units"})
        final = rec.stop()
        with (Path(final["dir"]) / "relative.csv").open() as fh:
            row = next(csv.DictReader(fh))
        self.assertEqual(row["ok"], "0")
        self.assertEqual(row["stale"], "1")
        self.assertEqual(row["reason"], "waiting for recent samples from both units")
        self.assertEqual(row["offset_deg"], "")
        self.assertEqual(final["relative"]["rows"], 1)
        self.assertEqual(final["relative"]["ok_rows"], 0)
        self.assertEqual(final["relative"]["stale_rows"], 1)

    def test_meta_documents_the_schema_and_which_unit_is_which(self):
        rec = R.SessionRecorder(root=self.tmp, hz=100.0)
        rec.start({}, name="meta-test")
        rec.write_relative(self.block)
        final = rec.stop()
        meta = json.loads((Path(final["dir"]) / "meta.json").read_text())
        self.assertEqual(meta["columns"]["relative"], R.RELATIVE_COLUMNS)
        self.assertEqual(meta["relative"]["units"], {"proximal": PROX, "distal": DIST})
        self.assertEqual(meta["relative"]["rows"], 1)
        self.assertEqual(meta["relative"]["ok_rows"], 1)
        self.assertTrue(meta["relative"]["file"].endswith("relative.csv"))
        self.assertTrue(any("relative.csv" in note for note in meta["notes"]))

    def test_the_live_loop_fills_the_file_from_the_same_tick(self):
        """`relative_task()` -> `RECORDER.write_relative`: the wiring, not the math.

        This is the only place that proves the number on the page reaches the take
        while it is being recorded (and that a take open *before* the numbers exist
        still gets every later row).
        """
        rec = R.SessionRecorder(root=self.tmp, hz=100.0)
        rec.start({}, name="loop-test")
        previous = D.RECORDER
        D.RECORDER = rec
        try:
            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(asyncio.wait_for(D.relative_task(), timeout=0.35))
        finally:
            D.RECORDER = previous
            final = rec.stop()
        self.assertGreaterEqual(final["relative"]["rows"], 2)
        self.assertGreaterEqual(final["relative"]["ok_rows"], 2)
        with (Path(final["dir"]) / "relative.csv").open() as fh:
            rows = list(csv.DictReader(fh))
        # consecutive rows are ~100 ms apart on the take's own clock
        hosts = [float(row["host_ms"]) for row in rows]
        self.assertTrue(all(b > a for a, b in zip(hosts, hosts[1:])))

    def test_stop_is_idempotent_and_leaves_a_closed_file(self):
        rec = R.SessionRecorder(root=self.tmp, hz=100.0)
        rec.start({}, name="close-test")
        rec.write_relative(self.block)
        final = rec.stop()
        self.assertIsNone(rec.stop())          # second stop: not recording
        self.assertEqual(final["relative"]["rows"], 1)
        # nothing is held open and the row survived the flush
        self.assertEqual(len((Path(final["dir"]) / "relative.csv")
                             .read_text().splitlines()), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
