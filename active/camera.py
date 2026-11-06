"""
Camera preview source for the dashboard - AVFoundation, not OpenCV.

Why not OpenCV?
---------------
`cv2.VideoCapture(index)` on macOS gives you no control over which device you got
or which format it runs in, and the index order does not follow the AVFoundation
device list (measured: cv2 index 0 was the iPhone while AVFoundation listed the
built-in camera first). It also cannot select a format, so the iPhone was always
opened at 1920x1080 even for a 960 px preview.

What this gives instead
-----------------------
* device chosen by name or model id ("iPhone" matches `iPhone14,5`), falling
  back to the first available camera, so unplugging the phone does not break the
  preview - it switches to the built-in camera.
* explicit format selection, capped at `capture_width` (1280 by default) which
  is a lot cheaper to decode than 1080p.
* the device's presentation timestamp for every frame, kept in `status()`, which
  is the number a later IMU+video alignment needs.
* a watchdog: if frames stop arriving the session is torn down and reopened, so
  a camera that disappears and comes back recovers without restarting anything.

Getting 60 fps out of the Continuity Camera
-------------------------------------------
The order of calls decides it. Measured on this Mac (2026-11), iPhone 13 over
USB, three runs each:

    setActiveFormat + frame durations BEFORE startRunning()  -> 30.0 fps (33.33 ms)
    the same AFTER startRunning()                            -> 60.0-60.5 fps (16.66 ms)

That single difference is what made every earlier attempt look like the phone
was capped at 30 fps. The session format is applied after the session starts
running, so configuring the device first gets overwritten and the device settles
on 30. After the switch, give it ~0.5 s before trusting the rate: the first
frames still arrive at 30 while it renegotiates (measured 46 fps if you measure
immediately).

So: 1920x1080 @ 60 fps and 1280x720 @ 60 fps both work. 640x480@60 does not
(24.8 fps measured). The built-in FaceTime HD camera is 30 fps max.
"""

import threading
import time

import AVFoundation as AVF
import Quartz
from CoreMedia import CMTimeMake
from Foundation import NSObject
from libdispatch import dispatch_queue_create, DISPATCH_QUEUE_SERIAL
import objc

FRAME_WATCHDOG_SEC = 3.0     # no frames for this long -> reopen the device
OPEN_TIMEOUT_SEC = 8.0       # no first frame after opening -> report an error
TARGET_FPS = 60              # what we ask the device for
PREVIEW_FPS = 30             # what we bother to JPEG-encode for the browser
FORMAT_SETTLE_SEC = 0.5      # the device needs a moment after the format switch
# AVFoundation keeps a per-process device list. Once a session wedges (a
# startRunning() that never returns), that process no longer sees the phone at
# all, while a fresh process does - so re-opening forever only burns CPU. Give up
# after a few tries and say so instead.
NUDGE_LIMIT = 3              # how often we try to pull the rate back up per open
REOPEN_WINDOW_SEC = 300.0
MAX_REOPENS = 4


class _Sink(NSObject):
    """AVCaptureVideoDataOutput delegate: hands frames to the owner."""

    def initWithOwner_(self, owner):
        self = objc.super(_Sink, self).init()
        if self is None:
            return None
        self._owner = owner
        return self

    def captureOutput_didOutputSampleBuffer_fromConnection_(self, output, buffer, conn):
        try:
            self._owner._on_sample(buffer)
        except Exception:
            pass  # never raise into the capture queue


class CameraSource:
    """Keeps the newest JPEG of a camera; browser clients share one encode."""

    def __init__(self, name_hint="iPhone", max_width=960, quality=70,
                 capture_width=1920, capture_height=1080, fps=TARGET_FPS,
                 preview_fps=PREVIEW_FPS, allow_fallback=False):
        self.name_hint = name_hint
        self.max_width = max_width
        self.quality = quality
        self.capture_width = capture_width
        self.capture_height = capture_height
        self.fps_target = fps
        self.preview_fps = preview_fps
        # Silently switching to the built-in camera when the phone is asleep is
        # worse than showing nothing: you think you are recording the iPhone.
        self.allow_fallback = allow_fallback
        self.matched = False
        self.available = []

        self.ok = False
        self.error = None
        self.device_name = None
        self.width = 0
        self.height = 0
        self.fps = 0.0
        self.frames = 0
        self.encoded = 0
        self.reopens = 0
        self.last_pts = None

        self._seq = 0
        self._latest = None
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._last_frame_at = 0.0
        self._last_encode = 0.0
        self._force_reopen = False
        self._reopen_times = []
        self._dev = None
        self._last_nudge = 0.0
        self._nudges = 0
        self._thread = None

        # AVFoundation state (only touched by the worker thread)
        self._session = None
        self._sink = None
        self._queue = None

    # -- public API -------------------------------------------------------- #
    def start(self):
        self._thread = threading.Thread(target=self._run, name="camera", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        with self._lock:
            self._wakeup.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=4.0)

    def restart(self):
        """Ask the worker to drop the session and open the device again."""
        self._reopen_times.clear()   # an explicit request resets the give-up counter
        self.error = None
        self._force_reopen = True
        with self._lock:
            self._wakeup.notify_all()

    def status(self):
        with self._lock:
            seq = self._seq
            fps = self.fps
            frames = self.frames
        out_w = min(self.width, self.max_width) if self.width else 0
        return {
            "ok": self.ok,
            "error": self.error,
            "device": self.device_name,
            "requested": self.name_hint,
            "matched": self.matched,
            "available": self.available,
            "width": self.width,
            "height": self.height,
            "out_width": out_w,
            "fps": round(fps, 1),
            "target_fps": self.fps_target,
            "preview_fps": self.preview_fps,
            "frames": frames,
            "encoded": self.encoded,
            "reopens": self.reopens,
            "last_pts": self.last_pts,
            "seq": seq,
        }

    def wait_frame(self, last_seq, timeout=1.0):
        """Block until a frame newer than `last_seq` is available."""
        deadline = time.monotonic() + timeout
        with self._lock:
            while self._seq == last_seq and not self._stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return last_seq, None
                self._wakeup.wait(remaining)
            return self._seq, self._latest

    # -- worker thread ----------------------------------------------------- #
    def _run(self):
        window_start = time.monotonic()
        window_frames = 0
        while not self._stop.is_set():
            if self._force_reopen:
                self._force_reopen = False
                print("  camera: restart requested")
                self._close()
                self._stop.wait(0.5)
                continue
            if self._session is None:
                if not self._open():
                    self._stop.wait(2.0)
                    continue
                window_start, window_frames = time.monotonic(), 0

            now = time.monotonic()
            stalled = self.frames > 0 and now - self._last_frame_at > FRAME_WATCHDOG_SEC
            if stalled or (self.frames == 0 and now - window_start > OPEN_TIMEOUT_SEC):
                if self.frames == 0:
                    self.error = (f"no frames from {self.device_name or 'camera'} "
                                  f"after {OPEN_TIMEOUT_SEC:.0f}s")
                    self.ok = False
                self._close()
                self.reopens += 1
                self._reopen_times = [t for t in self._reopen_times
                                      if now - t < REOPEN_WINDOW_SEC] + [now]
                if len(self._reopen_times) > MAX_REOPENS:
                    self.error = (f"camera keeps stalling ({self.reopens} reopens) - "
                                  f"AVFoundation in this process is wedged, restart "
                                  f"the dashboard")
                    self.ok = False
                    print(f"  camera: giving up - {self.error}")
                    self._stop.wait(30.0)
                    self._reopen_times.clear()
                    continue
                self._stop.wait(1.0)
                continue

            # fps is measured from real frames, never read from the device
            # fps is measured from real frames, never read from the device
            if now - window_start >= 1.0:
                with self._lock:
                    frames_now = self.frames
                self.fps = (frames_now - window_frames) / (now - window_start)
                window_start, window_frames = now, frames_now
                # running on a fallback camera? keep looking for the real one
                if not self.matched:
                    want, matched = self._pick_device()
                    if matched:
                        self._force_reopen = True
                else:
                    self._nudge(now)
            self._stop.wait(0.05)
        self._close()

    # -- session plumbing -------------------------------------------------- #
    def _pick_device(self):
        """Return (device, matched_hint). matched is False for a fallback pick."""
        devices = AVF.AVCaptureDevice.devicesWithMediaType_(AVF.AVMediaTypeVideo)
        self.available = [d.localizedName() for d in devices]
        hint = (self.name_hint or "").lower()
        if hint:
            for dev in devices:
                name = (dev.localizedName() or "").lower()
                model = (dev.modelID() or "").lower()
                if hint in name or hint in model:
                    return dev, True
        if self.allow_fallback:
            return (devices[0] if devices else None), False
        return None, False

    def _pick_format(self, dev):
        """Largest format within capture_width x capture_height at fps_target.

        The height bound matters: the iPhone also offers 1920x1440@60, which wins
        a width-only comparison and is 33% more pixels to push for no benefit.
        """
        best, best_key = None, None
        for fmt in dev.formats():
            dims = AVF.CMVideoFormatDescriptionGetDimensions(fmt.formatDescription())
            ranges = fmt.videoSupportedFrameRateRanges()
            max_fps = max((float(r.maxFrameRate()) for r in ranges), default=0.0)
            if max_fps < self.fps_target - 0.5:
                continue
            if dims.width > self.capture_width or dims.height > self.capture_height:
                continue
            key = (dims.width, dims.height)
            if best_key is None or key > best_key:
                best, best_key = fmt, key
        return best

    def _open(self):
        dev, matched = self._pick_device()
        if dev is None:
            names = ", ".join(self.available) or "none"
            self.error = (f"requested camera {self.name_hint!r} is not available "
                          f"(found: {names}) - unlock/keep the phone awake; retrying "
                          f"every 2 s")
            self.ok = False
            return False
        self.matched = matched

        session = AVF.AVCaptureSession.alloc().init()
        session.beginConfiguration()
        # No session preset on purpose: the format is taken over explicitly after
        # startRunning() (see below), which is what unlocks 60 fps.
        inp = AVF.AVCaptureDeviceInput.deviceInputWithDevice_error_(dev, None)
        if isinstance(inp, tuple):
            inp = inp[0]
        # addInput:/addOutput: return void in Objective-C - asking them for a
        # truth value silently reports failure, so use canAdd* first.
        if inp is None or not session.canAddInput_(inp):
            self.error = f"cannot open {dev.localizedName()} (permission or busy)"
            self.ok = False
            return False
        session.addInput_(inp)

        out = AVF.AVCaptureVideoDataOutput.alloc().init()
        out.setAlwaysDiscardsLateVideoFrames_(True)
        out.setVideoSettings_({
            Quartz.kCVPixelBufferPixelFormatTypeKey: Quartz.kCVPixelFormatType_32BGRA})
        self._queue = dispatch_queue_create(b"orphe.camera", DISPATCH_QUEUE_SERIAL)
        self._sink = _Sink.alloc().initWithOwner_(self)
        out.setSampleBufferDelegate_queue_(self._sink, self._queue)
        if not session.canAddOutput_(out):
            self.error = "cannot add a video output to the session"
            self.ok = False
            return False
        session.addOutput_(out)

        session.commitConfiguration()
        session.startRunning()

        # THE important part: the format is applied *after* startRunning(). Done
        # before, the session overwrites it and the device settles at 30 fps
        # (measured 30.0 vs 60.5 fps - see the module docstring).
        self._dev = dev
        self._nudges = 0
        self._apply_format()

        self._session = session
        self.device_name = dev.localizedName()
        # The session preset switches the format a moment after startRunning(), so
        # the authoritative size comes from the frames themselves (see _on_sample).
        dims = AVF.CMVideoFormatDescriptionGetDimensions(dev.activeFormat().formatDescription())
        self.width, self.height = int(dims.width), int(dims.height)
        with self._lock:
            self.frames = 0
            self.encoded = 0
            self.fps = 0.0
        self._last_frame_at = time.monotonic()
        self.ok = True
        self.error = None
        print(f"  camera: {self.device_name} {self.width}x{self.height}")
        return True

    def _apply_format(self):
        """(Re-)assert the 60 fps format on the running device."""
        dev = self._dev
        if dev is None:
            return
        want = self._pick_format(dev)
        if want is None:
            return
        try:
            dev.lockForConfiguration_(None)
            dev.setActiveFormat_(want)
            dev.setActiveVideoMinFrameDuration_(CMTimeMake(1, self.fps_target))
            dev.setActiveVideoMaxFrameDuration_(CMTimeMake(1, self.fps_target))
            dev.unlockForConfiguration()
            time.sleep(FORMAT_SETTLE_SEC)   # it renegotiates for a moment
        except Exception:
            pass

    def _nudge(self, now):
        """Push the device back to the target rate if it drifted down.

        Connecting or scanning BLE next to the phone makes Continuity Camera drop
        to 30 fps and stay there; re-asserting the format while the session keeps
        running brings it back to 60 without a reconnect (which is what used to
        wedge AVFoundation).
        """
        if self._session is None or self._dev is None:
            return
        if self.fps >= self.fps_target * 0.8 or now - self._last_nudge < 5.0:
            return
        if self._nudges >= NUDGE_LIMIT:
            return  # the link itself is at 30 fps; re-asserting cannot help
        self._last_nudge = now
        self._nudges += 1
        print(f"  camera: {self.fps:.0f} fps - re-asserting {self.fps_target} fps format")
        self._apply_format()

    def _close(self):
        session, self._session = self._session, None
        self._sink = None
        self._queue = None
        self.ok = False
        if session is not None:
            try:
                session.stopRunning()
            except Exception:
                pass

    # -- called on the capture queue -------------------------------------- #
    def _on_sample(self, buffer):
        pix = AVF.CMSampleBufferGetImageBuffer(buffer)
        if pix is None:
            return
        ts = AVF.CMSampleBufferGetPresentationTimeStamp(buffer)
        pts = float(ts.value) / float(ts.timescale) if ts.timescale else None

        Quartz.CVPixelBufferLockBaseAddress(pix, 1)  # 1 = read only
        try:
            w = Quartz.CVPixelBufferGetWidth(pix)
            h = Quartz.CVPixelBufferGetHeight(pix)
            stride = Quartz.CVPixelBufferGetBytesPerRow(pix)
            base = Quartz.CVPixelBufferGetBaseAddress(pix)
            buf = base.as_buffer(Quartz.CVPixelBufferGetDataSize(pix))
        finally:
            Quartz.CVPixelBufferUnlockBaseAddress(pix, 1)

        import cv2
        import numpy as np
        arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, stride)[:, :w * 4]
        frame = arr.reshape(h, w, 4)[:, :, :3]          # BGRA -> BGR

        if w > self.max_width:
            scale = self.max_width / float(w)
            frame = cv2.resize(frame, (self.max_width, int(h * scale)))
        ok, jpg = cv2.imencode(".jpg", np.ascontiguousarray(frame),
                               [int(cv2.IMWRITE_JPEG_QUALITY), self.quality])
        if not ok:
            return
        blob = jpg.tobytes()

        self._last_frame_at = time.monotonic()
        self.last_pts = pts
        if self.width != w or self.height != h:
            self.width, self.height = w, h

        with self._lock:
            self.frames += 1
        # at 60 fps a 1080p BGRA frame plus a JPEG encode per frame would eat the
        # machine; the browser preview only needs preview_fps
        now = time.monotonic()
        if now - self._last_encode < 1.0 / max(self.preview_fps, 1):
            return
        self._last_encode = now
        with self._lock:
            self.encoded += 1
            self._latest = blob
            self._seq += 1
            self._wakeup.notify_all()


# --------------------------------------------------------------------------- #
# standalone check: python active/camera.py [name-hint]
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    import sys
    hint = sys.argv[1] if len(sys.argv) > 1 else "iPhone"
    cam = CameraSource(name_hint=hint)
    cam.start()
    try:
        for _ in range(6):
            time.sleep(1.0)
            st = cam.status()
            print(f"{st['device']!r:22} {st['width']}x{st['height']} "
                  f"{st['fps']:5.1f} fps  frames={st['frames']:5} "
                  f"reopens={st['reopens']} err={st['error']}")
    finally:
        cam.stop()
