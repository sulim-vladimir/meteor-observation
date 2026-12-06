# -*- coding: utf-8 -*-
"""
A small web page for browsing the detections that meteor_detect.py saves.

  python web_server.py                    # http://<this computer>:8642
  python web_server.py --port 8000 --readonly

Detections are grouped by night (the evening's date) and shown newest first. Each
one has a page with the clip, the combined picture and the data; you can mark it
as a meteor or not and delete the false ones. Keys on that page: M meteor, F not
a meteor, U clear, Del delete, arrows previous/next.

Deleting moves the files to <folder>/trash/, so a mistake can be undone by moving
them back. Marks are kept in <folder>/labels.json; converted videos and thumbnails
in <folder>/.web/ (safe to delete, they are made again).

Clips are saved as MPEG-4 part 2, which browsers do not play, so the server
converts each one to H.264 with ffmpeg the first time it is opened.

Each clip also gets a "steady track" score: the most frames in a row in which one
spot moves smoothly in a straight line. A meteor scores high (the 2026-12-05
meteor: 24 frames); flickering windows and noise score 0-3.

Requirements: Python 3.8+, OpenCV and numpy (as for meteor_detect.py), ffmpeg.
The server has no passwords: anyone on your network can open it, and without
--readonly they can mark and delete detections. Do not expose it to the internet.
"""

from __future__ import print_function

import argparse
import csv
import datetime
import html
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_RE = re.compile(r"^meteor_(\d{8})_(\d{6})_(\d{3})Z$")
FILE_RE = re.compile(r"^(meteor_\d{8}_\d{6}_\d{3}Z)(_mark\.jpg|_stack\.jpg|\.mp4|\.avi)$")
LABELS = {"meteor": "Meteor", "false": "Not a meteor"}
LIKELY = 8                      # steady-track frames from which a clip is shown as "likely"
THUMB_W = 384

ARGS = None
LOCK = threading.Lock()         # labels.json, scores.json, trash moves
CONVERT_LOCK = threading.Lock()
LIVE = {"t": 0.0, "jpg": None, "lock": threading.Lock()}
VIDEO_FPS = 5                   # frames per second sent to the browser in the live video
VIDEO_WIDTH = 960


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

def web_dir():
    d = os.path.join(ARGS.dir, ".web")
    if not os.path.isdir(d):
        os.makedirs(d)
    return d


def load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def labels_path():
    return os.path.join(ARGS.dir, "labels.json")


def scores_path():
    return os.path.join(web_dir(), "scores.json")


def read_csv():
    rows = {}
    path = os.path.join(ARGS.dir, "meteors.csv")
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                base = (r.get("image") or "").replace("_stack.jpg", "")
                if base:
                    rows[base] = r
    except OSError:
        pass
    return rows


def detections():
    """All detections in the folder, newest first."""
    names = os.listdir(ARGS.dir) if os.path.isdir(ARGS.dir) else []
    files = {}
    for n in names:
        m = FILE_RE.match(n)
        if m:
            files.setdefault(m.group(1), set()).add(m.group(2))
    rows = read_csv()
    labels = load_json(labels_path())
    scores = load_json(scores_path())
    out = []
    for base, kinds in files.items():
        m = BASE_RE.match(base)
        utc = datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(
            microsecond=int(m.group(3)) * 1000, tzinfo=datetime.timezone.utc)
        local = utc.astimezone()
        r = rows.get(base, {})
        clip = next((base + k for k in (".mp4", ".avi") if k in kinds), None)
        out.append({
            "base": base, "utc": utc, "local": local,
            "night": (local - datetime.timedelta(hours=12)).strftime("%Y-%m-%d"),
            "duration": r.get("duration_s", ""), "frames": r.get("frames", ""),
            "length": r.get("length_px", ""), "speed": r.get("speed_px_s", ""),
            "start": (r.get("x0"), r.get("y0")), "end": (r.get("x1"), r.get("y1")),
            "image": next((base + k for k in ("_mark.jpg", "_stack.jpg") if k in kinds), None),
            "stack": base + "_stack.jpg" if "_stack.jpg" in kinds else None,
            "mark": base + "_mark.jpg" if "_mark.jpg" in kinds else None,
            "clip": clip, "label": labels.get(base), "score": scores.get(base),
        })
    out.sort(key=lambda d: d["utc"], reverse=True)
    return out


def select(items, night, show):
    sel = [d for d in items if d["night"] == night] if night != "all" else list(items)
    if show == "todo":
        sel = [d for d in sel if not d["label"]]
    elif show == "likely":
        sel = [d for d in sel if (d["score"] or 0) >= LIKELY]
    elif show in LABELS:
        sel = [d for d in sel if d["label"] == show]
    return sel


def delete(base):
    trash = os.path.join(ARGS.dir, "trash")
    with LOCK:
        if not os.path.isdir(trash):
            os.makedirs(trash)
        for n in os.listdir(ARGS.dir):
            m = FILE_RE.match(n)
            if m and m.group(1) == base:
                shutil.move(os.path.join(ARGS.dir, n), os.path.join(trash, n))
        labels = load_json(labels_path())
        if labels.pop(base, None) is not None:
            save_json(labels_path(), labels)
    for n in (base + ".mp4", base + "_thumb.jpg", base + "_preview.jpg"):
        p = os.path.join(web_dir(), n)
        if os.path.exists(p):
            os.remove(p)


def set_label(base, label):
    with LOCK:
        labels = load_json(labels_path())
        if label in LABELS:
            labels[base] = label
        else:
            labels.pop(base, None)
        save_json(labels_path(), labels)


# --------------------------------------------------------------------------
# Thumbnails, video conversion, live picture
# --------------------------------------------------------------------------

def preview(base, clip):
    """A picture made from the clip (all frames combined by maximum), for detections whose
    pictures are missing."""
    import cv2
    import numpy as np
    src = os.path.join(ARGS.dir, clip)
    out = os.path.join(web_dir(), base + "_preview.jpg")
    if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(src):
        cap = cv2.VideoCapture(src)
        stack = None
        while True:
            ok, f = cap.read()
            if not ok:
                break
            stack = f if stack is None else np.maximum(stack, f)
        cap.release()
        if stack is None:
            return None
        cv2.imwrite(out, stack, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return out


def thumbnail(name):
    import cv2
    base = FILE_RE.match(name).group(1)
    out = os.path.join(web_dir(), base + "_thumb.jpg")
    src = os.path.join(ARGS.dir, name)
    if name.endswith((".mp4", ".avi")):
        src = preview(base, name)
        if src is None:
            return None
    if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(src):
        img = cv2.imread(src)
        if img is None:
            return None
        h, w = img.shape[:2]
        img = cv2.resize(img, (THUMB_W, int(h * THUMB_W / w)), interpolation=cv2.INTER_AREA)
        cv2.imwrite(out, img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return out


def browser_video(clip):
    """Path of an H.264 copy of the clip (made on first use), or the original."""
    src = os.path.join(ARGS.dir, clip)
    out = os.path.join(web_dir(), os.path.splitext(clip)[0] + ".mp4")
    with CONVERT_LOCK:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
            return out
        if not shutil.which("ffmpeg"):
            return src
        tmp = out + ".part.mp4"
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-c:v", "libx264",
                            "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                            "-movflags", "+faststart", tmp],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if r.returncode != 0:
            print("ffmpeg failed for %s: %s" % (clip, r.stderr.decode(errors="replace")[-300:]))
            return src
        os.replace(tmp, out)
        return out


def live_jpeg():
    """One fresh picture from the camera, at most every 10 s."""
    with LIVE["lock"]:
        if LIVE["jpg"] is not None and time.time() - LIVE["t"] < 10:
            return LIVE["jpg"]
        import cv2
        cap = cv2.VideoCapture(ARGS.source)
        frame = None
        t0 = time.time()
        # FFmpeg first hands over a few seconds of buffered video: read through it
        while time.time() - t0 < 3.0:
            ok, f = cap.read()
            if not ok:
                break
            frame = f
        cap.release()
        if frame is None:
            return None
        LIVE["jpg"] = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()
        LIVE["t"] = time.time()
        return LIVE["jpg"]


class LiveVideo(object):
    """Turns the camera's RTSP stream into JPEG frames for the browser (MJPEG). Runs only
    while at least one browser is watching, so it costs nothing otherwise."""

    def __init__(self):
        self.cond = threading.Condition()
        self.jpg, self.seq, self.clients = None, 0, 0
        self.thread = None

    def frames(self):
        """Yields new JPEG frames for one viewer."""
        with self.cond:
            self.clients += 1
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()
        try:
            with self.cond:
                seen = self.seq if self.jpg is None else self.seq - 1   # show the latest frame at once
            while True:
                with self.cond:
                    if not self.cond.wait_for(lambda: self.seq != seen and self.jpg is not None, timeout=15):
                        return                  # the camera stopped sending
                    seen, jpg = self.seq, self.jpg
                yield jpg
        finally:
            with self.cond:
                self.clients -= 1

    def run(self):
        import cv2
        cap = cv2.VideoCapture(ARGS.source)
        last = 0.0
        try:
            while True:
                with self.cond:
                    if self.clients <= 0:
                        return
                ok, frame = cap.read()      # read every frame, so no delay builds up
                if not ok:
                    time.sleep(1)
                    cap.release()
                    cap = cv2.VideoCapture(ARGS.source)
                    continue
                if time.time() - last < 1.0 / VIDEO_FPS:
                    continue
                last = time.time()
                h, w = frame.shape[:2]
                if w > VIDEO_WIDTH:
                    frame = cv2.resize(frame, (VIDEO_WIDTH, int(h * VIDEO_WIDTH / w)),
                                       interpolation=cv2.INTER_AREA)
                jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()
                with self.cond:
                    self.jpg, self.seq = jpg, self.seq + 1
                    self.cond.notify_all()
        finally:
            cap.release()


VIDEO = LiveVideo()


# --------------------------------------------------------------------------
# Steady-track score
# --------------------------------------------------------------------------

def steady_track(path):
    """Most consecutive frames in which one spot moves smoothly in a straight line."""
    import cv2
    import numpy as np
    cap = cv2.VideoCapture(path)
    frames = []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        frames.append(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32))
    cap.release()
    if len(frames) < 30:
        return 0
    a = np.array(frames)
    bg = np.median(a[:25], 0)
    noise = np.median(np.abs(a[:25] - bg), 0) * 1.5 + 2
    thr = np.maximum(6 * noise, 12)
    bottom = int(a.shape[1] * 0.89)                  # the camera's text overlay
    pts = []
    for i in range(1, len(a)):
        d = cv2.GaussianBlur(a[i] - a[i - 1], (0, 0), 1.2)     # new light since the last frame
        d[bottom:, :] = 0
        n, _, st, c = cv2.connectedComponentsWithStats((d > thr).astype(np.uint8))
        pts.append([tuple(c[k]) for k in range(1, n) if 2 <= st[k, 4] <= 400])
    best = 0
    for i0, start in enumerate(pts):
        for p in start:
            chain, step, i = [p], None, i0
            while i + 1 < len(pts):
                last = chain[-1]
                cand = [q for q in pts[i + 1] if 3 <= np.hypot(q[0] - last[0], q[1] - last[1]) <= 45]
                if step is not None:
                    cand = [q for q in cand if np.dot(np.subtract(q, last), step) /
                            (np.linalg.norm(np.subtract(q, last)) * np.linalg.norm(step) + 1e-9) > 0.9]
                if not cand:
                    break
                q = min(cand, key=lambda q: np.hypot(q[0] - last[0], q[1] - last[1]))
                step = np.subtract(q, last)
                chain.append(q)
                i += 1
            best = max(best, len(chain) if len(chain) > 1 else 0)
    return best


def score_worker():
    while True:
        try:
            scores = load_json(scores_path())
            todo = [d for d in detections() if d["clip"] and d["base"] not in scores]
            for d in todo:
                s = steady_track(os.path.join(ARGS.dir, d["clip"]))
                with LOCK:
                    scores = load_json(scores_path())
                    scores[d["base"]] = int(s)
                    save_json(scores_path(), scores)
        except Exception as e:          # keep the page running whatever happens here
            print("Scoring error: %s" % e)
        time.sleep(30)


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

CSS = """
body{background:#181d25;color:#d6dbe1;font:15px/1.4 system-ui,sans-serif;margin:0}
a{color:#7fb4ff;text-decoration:none} a:hover{text-decoration:underline}
header{padding:12px 18px;background:#212731;border-bottom:1px solid #3b434e;display:flex;
 flex-wrap:wrap;gap:8px 18px;align-items:baseline}
header h1{font-size:18px;margin:0;font-weight:600} header .sub{color:#8b949e}
nav{padding:10px 18px;display:flex;flex-wrap:wrap;gap:6px}
nav a{padding:3px 10px;border:1px solid #3b434e;border-radius:14px;color:#c9d1d9}
nav a.on{background:#1f6feb;border-color:#1f6feb;color:#fff}
nav a.on .muted{color:#e6efff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px;padding:6px 18px 30px}
.card{background:#212731;border:1px solid #3b434e;border-radius:8px;overflow:hidden;color:inherit}
.card:hover{border-color:#58a6ff;text-decoration:none}
.card img{width:100%;display:block;aspect-ratio:16/9;object-fit:cover;background:#000}
.card .t{padding:6px 9px;display:flex;justify-content:space-between;gap:6px;font-size:13px}
.muted{color:#8b949e}
.b{display:inline-block;padding:0 7px;border-radius:9px;font-size:12px;background:#3b434e}
.b.meteor{background:#238636;color:#fff} .b.false{background:#6e3630;color:#fff}
.b.likely{background:#9e6a03;color:#fff}
.wrap{padding:12px 18px;max-width:1300px}
video,.big{width:100%;max-width:1280px;aspect-ratio:16/9;background:#000;border-radius:6px;display:block}
table{border-collapse:collapse;margin:10px 0} td{padding:2px 14px 2px 0;vertical-align:top}
button,a.btn{font:inherit;padding:6px 14px;border-radius:6px;border:1px solid #3b434e;background:#2b323c;
 color:#d6dbe1;cursor:pointer;margin:4px 6px 4px 0;display:inline-block;text-decoration:none;line-height:1.4}
button:hover,a.btn:hover{border-color:#8b949e;text-decoration:none}
a.btn.off{opacity:.35;pointer-events:none}
header a.btn{margin:0 0 0 auto;padding:4px 12px}
button.meteor{background:#238636;border-color:#238636;color:#fff}
button.false{background:#6e3630;border-color:#6e3630;color:#fff}
.bar{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;margin:10px 0}
.empty{padding:30px 18px;color:#8b949e}
h2{font-size:16px;margin:22px 0 8px;font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px}
.tile{background:#212731;border:1px solid #3b434e;border-radius:8px;padding:8px 12px}
.tile .k{color:#8b949e;font-size:13px} .tile .v{font-size:18px;margin-top:2px}
figure.chart{margin:10px 0 16px;background:#212731;border:1px solid #3b434e;border-radius:8px;padding:10px 12px}
figure.chart figcaption{margin-bottom:6px}
.plot{position:relative} .plot svg{width:100%;height:auto;display:block}
.tip{position:absolute;background:#181d25;border:1px solid #3b434e;border-radius:6px;padding:3px 8px;
 font-size:13px;white-space:nowrap;pointer-events:none}
table.tune td,table.tune th{padding:4px 14px 4px 0;text-align:left;font-weight:normal}
table.tune th{color:#8b949e} .small{font-size:12px}
input[type=number]{width:80px;font:inherit;padding:4px 6px;border-radius:6px;border:1px solid #3b434e;
 background:#181d25;color:#d6dbe1}
button:disabled{opacity:.5;cursor:wait}
pre{background:#212731;border:1px solid #3b434e;border-radius:8px;padding:10px;overflow-x:auto;font-size:13px}
"""

JS = """
async function post(url, data){
  const r = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  if(!r.ok){alert('Failed: '+await r.text()); return false} return true}
async function label(base,l,next){ if(await post('/api/label',{base:base,label:l})) location.href = next || location.href }
async function del(base,next){ if(await post('/api/delete',{base:base})) location.href = next }
async function delNight(night){
  if(!confirm('Move all detections marked "Not a meteor" from this night to the trash?')) return;
  if(await post('/api/delete_false',{night:night})) location.reload() }
"""


def page(title, body, script=""):
    return ("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title><style>%s</style></head><body>%s<script>%s%s</script></body></html>"
            % (html.escape(title), CSS, body, JS, script))


def badges(d):
    out = []
    if d["label"]:
        out.append("<span class='b %s'>%s</span>" % (d["label"], LABELS[d["label"]]))
    if d["score"] is not None:
        cls = " likely" if d["score"] >= LIKELY else ""
        out.append("<span class='b%s' title='steady track: frames in a row of smooth "
                   "straight motion'>track %d</span>" % (cls, d["score"]))
    return " ".join(out)


def qs(**kw):
    return "?" + urllib.parse.urlencode({k: v for k, v in kw.items() if v})


def index_page(params):
    items = detections()
    nights = []
    for d in items:
        if not nights or nights[-1][0] != d["night"]:
            nights.append([d["night"], 0, 0])
        nights[-1][1] += 1
        nights[-1][2] += d["label"] == "meteor"
    night = params.get("night", nights[0][0] if nights else "all")
    show = params.get("show", "all")
    sel = select(items, night, show)

    last = items[0]["local"].strftime("%Y-%m-%d %H:%M") if items else "none yet"
    head = ("<header><h1>Meteor detections</h1><span class='sub'>%d in total, latest %s</span>"
            "<a class='btn' href='/live'>Live view</a><a class='btn' href='/mask'>Mask</a></header>"
            % (len(items), last))
    nav = ["<a class='%s' href='/%s'>%s <span class='muted'>%d%s</span></a>"
           % ("on" if n == night else "", qs(night=n, show=show if show != "all" else ""),
              n, c, (", %d meteor%s" % (m, "s" if m != 1 else "")) if m else "")
           for n, c, m in nights[:14]]
    nav.append("<a class='%s' href='/%s'>all nights</a>" % ("on" if night == "all" else "",
                                                           qs(night="all", show=show)))
    filters = [("all", "All"), ("todo", "Not reviewed"), ("likely", "Likely meteors"),
               ("meteor", "Meteors"), ("false", "Not meteors")]
    nav2 = ["<a class='%s' href='/%s'>%s</a>" % ("on" if k == show else "", qs(night=night, show=k), v)
            for k, v in filters]
    if not ARGS.readonly and night != "all" and any(d["label"] == "false" for d in items if d["night"] == night):
        nav2.append("<button class='false' style='margin:0 0 0 auto;padding:3px 12px' "
                    "onclick=\"delNight('%s')\">Delete all 'not a meteor'</button>" % night)

    cards = []
    for d in sel:
        cards.append(
            "<a class='card' href='/d/%s%s'><img loading='lazy' src='/thumb/%s' alt=''>"
            "<div class='t'><span>%s <span class='muted'>%s UTC</span></span><span>%s</span></div>"
            "<div class='t muted'><span>%s s, %s frames</span><span>%s</span></div></a>"
            % (d["base"], qs(night=night, show=show), d["image"] or d["clip"], d["local"].strftime("%H:%M:%S"),
               d["utc"].strftime("%H:%M:%S"), d["local"].strftime("%d %b") if night == "all" else "",
               d["duration"] or "?", d["frames"] or "?", badges(d)))
    grid = ("<div class='grid'>%s</div>" % "".join(cards)) if cards else \
        "<div class='empty'>No detections here.</div>"
    return page("Meteor detections", head + "<nav>%s</nav><nav>%s</nav>" % ("".join(nav), "".join(nav2)) + grid)


def detail_page(base, params):
    items = detections()
    night, show = params.get("night", "all"), params.get("show", "all")
    sel = select(items, night, show)
    idx = next((i for i, d in enumerate(sel) if d["base"] == base), None)
    if idx is None:
        sel = items
        idx = next((i for i, d in enumerate(sel) if d["base"] == base), None)
        if idx is None:
            return None
    d = sel[idx]
    q = qs(night=night, show=show)
    newer = "/d/%s%s" % (sel[idx - 1]["base"], q) if idx > 0 else ""
    older = "/d/%s%s" % (sel[idx + 1]["base"], q) if idx + 1 < len(sel) else ""
    back = "/" + q
    after = older or newer or back        # where to go after marking or deleting

    poster = (" poster='/file/%s'" % d["stack"]) if d["stack"] else ""
    video = ("<video src='/video/%s'%s controls autoplay loop muted playsinline></video>" % (d["base"], poster)
             if d["clip"] else "<p class='muted'>No clip saved.</p>")
    pics = " ".join("<a class='btn' href='/file/%s' target='_blank'>%s</a>" % (n, t)
                    for n, t in ((d["mark"], "Marked picture"), (d["stack"], "Combined picture"),
                                 (d["clip"], "Original clip")) if n)
    rows = [("Time", "%s local, %s UTC" % (d["local"].strftime("%Y-%m-%d %H:%M:%S"),
                                           d["utc"].strftime("%H:%M:%S.%f")[:-3])),
            ("Duration", "%s s (%s frames)" % (d["duration"] or "?", d["frames"] or "?")),
            ("Track", "%s px, %s px/s, from (%s, %s) to (%s, %s)" % ((d["length"] or "?", d["speed"] or "?")
                                                                     + d["start"] + d["end"])),
            ("Steady track", "%s frames%s" % (d["score"] if d["score"] is not None else "not scored yet",
                                             " (likely a real object)" if (d["score"] or 0) >= LIKELY else "")),
            ("Mark", LABELS.get(d["label"], "not reviewed"))]
    table = "<table>%s</table>" % "".join("<tr><td class='muted'>%s</td><td>%s</td></tr>"
                                          % (k, html.escape(str(v))) for k, v in rows)
    actions = ""
    if not ARGS.readonly:
        actions = ("<div class='bar'><button class='meteor' onclick=\"label('{b}','meteor','{a}')\">Meteor (M)</button>"
                   "<button class='false' onclick=\"label('{b}','false','{a}')\">Not a meteor (F)</button>"
                   "<button onclick=\"label('{b}','')\">Clear mark (U)</button>"
                   "<button onclick=\"del('{b}','{a}')\">Delete (Del)</button></div>").format(b=d["base"], a=after)
    navbar = ("<div class='bar'><a class='btn' href='%s'>&larr; Back to the list</a>"
              "<a class='btn%s' href='%s'>&lsaquo; Newer (&larr;)</a><a class='btn%s' href='%s'>Older (&rarr;) &rsaquo;</a>"
              "<span class='muted'>%d of %d</span></div>"
              % (back, "" if newer else " off", newer or "#", "" if older else " off", older or "#",
                 idx + 1, len(sel)))
    body = ("<header><h1>%s</h1><span class='sub'>%s</span></header><div class='wrap'>%s%s%s"
            "<div class='bar'>%s</div><img class='big' src='%s' alt=''>%s</div>"
            % (d["local"].strftime("%Y-%m-%d %H:%M:%S"), badges(d), navbar, video, actions,
               pics + ("" if d["image"] else
                       " <span class='muted'>(pictures missing: the one below is made from the clip)</span>"),
               "/file/" + d["image"] if d["image"] else "/preview/" + d["base"], table))
    keys = """
document.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT') return;
  const go = u => { if (u) location.href = u };
  if (e.key === 'ArrowLeft') go('%s');
  else if (e.key === 'ArrowRight') go('%s');
  else if (%s) {
    if (e.key === 'm' || e.key === 'M') label('%s','meteor','%s');
    else if (e.key === 'f' || e.key === 'F') label('%s','false','%s');
    else if (e.key === 'u' || e.key === 'U') label('%s','');
    else if (e.key === 'Delete') del('%s','%s');
  }
});""" % (newer, older, "false" if ARGS.readonly else "true", d["base"], after, d["base"], after,
          d["base"], d["base"], after)
    return page(d["local"].strftime("Detection %H:%M:%S"), body, keys)



# --------------------------------------------------------------------------
# Camera status (read over SSH, like luckfox_meteor_setup.py) and its history
# --------------------------------------------------------------------------

CAMERA = {"lock": threading.Lock(), "status": None, "t": 0.0, "error": None}
SENSOR_ROWS = 1296              # SC3336 sensor height; exposure is set in sensor lines
HISTORY_DAYS = 14

STATUS_CMD = r"""
echo @@time; date -u '+%Y-%m-%d %H:%M:%S'
echo @@uptime; cut -d' ' -f1 /proc/uptime
echo @@mode; cat /tmp/meteorcam.mode 2>/dev/null
echo @@synced; [ -f /tmp/meteorcam.timeok ] && echo yes || echo no
echo @@rkipc; pidof rkipc
echo @@sensor
for d in /dev/v4l-subdev*; do
    v4l2-ctl -d "$d" --get-ctrl exposure,analogue_gain,vertical_blanking 2>/dev/null && break
done
echo @@location; cat /oem/meteorcam/location 2>/dev/null
echo @@next; awk -v now="$(date +%s)" '$1 > now { print; n++ } n == 4 { exit }' /oem/meteorcam/schedule.txt 2>/dev/null
echo @@log; tail -n 15 /tmp/meteorcam.log 2>/dev/null
echo @@mem; free | awk 'NR == 2 { print $4 }'
echo @@tuning
for f in night day; do
    printf '%s ' "$f"
    awk -F= '/^\[isp\.0\.adjustment\]/ { s = 1; next } /^\[isp\.0\.enhancement\]/ { s = 2; next } /^\[/ { s = 0 }
             { gsub(/ /, "", $1); gsub(/ /, "", $2) }
             s == 1 && $1 == "sharpness" { a = $2 } s == 2 && $1 == "spatial_denoise_level" { b = $2 }
             s == 2 && $1 == "temporal_denoise_level" { c = $2 } END { print a, b, c }' "/oem/meteorcam/$f.ini" 2>/dev/null
done
echo @@ini; cat /userdata/rkipc.ini
"""


def parse_ini(lines):
    out, sec = {}, None
    for line in lines:
        line = line.split(";", 1)[0].strip() if not line.lstrip().startswith(("0 =", "1 =")) else ""
        if line.startswith("[") and line.endswith("]"):
            sec = out.setdefault(line[1:-1], {})
        elif sec is not None and "=" in line:
            k, v = line.split("=", 1)
            sec[k.strip()] = v.strip()
    return out


def read_camera():
    import paramiko
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(ARGS.board, username=ARGS.board_user, password=ARGS.board_password, timeout=8,
              banner_timeout=8, auth_timeout=8, look_for_keys=False, allow_agent=False)
    try:
        _, o, _ = c.exec_command(STATUS_CMD, timeout=20)
        out = o.read().decode("utf-8", errors="replace")
    finally:
        c.close()
    parts, key = {}, None
    for line in out.splitlines():
        if line.startswith("@@"):
            key = line[2:].strip()
            parts[key] = []
        elif key:
            parts[key].append(line)
    one = lambda k: (parts.get(k) or [""])[0].strip()
    sensor = {}
    for line in parts.get("sensor", []):
        if ":" in line:
            k, v = line.split(":", 1)
            try:
                sensor[k.strip()] = int(v.strip())
            except ValueError:
                pass
    ini = parse_ini(parts.get("ini", []))
    adj = ini.get("isp.0.adjustment", {})
    fps = float(adj.get("fps") or ini.get("video.0", {}).get("dst_frame_rate_num") or 25)
    st = {"time": one("time"), "mode": one("mode") or "?", "synced": one("synced") == "yes",
          "rkipc": bool(one("rkipc")), "ini": ini, "fps": fps,
          "log": parts.get("log", []), "location": one("location").split(),
          "next": [l.split() for l in parts.get("next", []) if len(l.split()) == 2]}
    try:
        st["uptime"] = float(one("uptime"))
    except ValueError:
        st["uptime"] = None
    try:
        st["free_kb"] = int(one("mem"))
    except ValueError:
        st["free_kb"] = None
    tun = {}
    for line in parts.get("tuning", []):
        f = line.split()
        if len(f) == 4:
            tun[f[0]] = f[1:]
    en = ini.get("isp.0.enhancement", {})
    tun["now"] = [adj.get("sharpness", "?"), en.get("spatial_denoise_level", "?"),
                  en.get("temporal_denoise_level", "?")]
    st["tuning"] = tun
    if "exposure" in sensor and "analogue_gain" in sensor:
        line_s = 1.0 / (fps * (SENSOR_ROWS + sensor.get("vertical_blanking", 336)))
        st["exposure_ms"] = sensor["exposure"] * line_s * 1000.0
        st["gain"] = sensor["analogue_gain"] / 128.0
        st["sensor"] = sensor
    return st


def camera_status(max_age=20):
    """The latest camera status, read again if older than max_age seconds."""
    with CAMERA["lock"]:
        if CAMERA["status"] is not None and time.time() - CAMERA["t"] < max_age:
            return CAMERA["status"], CAMERA["error"]
        try:
            CAMERA["status"], CAMERA["error"] = read_camera(), None
        except Exception as e:          # board off, wrong password, paramiko missing...
            CAMERA["status"], CAMERA["error"] = None, "%s: %s" % (type(e).__name__, e)
        CAMERA["t"] = time.time()
        return CAMERA["status"], CAMERA["error"]


def history_path():
    return os.path.join(web_dir(), "camera_history.csv")


def read_history(since):
    rows = []
    try:
        with open(history_path(), newline="") as fh:
            for r in csv.reader(fh):
                try:
                    t = float(r[0])
                except (ValueError, IndexError):
                    continue
                if t >= since:
                    rows.append((t, r[1], float(r[2]) if r[2] else None, float(r[3]) if r[3] else None))
    except OSError:
        pass
    return rows


def camera_worker():
    """Records mode, exposure and gain once a minute, keeping HISTORY_DAYS days."""
    rows = read_history(time.time() - HISTORY_DAYS * 86400)
    with open(history_path(), "w", newline="") as fh:           # drop old rows
        w = csv.writer(fh)
        for r in rows:
            w.writerow([int(r[0]), r[1], "" if r[2] is None else "%.3f" % r[2],
                        "" if r[3] is None else "%.3f" % r[3]])
    while True:
        st, err = camera_status(max_age=5)
        with open(history_path(), "a", newline="") as fh:
            w = csv.writer(fh)
            if st is None:
                w.writerow([int(time.time()), "offline", "", ""])
            else:
                mode = st["mode"] if st["rkipc"] else "stopped"
                w.writerow([int(time.time()), mode,
                            "%.3f" % st["exposure_ms"] if "exposure_ms" in st else "",
                            "%.3f" % st["gain"] if "gain" in st else ""])
        time.sleep(60 - time.time() % 60)


def fmt_exposure(ms):
    if ms is None:
        return "?"
    if ms >= 1000:
        return "%.1f s" % (ms / 1000.0)
    return "1/%d s (%.2f ms)" % (round(1000.0 / ms), ms) if ms < 1000 else "%.0f ms" % ms


def svg_history(rows, idx, title, unit, fmt):
    """A line chart of one value over the last 24 hours (log scale), night shaded."""
    W, H, L, R, T, B = 1000, 200, 64, 14, 12, 28
    now = time.time()
    t0 = now - 86400
    pts = [(r[0], r[idx], r[1]) for r in rows if r[0] >= t0 and r[idx] and r[idx] > 0]
    if not pts:
        return "<p class='muted'>%s: no data yet. A value is recorded once a minute.</p>" % title
    import math as m
    vals = [p[1] for p in pts]
    lo = 10 ** m.floor(m.log10(min(vals)))
    hi = 10 ** m.ceil(m.log10(max(vals)))
    if hi <= lo:
        hi = lo * 10
    X = lambda t: L + (t - t0) / 86400.0 * (W - L - R)
    Y = lambda v: T + (1 - (m.log10(v) - m.log10(lo)) / (m.log10(hi) - m.log10(lo))) * (H - T - B)
    out = ["<figure class='chart'><figcaption>%s <span class='muted'>(%s, log scale; "
           "shaded = night mode)</span></figcaption>" % (title, unit),
           "<div class='plot'><svg viewBox='0 0 %d %d' role='img' aria-label='%s over the last 24 hours'>"
           % (W, H, html.escape(title))]
    # night bands
    band = None
    for r in rows + [(now + 1, "", None, None)]:
        if r[0] < t0:
            continue
        if r[1] == "night" and band is None:
            band = r[0]
        elif r[1] != "night" and band is not None:
            out.append("<rect x='%.1f' y='%d' width='%.1f' height='%d' fill='#2b323c'/>"
                       % (X(band), T, max(1.0, X(min(r[0], now)) - X(band)), H - T - B))
            band = None
    # grid: decades (and 2, 5 between them)
    d = lo
    while d <= hi * 1.0001:
        for k in (1, 2, 5):
            v = d * k
            if lo <= v <= hi * 1.0001:
                y = Y(v)
                out.append("<line x1='%d' x2='%d' y1='%.1f' y2='%.1f' stroke='#3b434e' stroke-width='%s'/>"
                           % (L, W - R, y, y, "1" if k == 1 else "0.5"))
                out.append("<text x='%d' y='%.1f' fill='#8b949e' font-size='12' text-anchor='end' "
                           "dominant-baseline='middle'>%s</text>" % (L - 6, y, fmt(v)))
        d *= 10
    # time axis: every 3 hours, local time
    first = (int(t0) // 10800 + 1) * 10800
    for t in range(first, int(now) + 1, 10800):
        x = X(t)
        out.append("<line x1='%.1f' x2='%.1f' y1='%d' y2='%d' stroke='#3b434e' stroke-width='0.5'/>"
                   % (x, x, T, H - B))
        out.append("<text x='%.1f' y='%d' fill='#8b949e' font-size='12' text-anchor='middle'>%s</text>"
                   % (x, H - 8, datetime.datetime.fromtimestamp(t).strftime("%H:%M")))
    # the line, broken where readings are missing (board off or unreachable)
    seg, prev = [], None
    for t, v, mode in pts:
        if prev is not None and t - prev > 180 and seg:
            out.append("<polyline fill='none' stroke='#338ced' stroke-width='2' stroke-linejoin='round' "
                       "stroke-linecap='round' points='%s'/>" % " ".join(seg))
            seg = []
        seg.append("%.1f,%.1f" % (X(t), Y(v)))
        prev = t
    if seg:
        out.append("<polyline fill='none' stroke='#338ced' stroke-width='2' stroke-linejoin='round' "
                   "stroke-linecap='round' points='%s'/>" % " ".join(seg))
    out.append("<line class='xh' x1='0' x2='0' y1='%d' y2='%d' stroke='#8b949e' stroke-width='1' "
               "visibility='hidden'/><circle class='dot' r='5' fill='#338ced' stroke='#212731' "
               "stroke-width='2' visibility='hidden'/>" % (T, H - B))
    out.append("<rect class='hit' x='%d' y='%d' width='%d' height='%d' fill='transparent'/></svg>"
               % (L, T, W - L - R, H - T - B))
    data = [[round(X(t), 1), round(Y(v), 1), "%s  %s  (%s)" % (
        datetime.datetime.fromtimestamp(t).strftime("%H:%M"), fmt(v), mode)] for t, v, mode in pts]
    out.append("<div class='tip' hidden></div></div><script type='application/json'>%s</script></figure>"
               % json.dumps(data).replace("</", "<\\/"))
    return "".join(out)


CHART_JS = """
function initCharts() {
document.querySelectorAll('figure.chart').forEach(fig => {
  const svg = fig.querySelector('svg'), data = JSON.parse(fig.querySelector('script').textContent);
  const xh = svg.querySelector('.xh'), dot = svg.querySelector('.dot'), tip = fig.querySelector('.tip');
  const hide = () => { xh.setAttribute('visibility','hidden'); dot.setAttribute('visibility','hidden'); tip.hidden = true; };
  svg.querySelector('.hit').addEventListener('mousemove', e => {
    const pt = svg.createSVGPoint(); pt.x = e.clientX; pt.y = e.clientY;
    const x = pt.matrixTransform(svg.getScreenCTM().inverse()).x;
    let best = data[0]; for (const d of data) if (Math.abs(d[0]-x) < Math.abs(best[0]-x)) best = d;
    xh.setAttribute('x1', best[0]); xh.setAttribute('x2', best[0]); xh.setAttribute('visibility','visible');
    dot.setAttribute('cx', best[0]); dot.setAttribute('cy', best[1]); dot.setAttribute('visibility','visible');
    tip.textContent = best[2]; tip.hidden = false;
    const r = svg.getBoundingClientRect(), k = r.width / svg.viewBox.baseVal.width;
    tip.style.left = Math.min(best[0]*k + 12, r.width - tip.offsetWidth - 4) + 'px';
    tip.style.top = Math.max(0, best[1]*k - 36) + 'px';
  });
  svg.querySelector('.hit').addEventListener('mouseleave', hide);
});
}
initCharts();
setInterval(async () => {
  try {
    const r = await fetch('/camera.html');
    if (r.ok) { document.getElementById('camera').innerHTML = await r.text(); initCharts(); }
  } catch (e) {}
}, 60000);
"""


def camera_section():
    st, err = camera_status()
    if st is None:
        return ("<h2>Camera</h2><p class='muted'>Could not read the camera's status from %s: %s</p>"
                % (html.escape(ARGS.board), html.escape(err or "unknown error")))
    ini = st["ini"]
    g = lambda sec, key, default="?": ini.get(sec, {}).get(key, default)
    up = st.get("uptime")
    uptxt = ("%dd %dh %dm" % (up // 86400, up % 86400 // 3600, up % 3600 // 60)) if up else "?"
    mode = {"night": "Night (meteors)", "day": "Day"}.get(st["mode"], st["mode"])
    tiles = [("Mode", mode),
             ("Exposure now", fmt_exposure(st.get("exposure_ms"))),
             ("Sensor gain now", "%.2f×" % st["gain"] if "gain" in st else "?"),
             ("Camera software", "running" if st["rkipc"] else "NOT running"),
             ("Board clock", "synced" if st["synced"] else "not synced yet"),
             ("Board up", uptxt)]
    out = ["<h2>Camera now <span class='muted'>(%s UTC on the board)</span></h2><div class='tiles'>%s</div>"
           % (html.escape(st["time"]),
              "".join("<div class='tile'><div class='k'>%s</div><div class='v'>%s</div></div>"
                      % (k, html.escape(v)) for k, v in tiles))]
    rows = read_history(time.time() - 86400)
    out.append("<h2>Last 24 hours</h2>")
    out.append(svg_history(rows, 3, "Sensor gain", "times 1×", lambda v: ("%g×" % v)))
    out.append(svg_history(rows, 2, "Exposure", "milliseconds", lambda v: ("%g ms" % v)))
    out.append("<p class='muted'><a href='/camera_history.csv'>Download the readings (CSV)</a>: "
               "one row a minute with the time, mode, exposure in ms and gain.</p>")

    exp = ini.get("isp.0.exposure", {})
    conf = [("Exposure", "%s, %s" % (exp.get("exposure_mode", "?"), exp.get("exposure_time", "?"))
             if exp.get("exposure_mode") == "manual" else exp.get("exposure_mode", "?")),
            ("Gain", exp.get("gain_mode", "?") + (" (the board keeps it at %s by day)" % st["location"][4]
                                                 if len(st["location"]) > 4 and st["location"][4] not in ("", "0")
                                                 else "")),
            ("Mode in the settings", g("isp.0.night_to_day", "night_to_day")),
            ("Infrared filter", g("isp.0.night_to_day", "ircut_filter_action", "?")),
            ("Video", "%s×%s, %s fps, %s, %s kbit/s max" % (g("video.0", "width"), g("video.0", "height"),
                                                           g("video.0", "dst_frame_rate_num"),
                                                           g("video.0", "output_data_type"), g("video.0", "max_rate"))),
            ("Noise reduction", "%s, spatial %s, temporal %s" % (g("isp.0.enhancement", "noise_reduce_mode"),
                                                                 g("isp.0.enhancement", "spatial_denoise_level"),
                                                                 g("isp.0.enhancement", "temporal_denoise_level"))),
            ("Picture", "sharpness %s, brightness %s, contrast %s" % (g("isp.0.adjustment", "sharpness"),
                                                                     g("isp.0.adjustment", "brightness"),
                                                                     g("isp.0.adjustment", "contrast"))),
            ("Rotation", {"close": "none", "centrosymmetric": "180°", "flip": "flipped vertically",
                          "mirror": "mirrored"}.get(g("isp.0.video_adjustment", "image_flip"),
                                                    g("isp.0.video_adjustment", "image_flip"))),
            ("Anti-flicker", g("isp.0.video_adjustment", "power_line_frequency_mode")),
            ("Text on the video", ", ".join(
                ([g("osd.0", "display_text", "")] if g("osd.0", "enabled", "0") == "1" else []) +
                (["date and time (UTC)"] if g("osd.1", "enabled", "0") == "1" else [])) or "none")]
    loc = st["location"]
    if len(loc) >= 3:
        conf.append(("Location", "%s, %s; meteor mode when the sun is below %s°" % (loc[0], loc[1], loc[2])))
    nxt = []
    for t, m_ in st["next"]:
        try:
            tt = datetime.datetime.fromtimestamp(int(t))
        except ValueError:
            continue
        nxt.append("%s to %s" % (tt.strftime("%a %d %b %H:%M"), {"night": "night", "day": "day"}.get(m_, m_)))
    if nxt:
        conf.append(("Next switches", "; ".join(nxt[:3])))
    if st.get("free_kb") is not None:
        conf.append(("Free memory on the board", "%d KB" % st["free_kb"]))
    out.append("<h2>Settings</h2><table>%s</table>" % "".join(
        "<tr><td class='muted'>%s</td><td>%s</td></tr>" % (k, html.escape(str(v))) for k, v in conf))
    out.append("<h2>Switching log</h2><pre>%s</pre>" % html.escape("\n".join(st["log"][-15:])))
    return "".join(out)

TUNE_KEYS = (("sharpness", "Sharpness", "0 = off, 50 = factory"),
             ("spatial_denoise_level", "Spatial noise reduction", "within one frame: less grain, softer"),
             ("temporal_denoise_level", "Temporal noise reduction",
              "across frames: less noise, but dims fast meteors and leaves a trail"))
BOARD_SCRIPT = "/oem/meteorcam/meteorcam.sh"


def board_ssh():
    import paramiko
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(ARGS.board, username=ARGS.board_user, password=ARGS.board_password, timeout=8,
              banner_timeout=8, auth_timeout=8, look_for_keys=False, allow_agent=False)
    return c


def board_run(c, cmd, timeout=90):
    _, o, e = c.exec_command(cmd, timeout=timeout)
    out = o.read().decode("utf-8", errors="replace") + e.read().decode("utf-8", errors="replace")
    return o.channel.recv_exit_status(), out


def set_tuning(text, values):
    """Sets sharpness and noise reduction in every [isp.N.adjustment/enhancement] section."""
    out, sec = [], None
    for line in text.split("\n"):
        st = line.strip()
        if st.startswith("[") and st.endswith("]"):
            sec = st[1:-1]
        elif sec and re.fullmatch(r"isp\.\d+\.(adjustment|enhancement)", sec):
            m = re.match(r"^(\s*)([A-Za-z_]+)(\s*=\s*)([^;]*?)(\s*;.*)?$", line)
            if m and m.group(2) in values:
                line = m.group(1) + m.group(2) + m.group(3) + values[m.group(2)] + (m.group(5) or "")
        out.append(line)
    return "\n".join(out)


def board_edit(c, path, values):
    sftp = c.open_sftp()
    try:
        with sftp.open(path) as fh:
            text = fh.read().decode("utf-8")
        new = set_tuning(text, values)
        with sftp.open(path + ".tmp", "w") as fh:
            fh.write(new.encode("utf-8"))
    finally:
        sftp.close()
    rc, out = board_run(c, "mv -f '%s.tmp' '%s' && sync" % (path, path))
    if rc != 0:
        raise RuntimeError("could not write %s: %s" % (path, out.strip()))


def tune(action, values):
    """Try values now, keep them in a profile, or go back to the saved profile."""
    c = board_ssh()
    try:
        mode = board_run(c, "cat /tmp/meteorcam.mode 2>/dev/null")[1].strip() or "day"
        if action == "try":
            board_run(c, "cp -f /userdata/rkipc.ini /tmp/meteorcam_try.ini")
            board_edit(c, "/tmp/meteorcam_try.ini", values)
            rc, out = board_run(c, "sh %s load /tmp/meteorcam_try.ini" % BOARD_SCRIPT)
            msg = ("Trying them now (camera in %s mode). They last until the next day/night switch "
                   "unless you keep them." % mode)
        elif action in ("keep_night", "keep_day"):
            prof = action[5:]
            board_edit(c, "/oem/meteorcam/%s.ini" % prof, values)
            if prof == "day":
                # the board boots with the day profile from the factory config file
                rc, factory = board_run(c, "readlink -f /tmp/rkipc-factory-config.ini 2>/dev/null")
                factory = factory.strip() or "/oem/usr/share/rkipc-300w.ini"
                board_edit(c, factory, values)
            msg = "Saved in the %s profile." % prof
            if prof == mode:
                board_run(c, "sh %s switch %s" % (BOARD_SCRIPT, prof))
                msg += " The camera now uses them."
            else:
                msg += " The camera uses them from the next switch to %s." % prof
        elif action == "revert":
            board_run(c, "sh %s switch %s" % (BOARD_SCRIPT, mode))
            msg = "Back to the saved %s profile." % mode
        else:
            raise ValueError("unknown action")
    finally:
        c.close()
    with CAMERA["lock"]:
        CAMERA["t"] = 0.0           # read the status again
    return msg


def tuning_panel():
    st, err = camera_status()
    if st is None or ARGS.readonly:
        return ""
    t = st.get("tuning", {})
    col = lambda k, i: html.escape(str((t.get(k) or ["?"] * 3)[i]))
    rows = "".join(
        "<tr><td>%s<div class='muted small'>%s</div></td><td>%s</td><td>%s</td><td>%s</td>"
        "<td><input type='number' min='0' max='100' step='1' id='t_%s' value='%s'></td></tr>"
        % (label, hint, col("now", i), col("night", i), col("day", i), key,
           col("now", i) if col("now", i).isdigit() else 50)
        for i, (key, label, hint) in enumerate(TUNE_KEYS))
    return ("<h2>Picture tuning</h2><table class='tune'><tr><th></th><th>Now</th><th>Night profile</th>"
            "<th>Day profile</th><th>New value (0-100)</th></tr>%s</table>"
            "<div class='bar'><button onclick=\"tune('try')\">Try now</button>"
            "<button onclick=\"tune('keep_night')\">Keep for night</button>"
            "<button onclick=\"tune('keep_day')\">Keep for day</button>"
            "<button onclick=\"tune('revert')\">Back to saved</button>"
            "<span id='tune_msg' class='muted'></span></div>"
            "<p class='muted'>Each change restarts the camera software: the video and the detector pause "
            "for about 5 seconds. Judge the night values at night, on stars and noise.</p>" % rows)


TUNE_JS = """
async function tune(action) {
  const v = {};
  for (const k of ['sharpness','spatial_denoise_level','temporal_denoise_level']) {
    const n = Number(document.getElementById('t_'+k).value);
    if (!Number.isInteger(n) || n < 0 || n > 100) { alert('Values must be whole numbers from 0 to 100'); return; }
    v[k] = n;
  }
  const msg = document.getElementById('tune_msg'), btns = document.querySelectorAll('#tuning button');
  btns.forEach(b => b.disabled = true); msg.textContent = 'Working... (about 20 s)';
  try {
    const r = await fetch('/api/tune', {method:'POST', headers:{'Content-Type':'application/json'},
                                        body: JSON.stringify({action: action, values: v})});
    const text = await r.text();
    const t = await fetch('/tuning.html'); if (t.ok) document.getElementById('tuning').innerHTML = await t.text();
    document.getElementById('tune_msg').textContent = text;
    const c = await fetch('/camera.html'); if (c.ok) { document.getElementById('camera').innerHTML = await c.text(); initCharts(); }
    document.getElementById('live').src = '/live.mjpg?' + Date.now();
  } catch (e) { msg.textContent = 'Failed: ' + e; btns.forEach(b => b.disabled = false); }
}
"""


def live_page():
    body = ("<header><h1>Live view</h1><span class='sub'>live video (%d frames/s, a few seconds "
            "behind), camera status every minute</span>"
            "<a class='btn' href='/'>&larr; Detections</a><a class='btn' href='/mask'>Mask</a>"
            "</header><div class='wrap'>"
            "<img class='big' id='live' src='/live.mjpg' alt='No video from the camera'>"
            "<p class='muted'>%s &middot; <a href='#' onclick=\"document.getElementById('live').src="
            "'/live.mjpg?'+Date.now();return false\">reconnect the video</a></p>"
            "<div id='tuning'>%s</div><div id='camera'>%s</div></div>"
            % (VIDEO_FPS, html.escape(ARGS.source), tuning_panel() if ARGS.camera else "",
               camera_section() if ARGS.camera else ""))
    return page("Live view", body, (CHART_JS + TUNE_JS) if ARGS.camera else "")


# --------------------------------------------------------------------------
# Mask: areas the detector ignores (buildings, window frame, lamps)
# --------------------------------------------------------------------------

def mask_paths():
    return os.path.join(ARGS.dir, "mask.json"), os.path.join(ARGS.dir, "mask.png")


def shape_polygon(shape, w, h):
    """The filled polygon of a shape. 'below': a line drawn across the picture, everything
    under it (the line is carried on to the side edges). 'inside': a closed outline."""
    pts = [(float(x), float(y)) for x, y in shape["pts"]]
    if shape["kind"] == "below":
        pts.sort()
        return [(0, h), (0, pts[0][1])] + pts + [(w, pts[-1][1]), (w, h)]
    return pts


def save_mask(data):
    import cv2
    import numpy as np
    w, h = int(data.get("w", 0)), int(data.get("h", 0))
    if not (16 <= w <= 4096 and 16 <= h <= 4096):
        raise ValueError("bad picture size")
    shapes = []
    for sh in data.get("shapes") or []:
        kind = sh.get("kind")
        pts = [(min(max(float(x), 0), w), min(max(float(y), 0), h)) for x, y in sh.get("pts", [])]
        if kind not in ("below", "inside") or len(pts) < (1 if kind == "below" else 3) or len(pts) > 500:
            raise ValueError("bad shape")
        shapes.append({"kind": kind, "pts": [[round(x, 1), round(y, 1)] for x, y in pts]})
    jpath, ppath = mask_paths()
    with LOCK:
        if not shapes:
            for f in (jpath, ppath):
                if os.path.exists(f):
                    os.remove(f)
            return "Mask removed: the detector analyses the whole picture."
        img = np.full((h, w), 255, np.uint8)
        for sh in shapes:
            poly = np.round(np.array(shape_polygon(sh, w, h))).astype(np.int32)
            cv2.fillPoly(img, [poly], 0)
        cv2.imwrite(ppath + ".tmp.png", img)
        os.replace(ppath + ".tmp.png", ppath)
        save_json(jpath, {"w": w, "h": h, "shapes": shapes})
    return "Saved: %.0f%% of the picture ignored. The detector picks it up within a minute." % (
        100.0 * (1 - (img > 127).mean()))


def mask_data():
    """The saved shapes, and where recent detections started and ended (to show what to cover)."""
    jpath, _ = mask_paths()
    data = load_json(jpath) or {"shapes": []}
    since = datetime.datetime.utcnow() - datetime.timedelta(hours=48)
    pts = []
    for r in read_csv().values():
        try:
            t = datetime.datetime.strptime(r["utc_time"][:19], "%Y-%m-%d %H:%M:%S")
            if t >= since:
                pts.append([float(r["x0"]), float(r["y0"])])
                pts.append([float(r["x1"]), float(r["y1"])])
        except (KeyError, ValueError, TypeError):
            pass
    data["points"] = pts
    return data


MASK_JS = r"""
const img = document.getElementById('pic'), cv = document.getElementById('cv'), ctx = cv.getContext('2d');
let shapes = [], cur = [], pts = [], W = 1280, H = 720, dirty = false;
const tool = () => document.querySelector('input[name=tool]:checked').value;
const msg = t => document.getElementById('msg').textContent = t;
function poly(s){
  let p = s.pts.map(q => [q[0], q[1]]);
  if (s.kind === 'below') { p.sort((a, b) => a[0] - b[0]);
    p = [[0, H], [0, p[0][1]], ...p, [W, p[p.length-1][1]], [W, H]]; }
  return p; }
function path(p, close){ ctx.beginPath(); p.forEach((q, i) => i ? ctx.lineTo(q[0], q[1]) : ctx.moveTo(q[0], q[1]));
  if (close) ctx.closePath(); }
function draw(){
  ctx.clearRect(0, 0, W, H); const lw = Math.max(2, W / 500);
  for (const s of shapes){ path(poly(s), true); ctx.fillStyle = 'rgba(230,40,40,0.38)'; ctx.fill();
    ctx.lineWidth = lw; ctx.strokeStyle = '#ff5c5c'; ctx.stroke(); }
  if (document.getElementById('dots').checked){ ctx.fillStyle = '#00e5ff';
    for (const q of pts){ ctx.beginPath(); ctx.arc(q[0], q[1], lw * 1.6, 0, 7); ctx.fill(); } }
  if (cur.length){
    const s = {kind: tool(), pts: cur};
    if (cur.length > 1 || s.kind === 'below'){ path(poly(s), true);
      ctx.fillStyle = 'rgba(255,210,0,0.25)'; ctx.fill(); }
    path(s.kind === 'below' ? cur.slice().sort((a, b) => a[0] - b[0]) : cur, false);
    ctx.lineWidth = lw; ctx.strokeStyle = '#ffd200'; ctx.stroke();
    ctx.fillStyle = '#ffd200'; for (const q of cur){ ctx.beginPath(); ctx.arc(q[0], q[1], lw * 2, 0, 7); ctx.fill(); } }
  document.getElementById('finish').disabled = !cur.length;
}
function finish(){
  if (!cur.length) return;
  if (tool() === 'inside' && cur.length < 3){ msg('A shape needs at least 3 points.'); return; }
  shapes.push({kind: tool(), pts: cur}); cur = []; dirty = true; msg('Not saved yet.'); draw(); }
cv.addEventListener('click', e => {
  const r = cv.getBoundingClientRect();
  cur.push([(e.clientX - r.left) * W / r.width, (e.clientY - r.top) * H / r.height]); draw(); });
cv.addEventListener('dblclick', e => { e.preventDefault(); cur.pop(); finish(); });
document.addEventListener('keydown', e => {
  if (e.key === 'Enter') finish();
  else if (e.key === 'Escape'){ cur = []; draw(); }
  else if (e.key === 'Backspace' && cur.length){ e.preventDefault(); cur.pop(); draw(); } });
document.querySelectorAll('input[name=tool]').forEach(r => r.onchange = draw);
document.getElementById('dots').onchange = draw;
function undo(){ if (cur.length) cur = []; else shapes.pop(); dirty = true; msg('Not saved yet.'); draw(); }
function clearAll(){ if (!shapes.length || confirm('Remove all shapes?')){ shapes = []; cur = []; dirty = true;
  msg('Not saved yet.'); draw(); } }
async function save(){
  finish();
  const r = await fetch('/api/mask', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({w: W, h: H, shapes: shapes})});
  msg(await r.text()); if (r.ok) dirty = false; }
function newPicture(){ img.src = '/live.jpg?' + Date.now(); }
window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });
img.onload = () => { W = img.naturalWidth; H = img.naturalHeight; cv.width = W; cv.height = H; draw(); };
img.onerror = () => msg('No picture from the camera.');
fetch('/mask.json').then(r => r.json()).then(d => { shapes = d.shapes || []; pts = d.points || [];
  if (img.complete && img.naturalWidth) img.onload(); });
"""


def mask_page():
    body = ("<header><h1>Mask</h1><span class='sub'>areas the detector ignores</span>"
            "<a class='btn' href='/'>&larr; Detections</a><a class='btn' href='/live'>Live view</a></header>"
            "<div class='wrap'>"
            "<p style='margin-top:0'><label><input type='radio' name='tool' value='below' checked> "
            "<b>Line</b>: ignore everything below it (click along the rooftops)</label> &nbsp; "
            "<label><input type='radio' name='tool' value='inside'> <b>Shape</b>: ignore everything "
            "inside it (click around the window frame, a lamp)</label></p>"
            "<div style='position:relative;max-width:1280px'>"
            "<img id='pic' class='big' src='/live.jpg' alt=''>"
            "<canvas id='cv' style='position:absolute;inset:0;width:100%%;height:100%%;cursor:crosshair'>"
            "</canvas></div>"
            "<p><button id='finish' onclick='finish()'>Finish line / shape (Enter)</button>"
            "<button onclick='undo()'>Undo</button><button onclick='clearAll()'>Clear all</button>"
            "<button class='meteor' onclick='save()'%s>Save mask</button>"
            "<button onclick='newPicture()'>New picture</button> &nbsp; "
            "<label><input type='checkbox' id='dots' checked> show detections of the last 48 h</label></p>"
            "<p id='msg' class='muted'></p>"
            "<p class='muted small'>Click to add points; double-click, or Enter, finishes the line or "
            "shape. Backspace removes the last point, Esc drops the unfinished one. Red: ignored. "
            "Blue dots: where detections of the last two days started and ended, mostly flickering "
            "windows and the window frame. Nothing changes until you press Save; the detector reads "
            "the new mask within a minute, without a restart. The date/time text at the bottom left "
            "is always ignored.</p></div>" % (" disabled" if ARGS.readonly else ""))
    return page("Mask", body, MASK_JS)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "MeteorWeb/1.0"

    def log_message(self, fmt, *args):
        pass

    def send_bytes(self, data, ctype, code=200, cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_html(self, text, code=200):
        self.send_bytes(text.encode("utf-8"), "text/html; charset=utf-8", code)

    def send_file(self, path, ctype):
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)$", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_GET(self):
        try:
            url = urllib.parse.urlparse(self.path)
            params = dict(urllib.parse.parse_qsl(url.query))
            path = urllib.parse.unquote(url.path)
            if path == "/":
                return self.send_html(index_page(params))
            if path == "/live":
                return self.send_html(live_page())
            if path == "/mask":
                return self.send_html(mask_page())
            if path == "/mask.json":
                return self.send_bytes(json.dumps(mask_data()).encode("utf-8"), "application/json")
            if path == "/live.mjpg":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                for jpg in VIDEO.frames():
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                     % len(jpg) + jpg + b"\r\n")
                return
            if path == "/tuning.html":
                return self.send_html(tuning_panel() if ARGS.camera else "")
            if path == "/camera.html":
                return self.send_html(camera_section() if ARGS.camera else "")
            if path == "/camera_history.csv":
                if not os.path.exists(history_path()):
                    return self.send_html("No readings yet.", 404)
                with open(history_path(), "rb") as fh:
                    return self.send_bytes(b"unix_time,mode,exposure_ms,gain\n" + fh.read(), "text/csv")
            if path == "/live.jpg":
                jpg = live_jpeg()
                if jpg is None:
                    return self.send_html("No picture from the camera.", 503)
                return self.send_bytes(jpg, "image/jpeg")
            m = re.match(r"^/d/(meteor_\d{8}_\d{6}_\d{3}Z)$", path)
            if m:
                text = detail_page(m.group(1), params)
                return self.send_html(text) if text else self.send_html("Not found.", 404)
            m = re.match(r"^/(file|thumb)/([^/]+)$", path)
            if m and FILE_RE.match(m.group(2)):
                src = os.path.join(ARGS.dir, m.group(2))
                if not os.path.exists(src):
                    return self.send_html("Not found.", 404)
                if m.group(1) == "thumb":
                    t = thumbnail(m.group(2))
                    return self.send_file(t, "image/jpeg") if t else self.send_html("Not found.", 404)
                ctype = {"jpg": "image/jpeg", "mp4": "video/mp4", "avi": "video/x-msvideo"}[src.rsplit(".", 1)[1]]
                return self.send_file(src, ctype)
            m = re.match(r"^/preview/(meteor_\d{8}_\d{6}_\d{3}Z)$", path)
            if m:
                clip = next((m.group(1) + e for e in (".mp4", ".avi")
                             if os.path.exists(os.path.join(ARGS.dir, m.group(1) + e))), None)
                out = preview(m.group(1), clip) if clip else None
                return self.send_file(out, "image/jpeg") if out else self.send_html("Not found.", 404)
            m = re.match(r"^/video/(meteor_\d{8}_\d{6}_\d{3}Z)$", path)
            if m:
                clip = next((m.group(1) + e for e in (".mp4", ".avi")
                             if os.path.exists(os.path.join(ARGS.dir, m.group(1) + e))), None)
                if not clip:
                    return self.send_html("Not found.", 404)
                return self.send_file(browser_video(clip), "video/mp4")
            return self.send_html("Not found.", 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if ARGS.readonly:
            return self.send_html("The server is read-only.", 403)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(min(n, 200000)) or b"{}")
        except ValueError:
            return self.send_html("Bad request.", 400)
        if self.path == "/api/mask":
            try:
                return self.send_bytes(save_mask(data).encode("utf-8"), "text/plain; charset=utf-8")
            except (TypeError, ValueError, KeyError) as e:
                return self.send_html("Bad mask: %s" % e, 400)
        if self.path == "/api/tune":
            vals = data.get("values") or {}
            try:
                values = {k: str(int(vals[k])) for k, _, _ in TUNE_KEYS}
                if not all(0 <= int(v) <= 100 for v in values.values()):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                return self.send_html("Values must be whole numbers from 0 to 100.", 400)
            try:
                msg = tune(str(data.get("action", "")), values)
            except Exception as e:
                return self.send_html("Failed: %s" % e, 500)
            return self.send_bytes(msg.encode("utf-8"), "text/plain; charset=utf-8")
        base = str(data.get("base", ""))
        if self.path in ("/api/label", "/api/delete") and not BASE_RE.match(base):
            return self.send_html("Bad detection name.", 400)
        if self.path == "/api/label":
            set_label(base, str(data.get("label", "")))
        elif self.path == "/api/delete":
            delete(base)
        elif self.path == "/api/delete_false":
            night = str(data.get("night", ""))
            for d in detections():
                if d["night"] == night and d["label"] == "false":
                    delete(d["base"])
        else:
            return self.send_html("Not found.", 404)
        self.send_bytes(b"ok", "text/plain")


def main():
    global ARGS
    p = argparse.ArgumentParser(description="Web page for browsing meteor detections")
    p.add_argument("--dir", default="meteors", help="folder with the detections (default: meteors)")
    p.add_argument("--host", default="0.0.0.0",
                   help="address to listen on (default: all, so phones on your network can open it; "
                        "127.0.0.1 = this computer only)")
    p.add_argument("--port", type=int, default=8642, help="port (default 8642)")
    p.add_argument("--source", default="rtsp://192.168.0.106/live/0", help="camera stream for the live view")
    p.add_argument("--readonly", action="store_true", help="view only: no marking or deleting")
    p.add_argument("--board", default="192.168.0.106", help="camera board address, for its status")
    p.add_argument("--board-user", default="root", help="SSH user on the board (default root)")
    p.add_argument("--board-password", default="luckfox", help="SSH password on the board (default luckfox)")
    p.add_argument("--no-camera", dest="camera", action="store_false",
                   help="do not read or record the camera's status")
    p.add_argument("--no-scores", dest="scores", action="store_false",
                   help="do not compute the steady-track score for each clip")
    ARGS = p.parse_args()
    ARGS.dir = os.path.abspath(ARGS.dir)
    if not os.path.isdir(ARGS.dir):
        os.makedirs(ARGS.dir)
    if not shutil.which("ffmpeg"):
        print("Note: ffmpeg not found - clips will not play in the browser (sudo apt install ffmpeg).")
    if ARGS.scores:
        threading.Thread(target=score_worker, daemon=True).start()
    if ARGS.camera:
        threading.Thread(target=camera_worker, daemon=True).start()
    srv = ThreadingHTTPServer((ARGS.host, ARGS.port), Handler)
    shown = "localhost" if ARGS.host in ("0.0.0.0", "") else ARGS.host
    print("Serving %s on http://%s:%d/%s. Ctrl+C to stop."
          % (ARGS.dir, shown, ARGS.port, "  (read-only)" if ARGS.readonly else ""))
    if ARGS.host in ("0.0.0.0", ""):
        try:
            import socket
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.168.0.1", 9))           # no packet is sent; finds the LAN address
            print("From other devices on your network: http://%s:%d/" % (s.getsockname()[0], ARGS.port))
            s.close()
        except OSError:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
