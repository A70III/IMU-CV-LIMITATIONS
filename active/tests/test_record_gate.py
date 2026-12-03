"""Tests for the take gate: IMU always, video only when the camera is usable.

    .venv/bin/python active/tests/test_record_gate.py

The rule this pins down, because it flipped: a take does **not** need a camera.
The units are the measurement; the video is context. What must never happen is a
file labelled "1080p60" that is really 33 fps, so a camera below 75% of the target
rate is left out of the take (with a warning) instead of degrading it silently.

`camera_for_take()` is pure on purpose: the decision is testable without a camera,
and `start_recording()` only wires the answer to the recorder.
"""

import sys
import unittest
from pathlib import Path

ACTIVE_DIR = Path(__file__).resolve().parent.parent
if str(ACTIVE_DIR) not in sys.path:
    sys.path.insert(0, str(ACTIVE_DIR))

import live_dashboard as D  # noqa: E402


def status(**overrides):
    """A camera status payload with the fields the gate looks at."""
    base = {
        "ok": True, "error": None, "hint": None, "device": "test camera",
        "width": 1920, "height": 1080, "fps": 60.0, "target_fps": 60,
        "connected": True, "needs_selection": False,
    }
    base.update(overrides)
    return base


class CameraForTakeTest(unittest.TestCase):
    def test_ready_camera_is_included_without_complaint(self):
        include, warnings = D.camera_for_take(status())
        self.assertTrue(include)
        self.assertEqual(warnings, [])

    def test_no_camera_at_all_is_a_sensor_only_take(self):
        include, warnings = D.camera_for_take(None)
        self.assertFalse(include)
        self.assertEqual(len(warnings), 1)
        self.assertIn("--no-camera", warnings[0])
        self.assertIn("sensor-only", warnings[0])

    def test_closed_camera_does_not_block_the_take(self):
        include, warnings = D.camera_for_take(
            status(ok=False, width=0, height=0, fps=0.0, connected=False,
                   hint="camera disconnected - press เชื่อมต่อ on the camera card"))
        self.assertFalse(include)
        self.assertIn("sensor-only", warnings[0])
        # the reason travels with the warning: the operator can see why
        self.assertIn("disconnected", warnings[0])

    def test_a_small_format_is_left_out_rather_than_upscaled(self):
        include, warnings = D.camera_for_take(status(width=1280, height=720))
        self.assertFalse(include)
        self.assertIn("1280x720", warnings[0])

    def test_a_slow_camera_is_left_out_not_recorded_as_60(self):
        include, warnings = D.camera_for_take(status(fps=33.0))
        self.assertFalse(include)
        self.assertIn("33 fps", warnings[0])

    def test_the_75_percent_boundary(self):
        include, _ = D.camera_for_take(status(fps=44.9))
        self.assertFalse(include)          # 74.8% -> too slow to call it 60
        include, _ = D.camera_for_take(status(fps=45.1))
        self.assertTrue(include)           # 75.2% -> degraded but usable

    def test_unknown_fps_is_tolerated(self):
        # fps is 0 until the first frames arrive; the take may start in that window
        include, _ = D.camera_for_take(status(fps=0.0))
        self.assertTrue(include)


if __name__ == "__main__":
    unittest.main(verbosity=2)
