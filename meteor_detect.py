# -*- coding: utf-8 -*-
"""
Meteor detector for the video stream from a Luckfox Pico (or any camera / video files).

Runs on the PC (Windows 7+ / Linux), Python 3.8+.
Installing on Windows 7:
  pip install numpy==1.24.4 opencv-python==4.5.5.64

Examples:
  python meteor_detect.py --preview                     # look at the picture, set the focus
  python meteor_detect.py                               # watch the sky (rtsp://192.168.0.106/live/0)
  python meteor_detect.py --start 17:00 --stop 07:00    # only at night
  python meteor_detect.py --source D:\\video            # check recorded files (e.g. from microSD)

How it works: for every pixel, the background and noise level are tracked. Pixels
that suddenly become brighter than the background are grouped into an "event". An
event counts as a meteor if the bright spot moves in a straight line, fast enough,
and lasts from 3 frames to a few seconds (planes and satellites last longer and
are slower, and twinkling stars do not move in a straight line).

A colour picture means the camera is in day mode (see --daynight in
luckfox_meteor_setup.py): the detector then does not analyse frames and waits
for night. For colour cameras, turn this off with --no-day-pause.

For each meteor it saves: *_stack.jpg (all frames of the event combined by
maximum), *_mark.jpg (the same with the track marked), *.mp4 (a clip with some
margin before and after) and a row in meteors.csv. The date and time on the video
come from the camera's own overlay (luckfox_meteor_setup.py --station / --no-osd).
"""

from __future__ import print_function

import argparse
import collections
import csv
import datetime
import glob
import math
import os
import sys
import threading
import time

# RTSP over TCP - fewer broken frames than over UDP
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")

try:
    import numpy as np
    import cv2
except ImportError:
    print("numpy and OpenCV are required. Install them with:\n"
          "  pip install numpy==1.24.4 opencv-python==4.5.5.64")
    sys.exit(1)


VIDEO_EXT = (".mp4", ".avi", ".mkv", ".mov", ".ts", ".flv", ".h264", ".h265")


def log(msg):
    print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def utc_label(ts, station=""):
    """Label text like on network station videos: "UA0005 2025-12-13 01:06:19 UTC"."""
    text = datetime.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S UTC")
    return (station + " " + text) if station else text


def draw_label(img, text):
    """White text with a dark outline in the top-left corner, sized to the picture
    (the bottom-left corner holds the camera's own date/time overlay)."""
    scale = max(0.4, img.shape[1] / 1280.0 * 0.7)
    org = (10, int(round(40 * scale)))
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), 3, cv2.LINE_AA)
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255), 1, cv2.LINE_AA)


def is_colour(frame):
    """The camera's meteor (night) mode gives a black-and-white picture, day mode a colour one.
    We look at how much the colour varies across the frame: in a b/w frame the channel
    differences are the same everywhere (0, or a constant offset after re-encoding, e.g.
    MJPEG gives ~4), while in a colour frame they vary (buildings, trees, sky). A strong
    uniform tint (blue sky filling the frame) also counts as colour."""
    if frame.ndim == 2:
        return False
    s = frame[::8, ::8].astype(np.int16)
    c1 = s[..., 0] - s[..., 1]
    c2 = s[..., 2] - s[..., 1]
    m1, m2 = float(np.median(c1)), float(np.median(c2))
    spread = float((np.abs(c1 - m1) + np.abs(c2 - m2)).mean())
    return spread > 0.5 or abs(m1) + abs(m2) > 12


# --------------------------------------------------------------------------
# Frame sources
# --------------------------------------------------------------------------

STALL_WINDOW = 20.0             # seconds: with fewer than STALL_MIN_FPS frames per second over
STALL_MIN_FPS = 2.0             # this window, the stream is treated as dead and reconnected


def open_capture(url):
    """Opens a stream; with timeouts where OpenCV supports them (4.6+), so a dead connection
    does not block reading for ever."""
    params = []
    for name in ("CAP_PROP_OPEN_TIMEOUT_MSEC", "CAP_PROP_READ_TIMEOUT_MSEC"):
        if hasattr(cv2, name):
            params += [getattr(cv2, name), 10000]
    if params:
        try:
            return cv2.VideoCapture(url, cv2.CAP_FFMPEG, params)
        except (TypeError, cv2.error):
            pass
    return cv2.VideoCapture(url, cv2.CAP_FFMPEG)


class StreamReader(threading.Thread):
    """Reads RTSP in a separate thread so that no delay builds up."""

    def __init__(self, url, queue_size=60, flip=False):
        threading.Thread.__init__(self)
        self.flip = flip
        self.daemon = True
        self.url = url
        self.queue = collections.deque(maxlen=queue_size)
        self.cond = threading.Condition()
        self.running = True
        self.failed = False
        self.dropped = 0
        self.started = time.time()
        self.arrivals = collections.deque(maxlen=2000)     # frame arrival times, for the watchdog
        self.cap = open_capture(url)
        self.fps = 0.0
        if self.cap.isOpened():
            self.fps = self.cap.get(cv2.CAP_PROP_FPS) or 0.0

    def opened(self):
        return self.cap.isOpened()

    def run(self):
        fails = 0
        while self.running:
            ok, frame = self.cap.read()
            if not ok or frame is None:
                fails += 1
                if fails > 50:
                    self.failed = True
                    break
                time.sleep(0.05)
                continue
            fails = 0
            self.arrivals.append(time.time())
            if self.flip:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            with self.cond:
                if len(self.queue) == self.queue.maxlen:
                    self.dropped += 1
                self.queue.append((time.time(), frame))
                self.cond.notify()
        self.cap.release()
        with self.cond:
            self.cond.notify_all()

    def get(self, timeout=5.0):
        with self.cond:
            if not self.queue:
                self.cond.wait(timeout)
            if self.queue:
                return self.queue.popleft()
        return None

    def stop(self):
        self.running = False

    def stalled(self):
        """True if hardly any frames came recently. A dead connection (for example after the
        computer slept) does not always end in an error: OpenCV may even hand over a stray
        frame every 10 s, so the frame rate is checked rather than the time since the last one."""
        now = time.time()
        if now - self.started < STALL_WINDOW:
            return False
        recent = sum(1 for t in self.arrivals if t > now - STALL_WINDOW)
        return recent < STALL_MIN_FPS * STALL_WINDOW


def iter_video_files(path):
    if os.path.isdir(path):
        files = []
        for ext in VIDEO_EXT:
            files += glob.glob(os.path.join(path, "**", "*" + ext), recursive=True)
            files += glob.glob(os.path.join(path, "**", "*" + ext.upper()), recursive=True)
        return sorted(set(files))
    return [path]


# --------------------------------------------------------------------------
# Detector
# --------------------------------------------------------------------------

class MeteorDetector(object):
    def __init__(self, args, fps, frame_shape, out_dir, source_name=""):
        self.a = args
        self.fps = fps
        self.out_dir = out_dir
        self.source_name = source_name
        h, w = frame_shape[:2]
        self.full_w, self.full_h = w, h
        self.scale = min(1.0, float(args.proc_width) / w)
        self.pw = int(round(w * self.scale))
        self.ph = int(round(h * self.scale))

        # mask: --mask, or <out>/mask.png (drawn on the web page) when it exists; it is read
        # again whenever the file changes, so a new mask works without a restart
        if args.mask and not os.path.exists(args.mask):
            raise IOError("Could not open the mask " + args.mask)
        self.mask_path = args.mask or os.path.join(out_dir, "mask.png")
        self.mask_mtime = None
        self.mask = None
        self.load_mask()

        self.pre = int(args.pre * fps)
        self.post = int(args.post * fps)
        self.gap = max(2, int(round(0.2 * fps)))
        self.max_frames = max(5, int(args.max_duration * fps))
        self.warmup = int(3 * fps)
        self.history = collections.deque(
            maxlen=self.pre + self.max_frames + self.gap + self.post + 10)

        self.bg = None
        self.noise = None
        self.prev = None                # previous analysis frame, to find new light
        self.idx = 0
        self.active = None
        self.pending = []
        self.found = 0
        self.last_hits = None

    def load_mask(self):
        """Reads the mask file (white - analyse, black - ignore) and adds the date/time overlay."""
        try:
            mtime = os.path.getmtime(self.mask_path)
        except OSError:
            mtime = None
        if self.mask is not None and mtime == self.mask_mtime:
            return
        first = self.mask_mtime is None and self.mask is None
        self.mask_mtime = mtime
        mask = None
        if mtime is not None:
            m = cv2.imread(self.mask_path, cv2.IMREAD_GRAYSCALE)
            if m is None:
                log("Could not read the mask %s - not used" % self.mask_path)
            else:
                m = cv2.resize(m, (self.pw, self.ph), interpolation=cv2.INTER_NEAREST)
                mask = (m > 127).astype(np.uint8)
                log("Mask %s: %.0f%% of the picture ignored" % (self.mask_path, 100.0 * (1 - mask.mean())))
        elif not first:
            log("Mask %s removed - analysing the whole picture" % self.mask_path)
        if self.a.osd_mask:
            # the camera's date/time overlay (bottom-left) changes every second: ignore it
            if mask is None:
                mask = np.ones((self.ph, self.pw), np.uint8)
            mask[int(self.ph * 0.90):, :int(self.pw * 0.45)] = 0
        self.mask = mask

    # ---- main step ----
    def process(self, ts, frame):
        if self.idx % 250 == 0 and self.idx:
            self.load_mask()
        gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        self.history.append((self.idx, ts, gray))
        if self.scale < 1.0:
            small = cv2.resize(gray, (self.pw, self.ph), interpolation=cv2.INTER_AREA)
        else:
            small = gray
        f = small.astype(np.float32)

        if self.bg is None:
            self.bg = f.copy()
            self.noise = np.full_like(f, 2.0)
            self.prev = f
            self.idx += 1
            return

        diff = f - self.bg
        thr = np.maximum(self.noise * self.a.sigma, self.a.min_bright)
        hits = (diff > thr).astype(np.uint8)
        if self.mask is not None:
            hits &= self.mask

        n, labels, stats, cents = cv2.connectedComponentsWithStats(hits, connectivity=8)
        clean = None
        best = None
        total = 0
        if n > 1:
            areas = stats[1:, cv2.CC_STAT_AREA]
            keep = areas >= self.a.min_area
            if keep.any():
                lut = np.zeros(n, np.uint8)
                lut[1:][keep] = 1
                clean = lut[labels]
                total = int(areas[keep].sum())
                kept_ids = np.nonzero(keep)[0]
                best = 1 + kept_ids[np.argmax(areas[keep])]
        self.last_hits = clean

        frac = total / float(self.pw * self.ph)
        disturbance = frac > self.a.max_fraction    # clouds, headlights, a flash

        # update the background and noise: more slowly where something is bright
        alpha = self.a.bg_alpha * (5.0 if disturbance else 1.0)
        if clean is not None and not disturbance:
            amap = np.where(clean > 0, alpha * 0.1, alpha).astype(np.float32)
        else:
            amap = alpha
        self.bg += amap * diff
        self.noise += amap * (np.abs(diff) - self.noise)
        np.maximum(self.noise, 0.5, out=self.noise)

        if self.idx < self.warmup:
            self.prev = f
            self.idx += 1
            return

        active_frame = total >= self.a.min_pixels and not disturbance
        if active_frame:
            if self.active is None:
                self.active = {"start": self.idx, "last": self.idx, "pts": [], "heads": [],
                               "stack": np.zeros_like(f), "reject": False}
            ev = self.active
            ev["last"] = self.idx
            cx, cy = cents[best]
            ev["pts"].append((self.idx, float(cx), float(cy)))
            ev["heads"].append((self.idx, self.new_light(f, thr)))
            np.maximum(ev["stack"], diff * clean, out=ev["stack"])
            if self.idx - ev["start"] > self.max_frames:
                ev["reject"] = True
        elif self.active is not None and (disturbance or self.idx - self.active["last"] > self.gap):
            ev = self.active
            self.active = None
            if not ev["reject"] and not disturbance:
                res = self.evaluate(ev)
                if res:
                    ev.update(res)
                    ev["save_at"] = ev["last"] + self.post
                    self.pending.append(ev)

        for ev in list(self.pending):
            if self.idx >= ev["save_at"]:
                self.pending.remove(ev)
                self.save(ev)

        self.prev = f
        self.idx += 1

    def new_light(self, f, thr):
        """Centres of the spots that got brighter since the previous frame: the moving head
        of a meteor, not the trail it leaves behind."""
        hits = ((f - self.prev) > thr).astype(np.uint8)
        if self.mask is not None:
            hits &= self.mask
        n, _, stats, cents = cv2.connectedComponentsWithStats(hits, connectivity=8)
        spots = [(int(stats[k, cv2.CC_STAT_AREA]), float(cents[k][0]), float(cents[k][1]))
                 for k in range(1, n) if stats[k, cv2.CC_STAT_AREA] >= self.a.min_area]
        spots.sort(reverse=True)
        return [(x, y) for _, x, y in spots[:20]]

    def steady_track(self, heads):
        """The longest chain of spots, one per frame (a single missed frame is allowed), that
        moves smoothly in a straight line. Flickering windows and noise do not form one."""
        k = self.pw / 960.0
        lo, hi = 1.0 * k, self.a.max_step * k   # px per frame at the analysis width
        frames = dict(heads)
        best = []
        for i0 in sorted(frames):
            for p in frames[i0]:
                chain, step = [(i0, p[0], p[1])], None
                while True:
                    last, nxt = chain[-1], None
                    for gap in (1, 2):
                        cand = []
                        for q in frames.get(last[0] + gap, ()):
                            v = ((q[0] - last[1]) / gap, (q[1] - last[2]) / gap)
                            d = math.hypot(*v)
                            if not lo <= d <= hi:
                                continue
                            if step is not None:
                                sd = math.hypot(*step)
                                if (v[0] * step[0] + v[1] * step[1]) / (d * sd) < 0.9 or not 0.4 <= d / sd <= 2.5:
                                    continue
                            cand.append((d, q, v))
                        if cand:
                            d, q, v = min(cand)
                            nxt = (last[0] + gap, q[0], q[1])
                            break
                    if nxt is None:
                        break
                    step = v
                    chain.append(nxt)
                if len(chain) > len(best):
                    best = chain
        return best

    def reset(self):
        """Start over (after day frames): save what there is and re-learn the background."""
        self.flush()
        self.bg = None
        self.warmup = self.idx + int(3 * self.fps)

    def flush(self):
        """End of video: save whatever is still waiting."""
        if self.active is not None and not self.active["reject"]:
            res = self.evaluate(self.active)
            if res:
                self.active.update(res)
                self.pending.append(self.active)
        self.active = None
        for ev in self.pending:
            self.save(ev)
        self.pending = []

    # ---- check whether it is a meteor ----
    def evaluate(self, ev):
        """Decides whether the event is saved. Two tests, and either is enough (unless
        --strict): the original one on the brightest spot of each frame, and the steady-track
        one on the moving head. The steady track also gives the true duration: the original
        test counts the fading trail too."""
        track = self.steady_track(ev.get("heads", []))
        old = self.measure(ev["pts"], self.a.min_frames)
        new = self.measure(track, self.a.min_track)
        if new["ok"]:
            res = new
        elif old["ok"] and not self.a.strict:
            res = old
        else:
            if self.a.verbose:
                log("rejected: %s; steady track: %s" % (old["why"], new["why"]))
            return None
        if self.a.verbose and not new["ok"]:
            log("saved by the original test only (steady track: %s)" % new["why"])
        res["track"] = len(track)
        return res

    def measure(self, pts, min_frames):
        """Track length, speed and straightness of (frame, x, y) points, and whether they pass."""
        if len(pts) < min_frames:
            return {"ok": False, "why": "%d frames (need %d)" % (len(pts), min_frames)}
        pts = np.array(pts, dtype=np.float64)
        t = pts[:, 0]
        xy = pts[:, 1:3]
        mean = xy.mean(axis=0)
        c = xy - mean
        cov = np.cov(c.T) if len(c) > 1 else np.eye(2)
        vals, vecs = np.linalg.eigh(cov)
        direction = vecs[:, np.argmax(vals)]
        normal = np.array([-direction[1], direction[0]])
        proj = c.dot(direction)
        perp = c.dot(normal)
        length = float(proj.max() - proj.min())
        rms = float(np.sqrt(np.mean(perp ** 2)))
        span = float(t.max() - t.min()) or 1.0
        speed = length / span
        if np.std(t) > 0 and np.std(proj) > 0:
            corr = abs(float(np.corrcoef(t, proj)[0, 1]))
        else:
            corr = 0.0

        k = self.pw / 960.0                    # thresholds are set for an analysis width of 960
        # frame-to-frame motion: a meteor moves forward along its line and never jumps across
        # the picture (flickering windows far apart can line up by chance in a few frames)
        order = np.argsort(t, kind="stable")
        dt = np.maximum(np.diff(t[order]), 1.0)
        jump = float((np.hypot(*np.diff(xy[order], axis=0).T) / dt).max()) if len(pts) > 1 else 0.0
        dp = np.diff(proj[order])
        if proj[order][-1] < proj[order][0]:
            dp = -dp
        back = float(max(0.0, -dp.min())) if len(dp) else 0.0
        ok = (length >= self.a.min_length * k and
              rms <= 2.5 + 0.08 * length and
              speed >= self.a.min_speed * k and
              corr >= 0.85 and
              jump <= self.a.max_step * k and
              back <= 3.0 * k)
        why = "frames=%d length=%.0f speed=%.1f deviation=%.1f corr=%.2f jump=%.0f back=%.1f" % (
            len(pts), length, speed, rms, corr, jump, back)
        if not ok:
            return {"ok": False, "why": why}
        i0, i1 = int(np.argmin(proj)), int(np.argmax(proj))
        if t[i0] > t[i1]:
            i0, i1 = i1, i0
        return {"ok": True, "why": why, "length": length / self.scale, "speed": speed / self.scale * self.fps,
                "p0": xy[i0] / self.scale, "p1": xy[i1] / self.scale,
                "nframes": len(pts), "duration": (t.max() - t.min() + 1) / float(self.fps)}

    # ---- saving ----
    def save(self, ev):
        frames = [h for h in self.history if ev["start"] - self.pre <= h[0] <= ev.get("save_at", ev["last"])]
        core = [h[2] for h in frames if ev["start"] <= h[0] <= ev["last"]]
        if not core:
            return
        ts0 = next(h[1] for h in frames if h[0] >= ev["start"])
        dt = datetime.datetime.fromtimestamp(ts0, datetime.timezone.utc)
        base = "meteor_%s_%03dZ" % (dt.strftime("%Y%m%d_%H%M%S"), dt.microsecond // 1000)
        path = os.path.join(self.out_dir, base)

        stack = core[0].copy()
        for g in core[1:]:
            np.maximum(stack, g, out=stack)
        cv2.imwrite(path + "_stack.jpg", stack, [cv2.IMWRITE_JPEG_QUALITY, 95])

        mark = cv2.cvtColor(stack, cv2.COLOR_GRAY2BGR)
        p0 = tuple(int(v) for v in ev["p0"])
        p1 = tuple(int(v) for v in ev["p1"])
        cv2.circle(mark, p0, 12, (0, 255, 0), 1)
        cv2.circle(mark, p1, 12, (0, 0, 255), 1)
        draw_label(mark, "%s  %.2f s" % (utc_label(ts0, self.a.station), ev["duration"]))
        cv2.imwrite(path + "_mark.jpg", mark, [cv2.IMWRITE_JPEG_QUALITY, 90])

        clip = write_clip(path, frames, self.fps)

        duration = ev["duration"]               # while the meteor moved (not its fading trail)
        csv_path = os.path.join(self.out_dir, "meteors.csv")
        upgrade_csv(csv_path)
        new = not os.path.exists(csv_path)
        with open(csv_path, "a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(CSV_HEADER)
            w.writerow([dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                        datetime.datetime.fromtimestamp(ts0).strftime("%Y-%m-%d %H:%M:%S"),
                        "%.2f" % duration, ev["nframes"], "%.0f" % ev["length"],
                        "%.0f" % ev["speed"], p0[0], p0[1], p1[0], p1[1],
                        os.path.basename(path + "_stack.jpg"),
                        os.path.basename(clip) if clip else "", self.source_name, ev["track"]])
        self.found += 1
        log("METEOR #%d: %s UTC, %.2f s, length %.0f px -> %s_stack.jpg"
            % (self.found, dt.strftime("%H:%M:%S"), duration, ev["length"], base))


CSV_HEADER = ["utc_time", "local_time", "duration_s", "frames", "length_px", "speed_px_s",
              "x0", "y0", "x1", "y1", "image", "clip", "source", "track_frames"]


def upgrade_csv(path):
    """Adds the track_frames column to a meteors.csv written by an older version."""
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
    except OSError:
        return
    if not rows or rows[0] == CSV_HEADER:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_HEADER)
        for r in rows[1:]:
            w.writerow((r + [""] * len(CSV_HEADER))[:len(CSV_HEADER)])
    os.replace(tmp, path)


def write_clip(path, frames, fps):
    if not frames:
        return None
    h, w = frames[0][2].shape[:2]
    for ext, fourcc in ((".mp4", "mp4v"), (".avi", "MJPG")):
        out = path + ext
        vw = cv2.VideoWriter(out, cv2.VideoWriter_fourcc(*fourcc), float(fps), (w, h), True)
        if vw.isOpened():
            for _, _, g in frames:
                vw.write(cv2.cvtColor(g, cv2.COLOR_GRAY2BGR))
            vw.release()
            return out
    return None


# --------------------------------------------------------------------------
# Operating modes
# --------------------------------------------------------------------------

def in_window(start, stop):
    if not start or not stop:
        return True
    now = datetime.datetime.now().strftime("%H:%M")
    if start <= stop:
        return start <= now < stop
    return now >= start or now < stop       # across midnight


def sharpness(gray):
    h, w = gray.shape[:2]
    crop = gray[h // 3: 2 * h // 3, w // 3: 2 * w // 3]
    return cv2.Laplacian(crop, cv2.CV_64F).var()


def run_preview(args):
    log("Connecting to " + args.source)
    # queue of 2 frames: show the freshest, drop the rest (a slow PC does not break the stream)
    reader = StreamReader(args.source, queue_size=2, flip=args.flip)
    if not reader.opened():
        log("Could not open the stream. Check the IP and that rkipc is running on the board.")
        return 1
    codec = int(reader.cap.get(cv2.CAP_PROP_FOURCC) or 0)
    codec_s = "".join(chr((codec >> (8 * i)) & 0xFF) for i in range(4)).strip() if codec else "?"
    reader.start()
    zoom = False
    shown = 0
    t_start = time.time()
    log("Codec: %s. Keys: z - zoom the centre 1:1 (for focusing), s - snapshot, q - quit" % codec_s)
    while True:
        item = reader.get(5)
        if item is None:
            if reader.failed or not reader.is_alive():
                log("The stream dropped.")
                break
            continue
        frame = item[1]
        gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape[:2]
        if zoom:
            view = gray[max(0, h // 2 - 270): h // 2 + 270, max(0, w // 2 - 480): w // 2 + 480]
        else:
            view = cv2.resize(gray, (960, int(960 * h / w)), interpolation=cv2.INTER_AREA)
        view = cv2.cvtColor(view, cv2.COLOR_GRAY2BGR)
        shown += 1
        fps_view = shown / max(0.001, time.time() - t_start)
        # OpenCV can only draw Latin text on the frame
        txt = "%dx%d %s  view %.0f fps  brightness %.0f  sharpness %.0f  %s" % (
            w, h, codec_s, fps_view, gray.mean(), sharpness(gray),
            "DAY (colour)" if is_colour(frame) else "NIGHT (mono)")
        cv2.putText(view, txt, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 255), 1, cv2.LINE_AA)
        cv2.imshow("Luckfox preview (q - quit)", view)
        k = cv2.waitKey(1) & 0xFF
        if k == ord("q") or k == 27:
            break
        if k == ord("z"):
            zoom = not zoom
        if k == ord("s"):
            name = "snapshot_%s.png" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            cv2.imwrite(name, gray)
            log("Snapshot: " + name)
    reader.stop()
    cv2.destroyAllWindows()
    return 0


def show_debug(det, frame):
    gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    view = cv2.resize(gray, (det.pw, det.ph), interpolation=cv2.INTER_AREA)
    view = cv2.cvtColor(view, cv2.COLOR_GRAY2BGR)
    if det.last_hits is not None:
        view[det.last_hits > 0] = (0, 0, 255)
    cv2.imshow("meteor_detect (q - stop)", view)
    return (cv2.waitKey(1) & 0xFF) != ord("q")


def run_files(args, out_dir):
    files = iter_video_files(args.source)
    if not files:
        log("No video files found: " + args.source)
        return 1
    total = 0
    for path in files:
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            log("Skipping (cannot open): " + path)
            continue
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps > 120:
            fps = args.fps
        nframes = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        t0 = os.path.getmtime(path) - (nframes / fps if nframes else 0)
        ok, frame = cap.read()
        if not ok:
            continue
        log("File: %s (%.0f fps, %d frames)" % (path, fps, nframes))
        det = MeteorDetector(args, fps, frame.shape, out_dir, os.path.basename(path))
        check_every = max(1, int(2 * fps))
        day = False
        skipped = 0
        i = 0
        while ok:
            if args.day_pause and i % check_every == 0:
                was_day, day = day, is_colour(frame)
                if day and not was_day:
                    det.reset()
            if day:
                skipped += 1
            else:
                if args.flip:
                    frame = cv2.rotate(frame, cv2.ROTATE_180)
                det.process(t0 + i / fps, frame)
                if args.show and not show_debug(det, frame):
                    return 0
            ok, frame = cap.read()
            i += 1
        det.flush()
        cap.release()
        if skipped:
            log("  skipped day (colour) frames: %d" % skipped)
        total += det.found
    log("Done. Meteors found: %d. Results: %s" % (total, out_dir))
    return 0


def run_stream(args, out_dir):
    det = None
    last_report = time.time()
    found_before = 0
    day_mode = False            # camera is in day mode (colour picture) - waiting
    while True:
        if not in_window(args.start, args.stop):
            if det is not None:
                det.flush()
                found_before += det.found
                det = None
                log("Outside the night window %s-%s, waiting..." % (args.start, args.stop))
            time.sleep(30)
            continue

        if not day_mode:
            log("Connecting to " + args.source)
        reader = StreamReader(args.source, flip=args.flip)
        if not reader.opened():
            log("Could not open the stream, retrying in 10 s.")
            time.sleep(10)
            continue
        fps = reader.fps if 1 <= reader.fps <= 60 else args.fps
        reader.start()
        first = reader.get(10)
        if first is None:
            log("No frames, reconnecting.")
            reader.stop()
            time.sleep(5)
            continue
        if args.day_pause and is_colour(first[1]):
            # by day, do not analyse and do not keep the stream open - check every minute
            reader.stop()
            if not day_mode:
                log("Camera is in day mode (colour picture) - pausing, checking every minute.")
                day_mode = True
            time.sleep(60)
            continue
        if day_mode:
            log("Camera is in night mode - starting to observe.")
            day_mode = False
        if det is None:
            det = MeteorDetector(args, fps, first[1].shape, out_dir, args.source)
            log("Running: %dx%d, %.0f fps, analysing at %dx%d. Ctrl+C to stop."
                % (first[1].shape[1], first[1].shape[0], fps, det.pw, det.ph))
        det.process(*first)
        check_every = max(1, int(2 * fps))
        n = 0
        try:
            while in_window(args.start, args.stop):
                item = reader.get(5)
                if item is None or n % 100 == 0:
                    if reader.failed or not reader.is_alive():
                        log("The stream dropped, reconnecting...")
                        break
                    if reader.stalled():
                        # e.g. after the computer slept: the connection looks open but is dead
                        log("Almost no frames for %.0f s, reconnecting..." % STALL_WINDOW)
                        break
                if item is None:
                    continue
                n += 1
                if args.day_pause and n % check_every == 0 and is_colour(item[1]):
                    det.flush()
                    found_before += det.found
                    det = None
                    log("Camera switched to day mode - pausing. Found this session: %d"
                        % found_before)
                    day_mode = True
                    break
                det.process(*item)
                if args.show and not show_debug(det, item[1]):
                    raise KeyboardInterrupt
                if time.time() - last_report > 600:
                    last_report = time.time()
                    msg = "Running. Found this session: %d" % (found_before + det.found)
                    if reader.dropped:
                        msg += ("; frames dropped: %d (the computer cannot keep up - try "
                                "--proc-width 640 or the /live/1 stream)" % reader.dropped)
                    log(msg)
        except KeyboardInterrupt:
            reader.stop()
            if det is not None:
                det.flush()
                found_before += det.found
            log("Stopped. Meteors found: %d. Results: %s" % (found_before, out_dir))
            return 0
        reader.stop()
        time.sleep(3)


def main():
    p = argparse.ArgumentParser(description="Meteor detector for Luckfox Pico / RTSP / video files")
    p.add_argument("--source", default="rtsp://192.168.0.106/live/0",
                   help="RTSP address, video file or folder of videos")
    p.add_argument("--out", default="meteors", help="folder for the results")
    p.add_argument("--preview", action="store_true", help="only show the picture (for focusing)")
    p.add_argument("--show", action="store_true", help="show a window with the detected pixels")
    p.add_argument("--flip", action="store_true", help="rotate the frame 180° (camera mounted upside down)")
    p.add_argument("--start", help="start of observing, HH:MM (e.g. 17:00)")
    p.add_argument("--stop", help="end of observing, HH:MM (e.g. 07:00)")
    p.add_argument("--mask", help="b/w PNG: white - analyse, black - ignore (trees, street lights); "
                                   "default <out>/mask.png if it exists (draw it on the web page)")
    p.add_argument("--fps", type=float, default=25.0, help="frame rate, if the source does not report it")
    p.add_argument("--proc-width", type=int, default=960, help="frame width used for analysis")
    p.add_argument("--sigma", type=float, default=5.0,
                   help="threshold in units of noise (lower - more sensitive, more false alarms)")
    p.add_argument("--min-bright", type=float, default=10.0,
                   help="minimum rise above the background, brightness levels 0..255")
    p.add_argument("--min-area", type=int, default=2, help="min. spot size, pixels")
    p.add_argument("--min-pixels", type=int, default=4, help="min. bright pixels in a frame")
    p.add_argument("--max-fraction", type=float, default=0.02,
                   help="if more than this share of the frame changed, it is not a meteor (clouds, headlights)")
    p.add_argument("--min-frames", type=int, default=3, help="min. duration, frames (original test)")
    p.add_argument("--min-track", type=int, default=5,
                   help="min. frames of steady straight motion of one spot (steady-track test, "
                        "default 5 = 0.2 s at 25 fps)")
    p.add_argument("--strict", action="store_true",
                   help="save only events that pass the steady-track test (fewer false detections; "
                        "by default an event passing either test is saved)")
    p.add_argument("--max-step", type=float, default=60.0,
                   help="max. motion between frames, px at an analysis width of 960 (both tests; "
                        "60 px is about 125 degrees per second with the stock lens)")
    p.add_argument("--max-duration", type=float, default=4.0, help="max. duration, s")
    p.add_argument("--min-length", type=float, default=15.0,
                   help="min. track length, px (for an analysis width of 960)")
    p.add_argument("--min-speed", type=float, default=1.5,
                   help="min. speed, px/frame (for an analysis width of 960)")
    p.add_argument("--bg-alpha", type=float, default=0.02, help="how fast the background adapts")
    p.add_argument("--pre", type=float, default=1.5, help="seconds of clip before the meteor")
    p.add_argument("--post", type=float, default=1.0, help="seconds of clip after the meteor")
    p.add_argument("--station", default="",
                   help="station name written before the UTC time on the *_mark.jpg images, e.g. UA0005")
    p.add_argument("--no-day-pause", dest="day_pause", action="store_false",
                   help="analyse colour frames too (by default a colour picture means the camera "
                        "is in day mode and the detector waits for night; turn off for colour cameras)")
    p.add_argument("--no-osd-mask", dest="osd_mask", action="store_false",
                   help="also analyse the bottom-left corner (by default it is ignored, because the "
                        "camera draws the date and time there)")
    p.add_argument("-v", "--verbose", action="store_true", help="print why events were rejected")
    args = p.parse_args()

    for name in ("start", "stop"):
        t = getattr(args, name)
        if t:
            try:
                setattr(args, name, datetime.datetime.strptime(t, "%H:%M").strftime("%H:%M"))
            except ValueError:
                p.error("time must be in HH:MM format, e.g. 17:00")

    if args.preview:
        return run_preview(args)

    out_dir = os.path.abspath(args.out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)

    is_stream = "://" in args.source
    if is_stream:
        return run_stream(args, out_dir)
    return run_files(args, out_dir)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("Stopped.")
