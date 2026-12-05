# -*- coding: utf-8 -*-
"""
Saves pictures from the camera's stream at regular intervals, e.g. for a time-lapse.

Runs on the PC next to meteor_detect.py, with the same requirements (Python 3.8+,
numpy, OpenCV), and can run at the same time as the detector.

Examples:
  python snapshots.py                              # one picture a minute
  python snapshots.py --interval 300               # every 5 minutes
  python snapshots.py --only night --stack 25      # night only; each picture averages 25 frames
  python snapshots.py --start 17:00 --stop 07:00   # only within these hours
  python snapshots.py --keep-days 14               # delete folders older than 14 days

Pictures are saved as snapshots/YYYY-MM-DD/YYYYMMDD_HHMMSS.jpg (local time). The first
picture is taken straight away; after that, shots are aligned to the interval:
once a minute means on the minute (hh:mm:00).

For intervals under 30 s the stream stays open; for longer ones the script connects
for each picture, so the PC does not decode video in between.
"""

from __future__ import print_function

import argparse
import datetime
import math
import os
import shutil
import sys
import time

from meteor_detect import StreamReader, cv2, in_window, is_colour, log, np

KEEP_OPEN_BELOW = 30            # seconds: shorter intervals keep the stream open


class Camera(object):
    """Gets fresh frames from the stream, either keeping it open or connecting per shot."""

    def __init__(self, source, flip, keep_open):
        self.source = source
        self.flip = flip
        self.keep_open = keep_open
        self.reader = None

    def grab(self, n):
        """Returns a list of up to n consecutive fresh frames (empty if the stream is down)."""
        if self.reader is None or not self.reader.is_alive():
            self.reader = StreamReader(self.source, flip=self.flip)
            if not self.reader.opened():
                self.reader = None
                return []
            self.reader.start()
        else:
            with self.reader.cond:
                self.reader.queue.clear()       # drop frames that arrived since the last shot
        frames = []
        while len(frames) < n:
            item = self.reader.get(10)
            if item is None:
                break
            frames.append(item[1])
        if not self.keep_open or not frames:
            self.close()
        return frames

    def close(self):
        if self.reader is not None:
            self.reader.stop()
            self.reader = None


def combine(frames, mode):
    if len(frames) == 1:
        return frames[0]
    if mode == "max":
        out = frames[0].copy()
        for f in frames[1:]:
            np.maximum(out, f, out=out)
        return out
    acc = np.zeros(frames[0].shape, np.float32)
    for f in frames:
        acc += f
    return np.clip(acc / len(frames) + 0.5, 0, 255).astype(np.uint8)


def add_label(img, when):
    text = when.strftime("%Y-%m-%d %H:%M:%S")
    y = img.shape[0] - 12
    cv2.putText(img, text, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 3, cv2.LINE_AA)
    cv2.putText(img, text, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 1, cv2.LINE_AA)


def cleanup(out_dir, keep_days):
    """Deletes dated folders (YYYY-MM-DD) older than keep_days."""
    cutoff = (datetime.date.today() - datetime.timedelta(days=keep_days)).strftime("%Y-%m-%d")
    for name in sorted(os.listdir(out_dir)):
        path = os.path.join(out_dir, name)
        if len(name) == 10 and name[4] == "-" and name[7] == "-" and name < cutoff \
                and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
            log("Deleted old folder " + path)


def sleep_until(t):
    while True:
        left = t - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 1.0))


def main():
    p = argparse.ArgumentParser(description="Save pictures from the camera stream at regular intervals")
    p.add_argument("--source", default="rtsp://192.168.0.106/live/0", help="RTSP address")
    p.add_argument("--out", default="snapshots", help="folder for the pictures")
    p.add_argument("--interval", type=float, default=60.0,
                   help="seconds between pictures (default 60 = once a minute)")
    p.add_argument("--only", choices=["all", "day", "night"], default="all",
                   help="day: only colour pictures (camera in day mode), night: only black-and-white "
                        "pictures (meteor mode). Default: all")
    p.add_argument("--start", help="start of the time window, HH:MM (e.g. 17:00)")
    p.add_argument("--stop", help="end of the time window, HH:MM (e.g. 07:00)")
    p.add_argument("--stack", type=int, default=1,
                   help="combine this many consecutive frames into one picture (default 1). "
                        "25 = 1 second at 25 fps: much less noise at night")
    p.add_argument("--stack-mode", choices=["mean", "max"], default="mean",
                   help="mean: average (less noise), max: brightest value (keeps meteors and "
                        "satellites in the picture)")
    p.add_argument("--quality", type=int, default=92, help="JPEG quality 1..100 (default 92)")
    p.add_argument("--label", action="store_true", help="write the date and time on the picture")
    p.add_argument("--flip", action="store_true", help="rotate the picture 180° on the PC")
    p.add_argument("--keep-days", type=int, default=0,
                   help="delete folders older than this many days (default 0: keep everything)")
    args = p.parse_args()

    if args.interval < 1:
        p.error("--interval must be at least 1 second")
    if args.stack < 1:
        p.error("--stack must be at least 1")
    if not 1 <= args.quality <= 100:
        p.error("--quality must be between 1 and 100")
    for name in ("start", "stop"):
        t = getattr(args, name)
        if t:
            try:
                setattr(args, name, datetime.datetime.strptime(t, "%H:%M").strftime("%H:%M"))
            except ValueError:
                p.error("time must be in HH:MM format, e.g. 17:00")

    out_dir = os.path.abspath(args.out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    cam = Camera(args.source, args.flip, keep_open=args.interval < KEEP_OPEN_BELOW)
    log("Saving a picture every %g s from %s to %s. Ctrl+C to stop."
        % (args.interval, args.source, out_dir))

    saved = 0
    skipped_state = None        # why pictures are currently being skipped, to log it once
    last_cleanup = None
    next_t = time.time()                        # first picture straight away
    try:
        while True:
            sleep_until(next_t)
            slot = datetime.datetime.fromtimestamp(round(next_t))   # planned time, for the name
            next_t += args.interval
            if next_t < time.time() or next_t % args.interval:
                # after the first picture, or if we fell behind: continue on the interval grid
                next_t = (math.floor(time.time() / args.interval) + 1) * args.interval

            if args.keep_days > 0 and last_cleanup != datetime.date.today():
                cleanup(out_dir, args.keep_days)
                last_cleanup = datetime.date.today()

            if not in_window(args.start, args.stop):
                cam.close()
                if skipped_state != "window":
                    log("Outside the time window %s-%s, waiting..." % (args.start, args.stop))
                    skipped_state = "window"
                continue

            frames = cam.grab(args.stack)
            when = datetime.datetime.now()
            if not frames:
                if skipped_state != "stream":
                    log("No picture: the stream is not available. Retrying at each shot.")
                    skipped_state = "stream"
                continue

            mode = "day" if is_colour(frames[0]) else "night"
            if args.only != "all" and mode != args.only:
                cam.close()
                if skipped_state != mode:
                    log("Camera is in %s mode - skipping pictures until %s." % (mode, args.only))
                    skipped_state = mode
                continue
            if skipped_state is not None:
                log("Taking pictures again (camera in %s mode)." % mode)
                skipped_state = None

            img = combine(frames, args.stack_mode)
            if args.label:
                add_label(img, when)
            # named by the planned time (:00, :05, ...); the label shows the real capture time
            folder = os.path.join(out_dir, slot.strftime("%Y-%m-%d"))
            if not os.path.isdir(folder):
                os.makedirs(folder)
            path = os.path.join(folder, slot.strftime("%Y%m%d_%H%M%S") + ".jpg")
            cv2.imwrite(path, img, [cv2.IMWRITE_JPEG_QUALITY, args.quality])
            saved += 1
            if saved == 1 or saved % 60 == 0:
                log("Saved %d pictures, latest: %s" % (saved, path))
    except KeyboardInterrupt:
        cam.close()
        log("Stopped. Saved %d pictures in %s" % (saved, out_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
