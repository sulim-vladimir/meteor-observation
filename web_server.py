# -*- coding: utf-8 -*-
"""
A small web page for browsing the detections that meteor_detect.py saves.

  python web_server.py                    # http://<this computer>:8080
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
body{background:#0d1117;color:#d6dbe1;font:15px/1.4 system-ui,sans-serif;margin:0}
a{color:#7fb4ff;text-decoration:none} a:hover{text-decoration:underline}
header{padding:12px 18px;background:#161b22;border-bottom:1px solid #30363d;display:flex;
 flex-wrap:wrap;gap:8px 18px;align-items:baseline}
header h1{font-size:18px;margin:0;font-weight:600} header .sub{color:#8b949e}
nav{padding:10px 18px;display:flex;flex-wrap:wrap;gap:6px}
nav a{padding:3px 10px;border:1px solid #30363d;border-radius:14px;color:#c9d1d9}
nav a.on{background:#1f6feb;border-color:#1f6feb;color:#fff}
nav a.on .muted{color:#e6efff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px;padding:6px 18px 30px}
.card{background:#161b22;border:1px solid #30363d;border-radius:8px;overflow:hidden;color:inherit}
.card:hover{border-color:#58a6ff;text-decoration:none}
.card img{width:100%;display:block;aspect-ratio:16/9;object-fit:cover;background:#000}
.card .t{padding:6px 9px;display:flex;justify-content:space-between;gap:6px;font-size:13px}
.muted{color:#8b949e}
.b{display:inline-block;padding:0 7px;border-radius:9px;font-size:12px;background:#30363d}
.b.meteor{background:#238636;color:#fff} .b.false{background:#6e3630;color:#fff}
.b.likely{background:#9e6a03;color:#fff}
.wrap{padding:12px 18px;max-width:1300px}
video,.big{width:100%;max-width:1280px;background:#000;border-radius:6px;display:block}
table{border-collapse:collapse;margin:10px 0} td{padding:2px 14px 2px 0;vertical-align:top}
button,a.btn{font:inherit;padding:6px 14px;border-radius:6px;border:1px solid #30363d;background:#21262d;
 color:#d6dbe1;cursor:pointer;margin:4px 6px 4px 0;display:inline-block;text-decoration:none;line-height:1.4}
button:hover,a.btn:hover{border-color:#8b949e;text-decoration:none}
a.btn.off{opacity:.35;pointer-events:none}
header a.btn{margin:0 0 0 auto;padding:4px 12px}
button.meteor{background:#238636;border-color:#238636;color:#fff}
button.false{background:#6e3630;border-color:#6e3630;color:#fff}
.bar{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;margin:10px 0}
.empty{padding:30px 18px;color:#8b949e}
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
            "<a class='btn' href='/live'>Live view</a></header>" % (len(items), last))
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

    video = ("<video src='/video/%s' controls autoplay loop muted playsinline></video>" % d["base"]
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


def live_page():
    body = ("<header><h1>Live view</h1><span class='sub'>refreshes every 30 s</span>"
            "<a class='btn' href='/'>&larr; Detections</a></header><div class='wrap'>"
            "<img class='big' id='live' src='/live.jpg?t=0' alt='No picture from the camera'>"
            "<p class='muted'>%s</p></div>" % html.escape(ARGS.source))
    script = "setInterval(()=>{document.getElementById('live').src='/live.jpg?t='+Date.now()},30000);"
    return page("Live view", body, script)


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
            data = json.loads(self.rfile.read(min(n, 10000)) or b"{}")
        except ValueError:
            return self.send_html("Bad request.", 400)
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
    p.add_argument("--port", type=int, default=8080, help="port (default 8080)")
    p.add_argument("--source", default="rtsp://192.168.0.106/live/0", help="camera stream for the live view")
    p.add_argument("--readonly", action="store_true", help="view only: no marking or deleting")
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
