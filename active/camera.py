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
* device chosen **explicitly**: `list_cameras()` reports what AVFoundation
  exposes right now and `CameraSource.set_target(uid)` pins one of them by
  `uniqueID()`. Nothing is opened until something is picked, so a stray iPhone or
  the built-in camera can never be recorded by accident. A `name_hint` ("iPhone"
  matches `iPhone14,5`) is kept for scripts and `python camera.py [hint]`.
* **opening is a decision, not a side effect**: `connect` / `disconnect` are
  separate from the pin. The dashboard starts with the camera closed (nothing is
  opened until somebody presses เชื่อมต่อ) and the page's ตัดการเชื่อมต่อ button
  closes the AVFoundation session again while *keeping* the pinned uid, so
  reconnecting is one click and never a re-scan.
* explicit format selection, capped at `capture_width` (1280 by default) which
  is a lot cheaper to decode than 1080p.
* the device's presentation timestamp for every frame, kept in `status()`, which
  is the number a later IMU+video alignment needs.
* a watchdog: if frames stop arriving the session is torn down and reopened, so
  a camera that disappears and comes back recovers without restarting anything.

"Scanning for nearby iPhones" is *not* something an app can do: macOS decides
which Continuity Cameras exist (same Apple ID, phone nearby, unlocked and awake)
and only then lists them in the device array. A scan here is therefore a fresh
look at that list - instant, no radio, and honest about what the OS is willing to
hand over.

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

import csv
import threading
import time
from pathlib import Path

import AVFoundation as AVF
import Quartz
from CoreMedia import CMTimeMake, CMTimeSubtract
from Foundation import NSObject, NSURL
from libdispatch import dispatch_queue_create, DISPATCH_QUEUE_SERIAL
import objc

# Recording: H.264 in the MP4 container, encoded by VideoToolbox on the GPU side
# of things. 12 Mbit/s is ~5.4 GB/h for 1080p60 and looks like the phone's own
# footage; the preview's JPEG quality does not apply to the recorded stream.
VIDEO_BITRATE = 12_000_000
VIDEO_KEYFRAME_INTERVAL = 60   # one keyframe per second at 60 fps

# What the dashboard shows while no device has been picked. Deliberately not an
# error in the "something broke" sense: opening a camera is now a decision, not a
# guess, so this text is the only thing standing between you and the wrong phone.
NO_SELECTION_ERROR = ("no camera selected - press Scan on the camera card, then "
                     "pick the device and press connect")
# Not an error: the human closed the camera on purpose, so the page shows a calm
# hint instead of a red warning. `ok` is False and `connected` is False.
DISCONNECTED_HINT = "camera disconnected - press เชื่อมต่อ on the camera card"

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


class VideoRecorder:
    """Writes every captured frame to `<dir>/camera.mp4` plus a frame index.

    Deliberately takes the CVPixelBuffer straight from the capture callback
    instead of going through the preview's JPEG path: the preview deliberately
    drops frames down to `preview_fps`, and a recording must not.

    `camera_index.csv` is the piece that makes IMU/video alignment possible at
    all: for every frame that is actually in the file, it records the frame's
    own presentation timestamp and the host clock when it arrived. A uniform
    `frames / fps` assumption cannot survive a dropped frame; the index can.
    """

    def __init__(self, directory, bitrate=VIDEO_BITRATE):
        self.dir = Path(directory)
        self.mp4_path = self.dir / "camera.mp4"
        self.index_path = self.dir / "camera_index.csv"
        self.bitrate = bitrate
        self._fh = open(self.index_path, "w", newline="")
        self._csv = csv.writer(self._fh)
        self._csv.writerow(["frame_no", "pts_s", "pts_rel_s", "host_ms",
                            "w", "h", "gap_ms"])
        self._writer = None
        self._input = None
        self._adaptor = None
        self._pool = None
        self._t0_pts = None
        self._last_rel_s = None
        self._copy_mode = False
        self._done = False
        self._lock = threading.Lock()
        self.width = 0
        self.height = 0
        self.frames = 0
        self.writer_skips = 0
        self.append_failures = 0
        self.error = None
        self.started_at = None
        self.last_host_ms = 0.0

    # -- capture queue ----------------------------------------------------- #
    def frame(self, pix, ts, t0_mono):
        """Append one frame. Called on the AVFoundation capture queue."""
        host_ms = (time.monotonic() - t0_mono) * 1000.0
        with self._lock:
            if self._done:
                return
            if self._writer is None and not self._open(pix):
                return
            if self._input is None or not self._input.isReadyForMoreMediaData():
                self.writer_skips += 1
                return
            if self._t0_pts is None:
                self._t0_pts = ts          # frame 0 is t=0 in the file and in the index
                # The session origin IS the first frame's PTS, so samples must be
                # appended with their absolute time - the writer subtracts the
                # origin itself. Appending relative times here yields a file whose
                # track duration is 0 (QuickTime shows 0:00), which is exactly the
                # bug this comment exists to keep from coming back.
                self._writer.startSessionAtSourceTime_(ts)
                self.started_at = time.monotonic()
            if not self._append(pix, ts):
                self.append_failures += 1
                if self.append_failures == 1:
                    print(f"  camera: video append failed: {self._writer.error()}")
                if self.append_failures > 30 and self.error is None:
                    self.error = "every video append fails - recording stopped"
                    self._done = True
                return

            rel = CMTimeSubtract(ts, self._t0_pts)
            rel_s = float(rel.value) / float(rel.timescale) if rel.timescale else 0.0
            gap_ms = 0.0 if self._last_rel_s is None else (rel_s - self._last_rel_s) * 1000.0
            self._last_rel_s = rel_s
            pts_s = float(ts.value) / float(ts.timescale) if ts.timescale else 0.0
            self._csv.writerow([self.frames, f"{pts_s:.6f}", f"{rel_s:.6f}",
                                f"{host_ms:.3f}", self.width, self.height,
                                f"{gap_ms:.3f}"])
            self.frames += 1
            self.last_host_ms = host_ms

    # -- writer ------------------------------------------------------------ #
    def _open(self, pix):
        self.width = Quartz.CVPixelBufferGetWidth(pix)
        self.height = Quartz.CVPixelBufferGetHeight(pix)
        if not self.width or not self.height:
            self.error = "empty pixel buffer"
            return False
        try:
            self.mp4_path.unlink()      # AVAssetWriter refuses an existing file
        except FileNotFoundError:
            pass
        url = NSURL.fileURLWithPath_(str(self.mp4_path))
        writer, err = AVF.AVAssetWriter.assetWriterWithURL_fileType_error_(
            url, AVF.AVFileTypeMPEG4, None)
        if writer is None:
            self.error = f"AVAssetWriter: {err}"
            return False
        settings = {
            AVF.AVVideoCodecKey: AVF.AVVideoCodecTypeH264,
            AVF.AVVideoWidthKey: self.width,
            AVF.AVVideoHeightKey: self.height,
            AVF.AVVideoCompressionPropertiesKey: {
                AVF.AVVideoAverageBitRateKey: self.bitrate,
                AVF.AVVideoMaxKeyFrameIntervalKey: VIDEO_KEYFRAME_INTERVAL,
                AVF.AVVideoProfileLevelKey: AVF.AVVideoProfileLevelH264HighAutoLevel,
            },
        }
        inp = AVF.AVAssetWriterInput.assetWriterInputWithMediaType_outputSettings_(
            AVF.AVMediaTypeVideo, settings)
        inp.setExpectsMediaDataInRealTime_(True)
        attrs = {
            Quartz.kCVPixelBufferPixelFormatTypeKey: Quartz.kCVPixelFormatType_32BGRA,
            Quartz.kCVPixelBufferWidthKey: self.width,
            Quartz.kCVPixelBufferHeightKey: self.height,
        }
        adaptor = (AVF.AVAssetWriterInputPixelBufferAdaptor
                   .assetWriterInputPixelBufferAdaptorWithAssetWriterInput_sourcePixelBufferAttributes_(
                       inp, attrs))
        writer.addInput_(inp)
        if not writer.startWriting():
            self.error = f"startWriting: {writer.error()}"
            return False
        self._writer, self._input, self._adaptor = writer, inp, adaptor
        self._pool = adaptor.pixelBufferPool()
        return True

    def _append(self, pix, rel):
        if not self._copy_mode:
            if self._adaptor.appendPixelBuffer_withPresentationTime_(pix, rel):
                return True
            # The camera hands us IOSurface-backed buffers; if the encoder will
            # not take them directly, copy through a pool of our own instead of
            # losing the take.
            self._copy_mode = self._pool is not None
            if not self._copy_mode:
                return False
        return self._append_copy(pix, rel)

    def _append_copy(self, pix, rel):
        w = Quartz.CVPixelBufferGetWidth(pix)
        h = Quartz.CVPixelBufferGetHeight(pix)
        status, dst = Quartz.CVPixelBufferPoolCreatePixelBuffer(None, self._pool, None)
        if status != 0 or dst is None:
            return False
        Quartz.CVPixelBufferLockBaseAddress(pix, 1)
        Quartz.CVPixelBufferLockBaseAddress(dst, 0)
        try:
            src_stride = Quartz.CVPixelBufferGetBytesPerRow(pix)
            dst_stride = Quartz.CVPixelBufferGetBytesPerRow(dst)
            src = memoryview(Quartz.CVPixelBufferGetBaseAddress(pix)
                             .as_buffer(Quartz.CVPixelBufferGetDataSize(pix))).cast("B")
            dstv = memoryview(Quartz.CVPixelBufferGetBaseAddress(dst)
                              .as_buffer(Quartz.CVPixelBufferGetDataSize(dst))).cast("B")
            row_bytes = w * 4
            for row in range(h):
                dstv[row * dst_stride: row * dst_stride + row_bytes] = \
                    src[row * src_stride: row * src_stride + row_bytes]
        finally:
            Quartz.CVPixelBufferUnlockBaseAddress(dst, 0)
            Quartz.CVPixelBufferUnlockBaseAddress(pix, 1)
        return bool(self._adaptor.appendPixelBuffer_withPresentationTime_(dst, rel))

    # -- lifecycle --------------------------------------------------------- #
    def _read_back_duration(self):
        """Duration as the OS sees it - the only number a player will agree with.

        Trusting our own frame count hid a real bug once (a playable-looking mp4
        with a 0 s track). Checking the file after closing costs one AVURLAsset.
        """
        try:
            asset = AVF.AVURLAsset.URLAssetWithURL_options_(
                NSURL.fileURLWithPath_(str(self.mp4_path)), None)
            d = asset.duration()
            return float(d.value) / float(d.timescale) if d.timescale else 0.0
        except Exception:
            return 0.0

    def flush(self):
        try:
            self._fh.flush()
        except OSError:
            pass

    def close(self):
        with self._lock:
            self._done = True
            writer, inp = self._writer, self._input
            self._writer = self._input = None
        if writer is not None and inp is not None:
            inp.markAsFinished()
            finished = threading.Event()
            writer.finishWritingWithCompletionHandler_(lambda: finished.set())
            finished.wait(timeout=15.0)
            if writer.status() not in (2,):  # 2 = AVAssetWriterStatusCompleted
                self.error = self.error or f"finishWriting: {writer.error()}"
        self.verified_duration_s = self._read_back_duration()
        if self.frames and not self.verified_duration_s:
            self.error = self.error or (
                "the finished file reports a duration of 0 s - the sample "
                "timestamps do not agree with the session start")
        self.flush()
        try:
            self._fh.close()
        except OSError:
            pass
        return self.status()

    def status(self):
        size = self.mp4_path.stat().st_size if self.mp4_path.exists() else 0
        duration = 0.0
        if self._last_rel_s is not None:
            duration = self._last_rel_s
        return {
            "file": str(self.mp4_path),
            "index": str(self.index_path),
            "width": self.width,
            "height": self.height,
            "frames": self.frames,
            "writer_skips": self.writer_skips,
            "append_failures": self.append_failures,
            "duration_s": round(duration, 3),
            "verified_duration_s": round(getattr(self, "verified_duration_s", 0.0), 3),
            "measured_fps": round(self.frames / duration, 2) if duration > 0 else 0.0,
            "bytes": size,
            "copy_mode": self._copy_mode,
            "error": self.error,
        }


# --------------------------------------------------------------------------- #
# device discovery
# --------------------------------------------------------------------------- #
def _field(fn, default=None):
    """Read an AVFoundation property that may not exist on this macOS version."""
    try:
        return fn()
    except Exception:
        return default


def list_cameras(iphone_only=False):
    """Every video device AVFoundation exposes right now, ready for a UI.

    This is the honest form of "scan for nearby iPhones": an app cannot discover
    a phone that iOS has not published, so we list what the OS has made available
    and let a human pick. Cheap enough to call on every button press (~1-3 ms),
    and safe to call from the HTTP thread: it never touches a session.

    Each entry carries the `uniqueID()` that `CameraSource.set_target()` pins, so
    the pick survives the device leaving and coming back - the same phone can be
    recorded tomorrow without matching on a name that might mean someone else.
    """
    out = []
    try:
        devices = AVF.AVCaptureDevice.devicesWithMediaType_(AVF.AVMediaTypeVideo)
    except Exception:
        return out
    for dev in devices:
        try:
            model = _field(dev.modelID) or ""
            dtype = str(_field(dev.deviceType) or "")
            max_fps = 0.0
            max_w = max_h = 0
            for fmt in dev.formats():
                dims = AVF.CMVideoFormatDescriptionGetDimensions(fmt.formatDescription())
                max_w, max_h = max(max_w, int(dims.width)), max(max_h, int(dims.height))
                for rng in fmt.videoSupportedFrameRateRanges():
                    max_fps = max(max_fps, float(rng.maxFrameRate()))
            entry = {
                "uid": str(_field(dev.uniqueID) or ""),
                "name": str(_field(dev.localizedName) or "(unnamed)"),
                "model": model,
                "type": dtype,
                "external": any(k in dtype for k in ("External", "Continuity", "DeskView")),
                "iphone": model.lower().startswith("iphone"),
                "connected": bool(_field(dev.isConnected, True)),
                "max_fps": round(max_fps, 1),
                "max_width": max_w,
                "max_height": max_h,
            }
        except Exception:
            continue
        if entry["uid"] and (not iphone_only or entry["iphone"]):
            out.append(entry)
    # iPhones first, then external cameras, then whatever is left (built-in)
    out.sort(key=lambda d: (not d["iphone"], not d["external"], d["name"].lower()))
    return out


class CameraSource:
    """Keeps the newest JPEG of a camera; browser clients share one encode."""

    def __init__(self, name_hint=None, max_width=960, quality=70,
                 capture_width=1920, capture_height=1080, fps=TARGET_FPS,
                 preview_fps=PREVIEW_FPS, allow_fallback=False,
                 video_bitrate=VIDEO_BITRATE, uid=None, connect=True):
        self.name_hint = name_hint
        # Pinned by the UI (`set_target`): the AVFoundation uniqueID of the one
        # device we are allowed to open. None means "nothing chosen yet".
        self.target_uid = (uid or None)
        self.selected_name = None
        # The human's intent, kept apart from the pin: pinning says *which*
        # device, `want_open` says *whether* we may open it. `connect=False`
        # (the dashboard default) means the process starts with the camera closed
        # even when a uid was given on the command line.
        self.want_open = bool(connect)
        self.max_width = max_width
        self.quality = quality
        self.capture_width = capture_width
        self.capture_height = capture_height
        self.fps_target = fps
        self.preview_fps = preview_fps
        self.video_bitrate = video_bitrate
        # Silently switching to the built-in camera when the phone is asleep is
        # worse than showing nothing: you think you are recording the iPhone.
        self.allow_fallback = allow_fallback
        self.matched = False
        self.available = []

        self.ok = False
        self.error = self._idle_error()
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

        # recording (frames are handed over on the capture queue)
        self._rec = None
        self._rec_t0 = 0.0
        self._rec_lock = threading.Lock()

        # AVFoundation state (only touched by the worker thread)
        self._session = None
        self._sink = None
        self._queue = None

    # -- public API -------------------------------------------------------- #
    def _idle_error(self):
        """What the page should say while no session is open."""
        if not self.want_open:
            return None
        return None if not self.needs_selection() else NO_SELECTION_ERROR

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
        """Drop the session and open the device again.

        Returns False when the camera is deliberately closed: reopening a camera
        nobody asked for is exactly the behaviour `disconnect` exists to stop.
        """
        if not self.want_open:
            return False
        self._reopen_times.clear()   # an explicit request resets the give-up counter
        self.error = self._idle_error()
        self._force_reopen = True
        with self._lock:
            self._wakeup.notify_all()
        return True

    def connect(self):
        """Open the pinned camera (`POST`-free: GET /camera/connect).

        A pin is not required first - the caller gets `needs_selection` back and
        the page says "press Scan". Nothing is guessed.
        """
        self.want_open = True
        self.error = self._idle_error()
        self._reopen_times.clear()
        self._force_reopen = True
        with self._lock:
            self._wakeup.notify_all()
        print("  camera: connected" if not self.needs_selection()
              else "  camera: connect requested, but no device is selected")
        return self.status()

    def disconnect(self):
        """Close the session and stay closed until `connect()`.

        The pinned uid/name survive: disconnecting is "stop using the camera",
        not "forget which one". The worker thread does the actual teardown, so
        this only sets intent and wakes it (no AVFoundation calls from the HTTP
        thread).
        """
        self.want_open = False
        self.error = None
        self._force_reopen = True
        with self._lock:
            self._wakeup.notify_all()
        print(f"  camera: disconnected ({self.selected_name or 'session closed'})")
        return self.status()

    # -- selection --------------------------------------------------------- #
    def needs_selection(self):
        """True while no device has been picked (uid or name_hint)."""
        return not (self.target_uid or self.name_hint)

    def set_target(self, uid, name=None):
        """Pin the camera by AVFoundation `uniqueID`; None deselects.

        Called from the HTTP thread when the page's picker is used. The worker
        thread only reads `target_uid`/`name_hint`, and `_force_reopen` is the
        hand-off, so no lock ordering games are needed. A pinned device that is
        absent is *not* substituted: that is the whole point of pinning.
        """
        uid = (uid or "").strip() or None
        changed = uid != self.target_uid
        self.target_uid = uid
        self.name_hint = None          # an explicit pick beats any CLI hint
        self.selected_name = name or self.selected_name
        # Picking a device is also the request to use it; clearing the pick closes
        # the session again (`/camera/select?uid=` with an empty uid).
        self.want_open = bool(uid)
        self._reopen_times.clear()
        self.error = self._idle_error()
        if changed or not uid:
            self._force_reopen = True
        with self._lock:
            self._wakeup.notify_all()
        return self.target_uid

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
            "selected_uid": self.target_uid,
            "selected_name": self.selected_name,
            "needs_selection": self.needs_selection(),
            # Intent, not evidence: True while the camera is allowed to be open.
            # `ok` is the evidence (frames are actually arriving).
            "connected": self.want_open,
            # One sentence the page can print as-is; None while it is open.
            "hint": None if self.want_open else DISCONNECTED_HINT,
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
            "recording": self._rec is not None,
        }

    # -- recording --------------------------------------------------------- #
    def start_recording(self, directory, t0, bitrate=None):
        """Write every captured frame to `<directory>/camera.mp4`.

        `t0` is the session origin (`time.monotonic`) that the IMU rows count
        from, so both streams share one host time base.
        """
        rec = VideoRecorder(directory, bitrate=bitrate or self.video_bitrate)
        with self._rec_lock:
            self._rec_t0 = t0
            self._rec = rec
        return rec

    def stop_recording(self):
        with self._rec_lock:
            rec, self._rec = self._rec, None
        return rec.close() if rec is not None else None

    def recording_status(self):
        rec = self._rec
        return rec.status() if rec is not None else None

    def flush_recording(self):
        rec = self._rec
        if rec is not None:
            rec.flush()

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
                if self.want_open:
                    print("  camera: restart requested" if self._session is not None
                          else "  camera: opening")
                else:
                    print("  camera: closing the session (disconnected)")
                self._close()
                self._stop.wait(0.5)
                continue
            if self._session is None:
                if not self.want_open:
                    # Deliberately closed: sit idle instead of enumerating the
                    # device list. connect()/set_target() wakes us.
                    self._stop.wait(0.5)
                    continue
                if self.needs_selection():
                    # Nothing picked yet: sit idle instead of enumerating the device
                    # list every 2 s. set_target() flips _force_reopen and wakes us.
                    self._stop.wait(0.5)
                    continue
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
        """Return (device, matched). matched is False only for a fallback pick.

        Priority: the uid pinned by the UI, then an explicit `name_hint` (CLI /
        `python camera.py iPhone`), then the first device if `allow_fallback`.
        """
        devices = AVF.AVCaptureDevice.devicesWithMediaType_(AVF.AVMediaTypeVideo)
        self.available = [d.localizedName() for d in devices]
        if self.target_uid:
            for dev in devices:
                if dev.uniqueID() == self.target_uid:
                    self.selected_name = dev.localizedName()
                    return dev, True
            return None, False      # the pinned phone is gone - never substitute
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
            if self.target_uid:
                self.error = (f"selected camera "
                              f"{self.selected_name or self.target_uid!r} is not "
                              f"available (uid {self.target_uid}; found: {names}) - "
                              f"unlock/keep the phone awake, or Scan and pick again")
            elif self.name_hint:
                self.error = (f"requested camera {self.name_hint!r} is not available "
                              f"(found: {names}) - unlock/keep the phone awake; "
                              f"retrying every 2 s")
            else:
                self.error = NO_SELECTION_ERROR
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

        # Recording taps the buffer here, before the preview's downscale and its
        # preview_fps gate: the recorded stream must keep every captured frame.
        rec = self._rec
        if rec is not None:
            try:
                rec.frame(pix, ts, self._rec_t0)
            except Exception as exc:   # never break the preview over a video error
                print(f"  camera: recorder error {type(exc).__name__}: {exc}")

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
# standalone check: python active/camera.py --list    (what macOS exposes)
#                   python active/camera.py [uid | name-hint]
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] in ("-l", "--list"):
        for d in list_cameras():
            kind = "iPhone" if d["iphone"] else ("external" if d["external"] else "built-in")
            print(f"{d['name']!r:26} {d['model']:14} {kind:8} "
                  f"{d['max_width']}x{d['max_height']}@{d['max_fps']:.0f}  {d['uid']}")
        raise SystemExit(0)
    # argv[1]: a uid (contains '-') or a name/model hint
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    uid = arg if arg and "-" in arg else None
    cam = CameraSource(uid=uid, name_hint=None if uid else (arg or "iPhone"))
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
