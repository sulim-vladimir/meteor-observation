# -*- coding: utf-8 -*-
"""
Детектор метеорів для відеопотоку з Luckfox Pico (або будь-якої камери / відеофайлів).

Працює на комп'ютері (Windows 7+ / Linux), Python 3.8+.
Встановлення на Windows 7:
  pip install numpy==1.24.4 opencv-python==4.5.5.64

Приклади:
  python meteor_detect.py --preview                     # подивитися картинку, навести фокус
  python meteor_detect.py                               # стежити за небом (rtsp://192.168.0.106/live/0)
  python meteor_detect.py --start 17:00 --stop 07:00    # лише вночі
  python meteor_detect.py --source D:\\video            # перевірити записані файли (напр. з microSD)

Як працює: для кожного пікселя рахується фон і рівень шуму. Пікселі, що різко
стали яскравішими за фон, групуються в "подію". Подію визнано метеором, якщо
яскрава точка рухається по прямій, досить швидко і світиться від 3 кадрів
до кількох секунд (літаки й супутники довші та повільніші, мерехтіння зірок
не дає руху по прямій).

На кожен метеор зберігаються: *_stack.jpg (усі кадри події, складені за
максимумом), *_mark.jpg (те саме з позначеним треком), *.mp4 (кліп із запасом
до і після) і рядок у meteors.csv.
"""

from __future__ import print_function

import argparse
import collections
import csv
import datetime
import glob
import os
import sys
import threading
import time

# RTSP через TCP - менше зламаних кадрів, ніж через UDP
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")

try:
    import numpy as np
    import cv2
except ImportError:
    print("Потрібні numpy та OpenCV. Встановіть:\n"
          "  pip install numpy==1.24.4 opencv-python==4.5.5.64")
    sys.exit(1)


VIDEO_EXT = (".mp4", ".avi", ".mkv", ".mov", ".ts", ".flv", ".h264", ".h265")


def log(msg):
    print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


# --------------------------------------------------------------------------
# Джерела кадрів
# --------------------------------------------------------------------------

class StreamReader(threading.Thread):
    """Читає RTSP в окремому потоці, щоб не накопичувалась затримка."""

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
        self.cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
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


def iter_video_files(path):
    if os.path.isdir(path):
        files = []
        for ext in VIDEO_EXT:
            files += glob.glob(os.path.join(path, "**", "*" + ext), recursive=True)
            files += glob.glob(os.path.join(path, "**", "*" + ext.upper()), recursive=True)
        return sorted(set(files))
    return [path]


# --------------------------------------------------------------------------
# Детектор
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

        self.mask = None
        if args.mask:
            m = cv2.imread(args.mask, cv2.IMREAD_GRAYSCALE)
            if m is None:
                raise IOError("Не вдалося відкрити маску " + args.mask)
            m = cv2.resize(m, (self.pw, self.ph), interpolation=cv2.INTER_NEAREST)
            self.mask = (m > 127).astype(np.uint8)

        self.pre = int(args.pre * fps)
        self.post = int(args.post * fps)
        self.gap = max(2, int(round(0.2 * fps)))
        self.max_frames = max(5, int(args.max_duration * fps))
        self.warmup = int(3 * fps)
        self.history = collections.deque(
            maxlen=self.pre + self.max_frames + self.gap + self.post + 10)

        self.bg = None
        self.noise = None
        self.idx = 0
        self.active = None
        self.pending = []
        self.found = 0
        self.last_hits = None

    # ---- основний крок ----
    def process(self, ts, frame):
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
        disturbance = frac > self.a.max_fraction    # хмари, фари, спалах

        # оновлення фону і шуму: повільніше там, де щось яскраве
        alpha = self.a.bg_alpha * (5.0 if disturbance else 1.0)
        if clean is not None and not disturbance:
            amap = np.where(clean > 0, alpha * 0.1, alpha).astype(np.float32)
        else:
            amap = alpha
        self.bg += amap * diff
        self.noise += amap * (np.abs(diff) - self.noise)
        np.maximum(self.noise, 0.5, out=self.noise)

        if self.idx < self.warmup:
            self.idx += 1
            return

        active_frame = total >= self.a.min_pixels and not disturbance
        if active_frame:
            if self.active is None:
                self.active = {"start": self.idx, "last": self.idx, "pts": [],
                               "stack": np.zeros_like(f), "reject": False}
            ev = self.active
            ev["last"] = self.idx
            cx, cy = cents[best]
            ev["pts"].append((self.idx, float(cx), float(cy)))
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

        self.idx += 1

    def flush(self):
        """Кінець відео: зберегти те, що ще чекає."""
        if self.active is not None and not self.active["reject"]:
            res = self.evaluate(self.active)
            if res:
                self.active.update(res)
                self.pending.append(self.active)
        self.active = None
        for ev in self.pending:
            self.save(ev)
        self.pending = []

    # ---- перевірка, чи це метеор ----
    def evaluate(self, ev):
        pts = np.array(ev["pts"], dtype=np.float64)
        if len(pts) < self.a.min_frames:
            return None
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

        k = self.pw / 960.0                    # пороги задано для ширини аналізу 960
        ok = (length >= self.a.min_length * k and
              rms <= 2.5 + 0.08 * length and
              speed >= self.a.min_speed * k and
              corr >= 0.85)
        if not ok:
            if self.a.verbose:
                log("відкинуто: кадрів=%d довжина=%.0f швидкість=%.1f відхил=%.1f корел=%.2f"
                    % (len(pts), length, speed, rms, corr))
            return None
        i0, i1 = int(np.argmin(proj)), int(np.argmax(proj))
        if t[i0] > t[i1]:
            i0, i1 = i1, i0
        return {"length": length / self.scale, "speed": speed / self.scale * self.fps,
                "p0": xy[i0] / self.scale, "p1": xy[i1] / self.scale}

    # ---- збереження ----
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
        label = "%s UTC  %.2f s" % (dt.strftime("%Y-%m-%d %H:%M:%S"),
                                    (ev["last"] - ev["start"] + 1) / float(self.fps))
        cv2.putText(mark, label, (10, mark.shape[0] - 12), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (0, 255, 255), 1, cv2.LINE_AA)
        cv2.imwrite(path + "_mark.jpg", mark, [cv2.IMWRITE_JPEG_QUALITY, 90])

        clip = write_clip(path, frames, self.fps)

        duration = (ev["last"] - ev["start"] + 1) / float(self.fps)
        csv_path = os.path.join(self.out_dir, "meteors.csv")
        new = not os.path.exists(csv_path)
        with open(csv_path, "a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(["utc_time", "local_time", "duration_s", "frames", "length_px",
                            "speed_px_s", "x0", "y0", "x1", "y1", "image", "clip", "source"])
            w.writerow([dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                        datetime.datetime.fromtimestamp(ts0).strftime("%Y-%m-%d %H:%M:%S"),
                        "%.2f" % duration, len(core), "%.0f" % ev["length"],
                        "%.0f" % ev["speed"], p0[0], p0[1], p1[0], p1[1],
                        os.path.basename(path + "_stack.jpg"),
                        os.path.basename(clip) if clip else "", self.source_name])
        self.found += 1
        log("МЕТЕОР #%d: %s UTC, %.2f с, довжина %.0f px -> %s_stack.jpg"
            % (self.found, dt.strftime("%H:%M:%S"), duration, ev["length"], base))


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
# Режими роботи
# --------------------------------------------------------------------------

def in_window(start, stop):
    if not start or not stop:
        return True
    now = datetime.datetime.now().strftime("%H:%M")
    if start <= stop:
        return start <= now < stop
    return now >= start or now < stop       # через північ


def sharpness(gray):
    h, w = gray.shape[:2]
    crop = gray[h // 3: 2 * h // 3, w // 3: 2 * w // 3]
    return cv2.Laplacian(crop, cv2.CV_64F).var()


def run_preview(args):
    log("Підключаюся до " + args.source)
    # черга на 2 кадри: показуємо найсвіжіший, зайве відкидаємо (повільний ПК не ламає потік)
    reader = StreamReader(args.source, queue_size=2, flip=args.flip)
    if not reader.opened():
        log("Не вдалося відкрити потік. Перевірте IP і що rkipc працює на платі.")
        return 1
    codec = int(reader.cap.get(cv2.CAP_PROP_FOURCC) or 0)
    codec_s = "".join(chr((codec >> (8 * i)) & 0xFF) for i in range(4)).strip() if codec else "?"
    reader.start()
    zoom = False
    shown = 0
    t_start = time.time()
    log("Кодек: %s. Клавіші: z - збільшити центр 1:1 (для фокусу), s - знімок, q - вихід" % codec_s)
    while True:
        item = reader.get(5)
        if item is None:
            if reader.failed or not reader.is_alive():
                log("Потік обірвався.")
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
        # OpenCV пише на кадрі лише латиницею
        txt = "%dx%d %s  view %.0f fps  brightness %.0f  sharpness %.0f" % (
            w, h, codec_s, fps_view, gray.mean(), sharpness(gray))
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
            log("Знімок: " + name)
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
        log("Відеофайлів не знайдено: " + args.source)
        return 1
    total = 0
    for path in files:
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            log("Пропускаю (не відкривається): " + path)
            continue
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps > 120:
            fps = args.fps
        nframes = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        t0 = os.path.getmtime(path) - (nframes / fps if nframes else 0)
        ok, frame = cap.read()
        if not ok:
            continue
        log("Файл: %s (%.0f кадр/с, %d кадрів)" % (path, fps, nframes))
        det = MeteorDetector(args, fps, frame.shape, out_dir, os.path.basename(path))
        i = 0
        while ok:
            if args.flip:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            det.process(t0 + i / fps, frame)
            if args.show and not show_debug(det, frame):
                return 0
            ok, frame = cap.read()
            i += 1
        det.flush()
        cap.release()
        total += det.found
    log("Готово. Знайдено метеорів: %d. Результати: %s" % (total, out_dir))
    return 0


def run_stream(args, out_dir):
    det = None
    last_report = time.time()
    found_before = 0
    while True:
        if not in_window(args.start, args.stop):
            if det is not None:
                det.flush()
                found_before += det.found
                det = None
                log("Поза нічним вікном %s-%s, чекаю..." % (args.start, args.stop))
            time.sleep(30)
            continue

        log("Підключаюся до " + args.source)
        reader = StreamReader(args.source, flip=args.flip)
        if not reader.opened():
            log("Не вдалося відкрити потік, повтор через 10 с.")
            time.sleep(10)
            continue
        fps = reader.fps if 1 <= reader.fps <= 60 else args.fps
        reader.start()
        first = reader.get(10)
        if first is None:
            log("Немає кадрів, перепідключаюся.")
            reader.stop()
            time.sleep(5)
            continue
        if det is None:
            det = MeteorDetector(args, fps, first[1].shape, out_dir, args.source)
            log("Працюю: %dx%d, %.0f кадр/с, аналіз у %dx%d. Ctrl+C - зупинити."
                % (first[1].shape[1], first[1].shape[0], fps, det.pw, det.ph))
        det.process(*first)
        try:
            while in_window(args.start, args.stop):
                item = reader.get(5)
                if item is None:
                    if reader.failed or not reader.is_alive():
                        log("Потік обірвався, перепідключаюся...")
                        break
                    continue
                det.process(*item)
                if args.show and not show_debug(det, item[1]):
                    raise KeyboardInterrupt
                if time.time() - last_report > 600:
                    last_report = time.time()
                    msg = "Працюю. Знайдено за сеанс: %d" % (found_before + det.found)
                    if reader.dropped:
                        msg += ("; пропущено кадрів: %d (комп'ютер не встигає - спробуйте "
                                "--proc-width 640 або потік /live/1)" % reader.dropped)
                    log(msg)
        except KeyboardInterrupt:
            reader.stop()
            det.flush()
            log("Зупинено. Знайдено метеорів: %d. Результати: %s"
                % (found_before + det.found, out_dir))
            return 0
        reader.stop()
        time.sleep(3)


def main():
    p = argparse.ArgumentParser(description="Детектор метеорів для Luckfox Pico / RTSP / відеофайлів")
    p.add_argument("--source", default="rtsp://192.168.0.106/live/0",
                   help="RTSP-адреса, відеофайл або папка з відео")
    p.add_argument("--out", default="meteors", help="папка для результатів")
    p.add_argument("--preview", action="store_true", help="лише показати картинку (фокусування)")
    p.add_argument("--show", action="store_true", help="показувати вікно з виявленими пікселями")
    p.add_argument("--flip", action="store_true", help="перевернути кадр на 180° (камера встановлена догори дриґом)")
    p.add_argument("--start", help="початок спостереження, ГГ:ХХ (напр. 17:00)")
    p.add_argument("--stop", help="кінець спостереження, ГГ:ХХ (напр. 07:00)")
    p.add_argument("--mask", help="ч/б PNG: біле - аналізувати, чорне - ігнорувати (дерева, ліхтарі)")
    p.add_argument("--fps", type=float, default=25.0, help="кадр/с, якщо джерело не повідомляє")
    p.add_argument("--proc-width", type=int, default=960, help="ширина кадру для аналізу")
    p.add_argument("--sigma", type=float, default=5.0,
                   help="поріг у одиницях шуму (менше - чутливіше, більше хибних)")
    p.add_argument("--min-bright", type=float, default=10.0,
                   help="мінімальне перевищення фону, рівні яскравості 0..255")
    p.add_argument("--min-area", type=int, default=2, help="мін. розмір плями, пікселів")
    p.add_argument("--min-pixels", type=int, default=4, help="мін. яскравих пікселів у кадрі")
    p.add_argument("--max-fraction", type=float, default=0.02,
                   help="якщо змінилось більше цієї частки кадру - це не метеор (хмари, фари)")
    p.add_argument("--min-frames", type=int, default=3, help="мін. тривалість, кадрів")
    p.add_argument("--max-duration", type=float, default=4.0, help="макс. тривалість, с")
    p.add_argument("--min-length", type=float, default=15.0,
                   help="мін. довжина треку, px (для ширини аналізу 960)")
    p.add_argument("--min-speed", type=float, default=1.5,
                   help="мін. швидкість, px/кадр (для ширини аналізу 960)")
    p.add_argument("--bg-alpha", type=float, default=0.02, help="швидкість оновлення фону")
    p.add_argument("--pre", type=float, default=1.5, help="секунд кліпу до метеора")
    p.add_argument("--post", type=float, default=1.0, help="секунд кліпу після метеора")
    p.add_argument("-v", "--verbose", action="store_true", help="писати, чому події відкинуто")
    args = p.parse_args()

    for name in ("start", "stop"):
        t = getattr(args, name)
        if t:
            try:
                setattr(args, name, datetime.datetime.strptime(t, "%H:%M").strftime("%H:%M"))
            except ValueError:
                p.error("час має бути у форматі ГГ:ХХ, напр. 17:00")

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
        log("Зупинено.")
