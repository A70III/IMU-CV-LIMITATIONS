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

Measured on this Mac (2026-11):
    iPhone 13 'L {II} S Camera' (Continuity): 1920x1080, delivers ~30 fps even
    though the format advertises 60 and activeVideoMinFrameDuration reads 1/60.
    Built-in FaceTime HD: 1280x720 @ 30 fps.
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
TARGET_FPS = 30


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
                 capture_width=1280, fps=TARGET_FPS):
        self.name_hint = name_hint
        self.max_width = max_width
        self.quality = quality
        self.capture_width = capture_width
        self.fps_target = fps

        self.ok = False
        self.error = None
        self.device_name = None
        self.width = 0
        self.height = 0
        self.fps = 0.0
        self.frames = 0
        self.reopens = 0
        self.last_pts = None

        self._seq = 0
        self._latest = None
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._last_frame_at = 0.0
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
            "width": self.width,
            "height": self.height,
            "out_width": out_w,
            "fps": round(fps, 1),
            "frames": frames,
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
                self._stop.wait(1.0)
                continue

            # fps is measured from real frames, never read from the device
            # fps is measured from real frames, never read from the device
            if now - window_start >= 1.0:
                with self._lock:
                    frames_now = self.frames
                self.fps = (frames_now - window_frames) / (now - window_start)
                window_start, window_frames = now, frames_now
            self._stop.wait(0.05)
        self._close()

    # -- session plumbing -------------------------------------------------- #
    def _pick_device(self):
        devices = AVF.AVCaptureDevice.devicesWithMediaType_(AVF.AVMediaTypeVideo)
        hint = (self.name_hint or "").lower()
        if hint:
            for dev in devices:
                name = (dev.localizedName() or "").lower()
                model = (dev.modelID() or "").lower()
                if hint in name or hint in model:
                    return dev
        return devices[0] if devices else None

    def _pick_format(self, dev):
        """Largest format no wider than capture_width that can do TARGET_FPS."""
        best, best_key = None, None
        for fmt in dev.formats():
            dims = AVF.CMVideoFormatDescriptionGetDimensions(fmt.formatDescription())
            ranges = fmt.videoSupportedFrameRateRanges()
            max_fps = max((float(r.maxFrameRate()) for r in ranges), default=0.0)
            if max_fps < min(TARGET_FPS, 24) or dims.width > self.capture_width:
                continue
            key = (dims.width, dims.height)
            if best_key is None or key > best_key:
                best, best_key = fmt, key
        return best

    def _open(self):
        dev = self._pick_device()
        if dev is None:
            self.error = "no camera device found"
            self.ok = False
            return False

        session = AVF.AVCaptureSession.alloc().init()
        session.beginConfiguration()
        # the session preset decides the format, not the device alone: with the
        # default (High) the iPhone comes back up at 1920x1080 even though a
        # 1280x720 format was set, which costs CPU for a 960 px preview.
        preset = (AVF.AVCaptureSessionPreset1280x720 if self.capture_width <= 1280
                  else AVF.AVCaptureSessionPresetHigh)
        if session.canSetSessionPreset_(preset):
            session.setSessionPreset_(preset)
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

        # The session preset owns the format; pin the rate on the device.
        try:
            dev.lockForConfiguration_(None)
            dev.setActiveVideoMinFrameDuration_(CMTimeMake(1, self.fps_target))
            dev.setActiveVideoMaxFrameDuration_(CMTimeMake(1, self.fps_target))
            dev.unlockForConfiguration()
        except Exception:
            pass  # not every camera accepts a manual frame duration

        session.commitConfiguration()
        session.startRunning()

        # Now that the session runs, take the format over explicitly. Doing this
        # before startRunning() loses to the preset (the device came back at
        # 1920x1080); done afterwards the 720p format sticks.
        want = self._pick_format(dev)
        if want is not None:
            try:
                dev.lockForConfiguration_(None)
                dev.setActiveFormat_(want)
                dev.setActiveVideoMinFrameDuration_(CMTimeMake(1, self.fps_target))
                dev.setActiveVideoMaxFrameDuration_(CMTimeMake(1, self.fps_target))
                dev.unlockForConfiguration()
            except Exception:
                pass

        self._session = session
        self.device_name = dev.localizedName()
        # The session preset switches the format a moment after startRunning(), so
        # the authoritative size comes from the frames themselves (see _on_sample).
        dims = AVF.CMVideoFormatDescriptionGetDimensions(dev.activeFormat().formatDescription())
        self.width, self.height = int(dims.width), int(dims.height)
        with self._lock:
            self.frames = 0
            self.fps = 0.0
        self._last_frame_at = time.monotonic()
        self.ok = True
        self.error = None
        print(f"  camera: {self.device_name} {self.width}x{self.height}")
        return True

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
