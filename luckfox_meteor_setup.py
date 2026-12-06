# -*- coding: utf-8 -*-
"""
Sets up a Luckfox Pico (Plus/Pro/Max) with an SC3336 camera as a meteor camera.

Runs on the PC (Windows 7+ / Linux), connects to the board over SSH, edits the
rkipc config and restarts the video service. Python 3.8+.

What it changes:
  * manual exposure 1/25 s at 25 fps (gain stays automatic because of a bug
    in rkipc, so --gain has no real effect);
  * night mode (black and white, IR-cut filter moved away if there is one);
  * sharpening and noise reduction at the factory 50% (adjustable: --sharpness,
    --spatial-nr, --temporal-nr; without noise reduction the encoder loses
    detail in the noise);
  * the date and time in UTC are drawn on the video, bottom-left, optionally with a
    station name: "UA0005 2026-12-05 16:59:25 UTC" (--station, --no-osd);
  * H.264, 1280x720, 6 Mbit/s (easy for an old PC, less noise per pixel);
  * optionally: the picture is rotated 180° on the board (--rotate 180);
  * optionally: the board records video to microSD by itself (--record-sd).

Why the factory file is edited: at every boot the board copies
/oem/usr/share/rkipc-*.ini over /userdata/rkipc.ini. So the script makes a
backup of the factory file (<file>.orig) and changes that file itself.
To undo everything:  python luckfox_meteor_setup.py --restore

Day/night switching (--daynight --lat 50.45 --lon 30.52): by day the camera
gives a normal colour picture, and once the sun is 6° below the horizon it
switches to meteor mode. The sunset/sunrise schedule is calculated here, on
the PC, 3 years ahead and written to the board together with a small script
that checks once a minute whether it is time to switch (the Plus board has
only ~30 MB of memory, so no Python is kept running there).
The board's clock has no battery, so the script syncs it over NTP.
To turn it off:  python luckfox_meteor_setup.py --daynight-off

Installing the dependencies on Windows 7 (Python 3.8):
  pip install paramiko==2.12.0 cryptography==3.3.2 bcrypt==3.2.2 pynacl==1.5.0
"""

from __future__ import print_function

import argparse
import datetime
import difflib
import math
import os
import re
import sys
import time

try:
    import paramiko
except ImportError:
    print("The paramiko library was not found. Install it with:\n"
          "  pip install paramiko==2.12.0 cryptography==3.3.2 bcrypt==3.2.2 pynacl==1.5.0")
    sys.exit(1)


USERDATA_INI = "/userdata/rkipc.ini"
FACTORY_LINK = "/tmp/rkipc-factory-config.ini"
FALLBACK_FACTORY = "/oem/usr/share/rkipc-300w.ini"   # SC3336

DAYNIGHT_DIR = "/oem/meteorcam"
DAYNIGHT_INIT = "/etc/init.d/S98meteorcam"
DAYNIGHT_TIMEOK = "/tmp/meteorcam.timeok"
DAYNIGHT_DAYS = 1100                                 # schedule for ~3 years
DEFAULT_SUN_ANGLE = -6.0                             # end of civil twilight
DEFAULT_DAY_EXPOSURE = "1/1000"
DEFAULT_DAY_GAIN = 128                               # sensor analogue gain; 128 = 1x, the minimum

# The script that runs on the board. Only busybox sh + awk (no maths): all the
# sun-position calculations are done on the PC; here we only compare times.
BOARD_SCRIPT = r"""#!/bin/sh
# Day/night switching for the meteor camera (installed by luckfox_meteor_setup.py --daynight).
# Once a minute looks up the current mode in schedule.txt (lines "<UTC time, s> day|night")
# and, if the camera is in the other mode, restarts rkipc with day.ini or night.ini.
# The board's clock has no battery, so nothing is switched until the first NTP sync.
#
# In day mode it also keeps the sensor gain at the value in the location file (5th field):
# rkipc sometimes leaves it far too high, which gives a white picture.
#
#   meteorcam.sh               - main loop (started by /etc/init.d/S98meteorcam)
#   meteorcam.sh switch day    - switch by hand (the loop goes back to the schedule within a minute)

DIR=${METEORCAM_DIR:-/oem/meteorcam}
INI=/userdata/rkipc.ini
LOG=/tmp/meteorcam.log
TIMEOK=/tmp/meteorcam.timeok
MODE=/tmp/meteorcam.mode

[ -f /etc/profile.d/RkEnv.sh ] && . /etc/profile.d/RkEnv.sh
export PATH="$PATH:/oem/usr/bin:/usr/bin:/usr/sbin:/bin:/sbin"

log() {
    echo "$(date -u '+%Y-%m-%d %H:%M:%S') UTC  $*" >>"$LOG"
    if [ "$(wc -c <"$LOG")" -gt 30000 ]; then
        tail -n 100 "$LOG" >"$LOG.tmp" && mv -f "$LOG.tmp" "$LOG"
    fi
}

sync_clock() {
    # the system ntpd (S49ntp) holds port 123, and then a one-off ntpd -q fails;
    # from then on we keep the clock ourselves, syncing every 6 hours
    killall ntpd 2>/dev/null && sleep 1
    ntpd -q -g -n -c /etc/ntp.conf >/dev/null 2>&1 &
    p=$!
    i=0
    while kill -0 $p 2>/dev/null && [ $i -lt 60 ]; do sleep 1; i=$((i + 1)); done
    if kill -0 $p 2>/dev/null; then
        kill $p 2>/dev/null
        wait $p 2>/dev/null
        return 1
    fi
    wait $p
}

wanted_mode() {
    awk -v now="$(date +%s)" '/^#/ { next } ($1 + 0) <= (now + 0) { m = $2 } END { print m }' \
        "$DIR/schedule.txt"
}

current_mode() {
    awk '/^\[isp\.0\.night_to_day\]/ { s = 1; next }
         /^\[/ { s = 0 }
         s && $1 == "night_to_day" { print $3; exit }' "$INI"
}

start_rkipc() {
    cd /
    if [ -d /oem/usr/share/iqfiles ]; then
        setsid rkipc -a /oem/usr/share/iqfiles </dev/null >/dev/null 2>&1 &
    else
        setsid rkipc </dev/null >/dev/null 2>&1 &
    fi
}

switch_to() {
    log "switching to $1"
    # rkipc writes its settings to $INI when it exits, so stop it first
    killall rkipc 2>/dev/null
    i=0
    while pidof rkipc >/dev/null 2>&1 && [ $i -lt 20 ]; do sleep 1; i=$((i + 1)); done
    pidof rkipc >/dev/null 2>&1 && killall -9 rkipc 2>/dev/null
    sleep 1
    cp -f "$DIR/$1.ini" "$INI.tmp" && mv -f "$INI.tmp" "$INI" && sync
    start_rkipc
    i=0
    while ! pidof rkipc >/dev/null 2>&1 && [ $i -lt 20 ]; do sleep 1; i=$((i + 1)); done
    pidof rkipc >/dev/null 2>&1 || log "rkipc did not start!"
}

day_gain() {
    awk '{ print $5 }' "$DIR/location" 2>/dev/null
}

sensor_dev() {
    for d in /dev/v4l-subdev*; do
        v4l2-ctl -d "$d" --get-ctrl analogue_gain >/dev/null 2>&1 && { echo "$d"; return; }
    done
}

pin_gain() {
    # with a manual day exposure rkipc should keep the gain low, but sometimes leaves it
    # far too high (e.g. 1280 when day mode starts before sunrise): a white picture
    g=$(day_gain)
    case "$g" in '' | 0 | *[!0-9]*) return ;; esac
    [ "$(current_mode)" = day ] || return
    [ -n "$SENSOR" ] || SENSOR=$(sensor_dev)
    [ -n "$SENSOR" ] || return
    now=$(v4l2-ctl -d "$SENSOR" --get-ctrl analogue_gain 2>/dev/null | awk '{ print $2 }')
    [ -n "$now" ] && [ "$now" != "$g" ] || return
    v4l2-ctl -d "$SENSOR" --set-ctrl analogue_gain="$g" >/dev/null 2>&1 && log "day gain $now -> $g"
}

if [ "$1" = switch ]; then
    case "$2" in
        day | night) switch_to "$2"; sleep 10; pin_gain; exit 0 ;;
        *) echo "Usage: $0 switch day|night"; exit 1 ;;
    esac
fi

log "started"
# after boot, wait until RkLunch.sh has copied the config and started rkipc
i=0
while ! pidof rkipc >/dev/null 2>&1 && [ $i -lt 120 ]; do sleep 1; i=$((i + 1)); done
sleep 10

next_sync=0
ntp_failed=0
expired=0
while true; do
    if [ "$(date +%s)" -ge "$next_sync" ]; then
        if sync_clock; then
            touch "$TIMEOK"
            log "clock synced over NTP"
            ntp_failed=0
            next_sync=$(($(date +%s) + 21600))
        else
            [ $ntp_failed = 1 ] || log "NTP unavailable, retrying every minute"
            ntp_failed=1
            next_sync=0
        fi
    fi
    if [ -f "$TIMEOK" ]; then
        want=$(wanted_mode)
        case "$want" in
            night | day) ;;
            end)
                [ $expired = 1 ] || log "schedule has run out - run luckfox_meteor_setup.py again"
                expired=1
                want=day
                ;;
            *) want=day ;;
        esac
        if [ "$want" != "$(current_mode)" ]; then
            switch_to "$want"
            sleep 10
        fi
        echo "$want" >"$MODE"
    fi
    pin_gain
    sleep 60
done
"""

INIT_SCRIPT = r"""#!/bin/sh
# Day/night switching for the meteor camera (luckfox_meteor_setup.py --daynight)
PIDFILE=/var/run/meteorcam.pid
case "$1" in
    start)
        start-stop-daemon -S -b -m -p $PIDFILE -x /bin/sh -- /oem/meteorcam/meteorcam.sh
        ;;
    stop)
        start-stop-daemon -K -q -p $PIDFILE
        rm -f $PIDFILE
        ;;
    restart)
        "$0" stop
        sleep 1
        "$0" start
        ;;
    *)
        echo "Usage: $0 {start|stop|restart}"
        exit 1
        ;;
esac
exit 0
"""


# --------------------------------------------------------------------------
# Editing the ini without losing comments or line order
# --------------------------------------------------------------------------

_KEY_RE = re.compile(r"^(\s*)([^=;\[\s][^=]*?)\s*=\s*(.*)$")


def ini_set(lines, section, key, value):
    """Sets key = value in section [section]. Returns the old value or None."""
    header = "[%s]" % section
    start = None
    for i, line in enumerate(lines):
        if line.strip() == header:
            start = i
            break

    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(header)
        lines.append("%s = %s" % (key, value))
        return None

    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].strip().startswith("["):
            end = j
            break

    for j in range(start + 1, end):
        m = _KEY_RE.match(lines[j])
        if not m or m.group(2).strip() != key:
            continue
        rest = m.group(3)
        cm = re.match(r"^(.*?)(\s*;.*)?$", rest)
        old = cm.group(1).strip()
        comment = cm.group(2) or ""
        lines[j] = "%s%s = %s%s" % (m.group(1), key, value, comment)
        return old

    # no such key - add it after the last non-empty line of the section
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, "%s = %s" % (key, value))
    return None


# On-screen display: rkipc places text in a 704x480 "normalized" screen, whatever the
# resolution, and its font is fixed-width (about 0.29 units per character per size unit).
OSD_SIZE = 24
OSD_X, OSD_Y, OSD_CHAR = 16, 450, 0.2875 * OSD_SIZE


def osd_settings(args):
    """Date and time (UTC: the board has no time zone) at bottom-left, like network stations:
    "<station> YYYY-MM-DD HH:MM:SS UTC". The detector ignores this corner (see --no-osd-mask)."""
    if not args.osd:
        return [("osd.common", "enable_osd", "0"), ("osd.0", "enabled", "0"),
                ("osd.1", "enabled", "0"), ("osd.2", "enabled", "0")]
    x = OSD_X
    s = [("osd.common", "enable_osd", "1"),
         ("osd.common", "font_size", str(OSD_SIZE)),
         ("osd.common", "font_color_mode", "customize"),
         ("osd.common", "font_color", "ffffff"),
         ("osd.0", "enabled", "1" if args.station else "0")]
    if args.station:
        s += [("osd.0", "display_text", args.station),
              ("osd.0", "position_x", str(x)), ("osd.0", "position_y", str(OSD_Y))]
        x += int(round((len(args.station) + 1) * OSD_CHAR))
    s += [("osd.1", "enabled", "1"), ("osd.1", "date_style", "CHR-YYYY-MM-DD"),
          ("osd.1", "time_style", "24hour"), ("osd.1", "display_week_enabled", "0"),
          ("osd.1", "position_x", str(x)), ("osd.1", "position_y", str(OSD_Y))]
    x += int(round(20 * OSD_CHAR))                  # "YYYY-MM-DD HH:MM:SS" + a space
    s += [("osd.2", "type", "character"), ("osd.2", "enabled", "1"),
          ("osd.2", "display_text", "UTC"),
          ("osd.2", "position_x", str(x)), ("osd.2", "position_y", str(OSD_Y))]
    return s


def ini_get(text, section, key):
    """Value of key in [section] of an ini text, or None."""
    lines = text.replace("\r\n", "\n").split("\n")
    inside = False
    for line in lines:
        st = line.strip()
        if st.startswith("["):
            inside = st == "[%s]" % section
            continue
        m = _KEY_RE.match(line)
        if inside and m and m.group(2).strip() == key:
            return re.match(r"^(.*?)(\s*;.*)?$", m.group(3)).group(1).strip()
    return None


def meteor_settings(args):
    """List of changes: (section, key, value)."""
    s = []
    for isp in ("isp.0", "isp.1"):           # isp.1 - the spare "night" scenario
        s += [
            (isp + ".adjustment", "fps", str(args.fps)),
            (isp + ".exposure", "exposure_mode", "manual"),
            (isp + ".exposure", "gain_mode", "manual"),
            (isp + ".exposure", "exposure_time", args.exposure),
            (isp + ".exposure", "exposure_gain", str(args.gain)),
            (isp + ".night_to_day", "night_to_day", "night"),
            (isp + ".night_to_day", "ircut_filter_action", "night"),
            (isp + ".night_to_day", "over_exposure_suppress", "close"),
            (isp + ".blc", "hdr", "close"),
            (isp + ".blc", "wdr", "close"),
            (isp + ".blc", "hlc", "close"),
            (isp + ".adjustment", "sharpness", str(args.sharpness)),
            # rkipc applies both levels only in mixnr mode; in "close" mode
            # it does NOT turn the filters off, it sets the factory 50%
            (isp + ".enhancement", "noise_reduce_mode", "mixnr"),
            (isp + ".enhancement", "spatial_denoise_level", str(args.spatial_nr)),
            (isp + ".enhancement", "temporal_denoise_level", str(args.temporal_nr)),
            (isp + ".enhancement", "dehaze", "close"),
            (isp + ".video_adjustment", "scene_mode", "outdoor"),
            # 180° rotation = mirror + flip, done by the ISP itself (no cost)
            (isp + ".video_adjustment", "image_flip",
             "centrosymmetric" if args.rotate == 180 else "close"),
        ]
    s += [
        ("isp", "scenario", "normal"),
        ("isp", "init_form_ini", "1"),
        # rkipc's built-in NTP sets the clock from a Chinese server every minute,
        # 8 hours fast; the correct time is set by the day/night script (or --sync-time)
        ("network.ntp", "enable", "0"),
        # main stream
        ("video.0", "src_frame_rate_num", str(args.fps)),
        ("video.0", "src_frame_rate_den", "1"),
        ("video.0", "dst_frame_rate_num", str(args.fps)),
        ("video.0", "dst_frame_rate_den", "1"),
        ("video.0", "output_data_type", "H.264"),
        ("video.0", "width", args.resolution.split("x")[0]),
        ("video.0", "height", args.resolution.split("x")[1]),
        ("video.0", "max_rate", str(args.bitrate)),
        ("video.0", "mid_rate", str(args.bitrate // 2)),
        ("video.0", "gop", str(args.fps * 2)),
    ]
    s += osd_settings(args)
    if args.record_sd:
        s += [
            ("storage", "mount_path", "/mnt/sdcard"),
            ("storage.0", "enable", "1"),
            ("storage.0", "file_format", "mp4"),
            ("storage.0", "file_duration", "300"),
        ]
    return s


def day_settings(args):
    """Day profile: everything as in the night one, but in colour and with a short exposure.
    The factory auto-exposure (exposure_mode = auto) never goes below 1/100 s: rkipc only
    offers 50/60 Hz anti-flicker, with no "off", and passes it to the AE. At 1/100 s with
    minimum gain a sunlit sky saturates. So day mode uses a manual exposure (1/1000); rkipc
    then picks a gain at start and keeps it, sometimes far too high, so the board script
    pins it (--day-gain)."""
    day = {"exposure_time": args.day_exposure, "night_to_day": "day",
           "ircut_filter_action": "day"}
    if args.day_exposure == "auto":
        # factory auto-exposure (exposure_time is then not used)
        day = {"exposure_mode": "auto", "gain_mode": "auto", "exposure_time": "1/6",
               "exposure_gain": "1", "night_to_day": "day", "ircut_filter_action": "day",
               "over_exposure_suppress": "open"}
    return [(sec, key, day.get(key, val)) for sec, key, val in meteor_settings(args)]


def build_ini(original, settings):
    lines = original.replace("\r\n", "\n").split("\n")
    trailing_nl = original.endswith("\n")
    if trailing_nl and lines and lines[-1] == "":
        lines.pop()
    for section, key, value in settings:
        ini_set(lines, section, key, value)
    return "\n".join(lines) + ("\n" if trailing_nl else "")


# --------------------------------------------------------------------------
# Sun position and the day/night schedule
# --------------------------------------------------------------------------

def sun_altitude(lat, lon, t):
    """Sun altitude above the horizon, degrees (no refraction, accuracy ~0.1°).
    t - UNIX time (UTC), lon - positive east."""
    d = (t - 946728000.0) / 86400.0                  # days since J2000.0
    g = math.radians((357.529 + 0.98560028 * d) % 360)
    q = (280.459 + 0.98564736 * d) % 360
    lam = math.radians(q + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    eps = math.radians(23.439 - 0.00000036 * d)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (18.697374558 + 24.06570982441908 * d) % 24
    ha = math.radians(gmst * 15 + lon) - ra
    la = math.radians(lat)
    return math.degrees(math.asin(math.sin(la) * math.sin(dec) +
                                  math.cos(la) * math.cos(dec) * math.cos(ha)))


def sun_schedule(lat, lon, angle, start, days, step=600):
    """[(UNIX time, "day"|"night"), ..., (end, "end")]: night is when the sun is below angle."""
    def night(t):
        return sun_altitude(lat, lon, t) < angle

    t = float(start)
    state = night(t)
    events = [(int(t), "night" if state else "day")]
    end = start + days * 86400
    while t < end:
        t2 = t + step
        s2 = night(t2)
        if s2 != state:
            lo, hi = t, t2
            while hi - lo > 2:
                mid = (lo + hi) / 2
                if night(mid) == state:
                    lo = mid
                else:
                    hi = mid
            events.append((int(round(hi)), "night" if s2 else "day"))
            state = s2
        t = t2
    events.append((int(end), "end"))
    return events


def mode_at(events, t):
    mode = events[0][1]
    for ts, m in events:
        if ts > t:
            break
        mode = m
    return mode


def schedule_text(events, lat, lon, angle):
    head = ["# meteorcam: lat %.4f lon %.4f, night when the sun is below %.1f°" % (lat, lon, angle),
            "# generated %s UTC" % datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M")]
    return "\n".join(head + ["%d %s" % e for e in events]) + "\n"


def describe_schedule(events, now):
    """Short summary for a person: the current mode and the next switches (local time)."""
    names = {"day": "day", "night": "night (meteors)"}
    out = ["Now: " + names[mode_at(events, now)]]
    upcoming = [e for e in events if e[0] > now and e[1] != "end"][:4]
    for ts, m in upcoming:
        out.append("  %s  -> %s" % (datetime.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M"),
                                    names[m]))
    if not upcoming:
        out.append("  (no switches coming up - polar day/night)")
    out.append("Schedule valid until " +
               datetime.datetime.fromtimestamp(events[-1][0]).strftime("%Y-%m-%d"))
    return "\n".join(out)


# --------------------------------------------------------------------------
# SSH
# --------------------------------------------------------------------------

class Board(object):
    def __init__(self, host, user, password, port=22):
        self.host = host
        self.ssh = paramiko.SSHClient()
        # the board is on your local network; accept its host key automatically
        self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.ssh.connect(host, port=port, username=user, password=password,
                         timeout=10, look_for_keys=False, allow_agent=False)

    def run(self, cmd, stdin_data=None, timeout=60):
        chan = self.ssh.get_transport().open_session()
        chan.settimeout(timeout)
        chan.exec_command(cmd)
        if stdin_data is not None:
            data = stdin_data.encode("utf-8") if isinstance(stdin_data, str) else stdin_data
            view = memoryview(data)
            while view:
                n = chan.send(view[:32768])
                view = view[n:]
            chan.shutdown_write()
        out, err = b"", b""
        while True:
            if chan.recv_ready():
                out += chan.recv(65536)
            if chan.recv_stderr_ready():
                err += chan.recv_stderr(65536)
            if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                break
            time.sleep(0.02)
        rc = chan.recv_exit_status()
        chan.close()
        return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def read(self, path):
        rc, out, err = self.run("cat '%s'" % path)
        if rc != 0:
            raise IOError("Could not read %s: %s" % (path, err.strip()))
        return out

    def exists(self, path):
        return self.run("[ -e '%s' ]" % path)[0] == 0

    def write(self, path, text):
        tmp = path + ".meteor_tmp"
        rc, _, err = self.run("cat > '%s'" % tmp, stdin_data=text)
        if rc != 0:
            raise IOError("Could not write %s: %s" % (tmp, err.strip()))
        rc, _, err = self.run("mv -f '%s' '%s' && sync" % (tmp, path))
        if rc != 0:
            raise IOError("Could not replace %s: %s" % (path, err.strip()))

    def make_writable(self, path):
        """Checks whether the file's directory is writable; remounts it rw if needed."""
        d = os.path.dirname(path) or "/"
        probe = "touch '%s/.meteor_w' 2>/dev/null && rm -f '%s/.meteor_w'" % (d, d)
        if self.run(probe)[0] == 0:
            return True
        self.run("mount -o remount,rw /oem 2>/dev/null; mount -o remount,rw / 2>/dev/null")
        return self.run(probe)[0] == 0

    # an SSH command does not read /etc/profile, so rkipc and its libraries may not be found
    ENV = ("[ -f /etc/profile ] && . /etc/profile >/dev/null 2>&1; "
           "export PATH=\"$PATH:/oem/usr/bin:/oem/bin:/usr/bin:/usr/sbin:/bin:/sbin\"; "
           "export LD_LIBRARY_PATH=\"$LD_LIBRARY_PATH:/oem/usr/lib:/oem/lib:/usr/lib:/lib\"; ")

    def is_running(self):
        return self.run(self.ENV + "pidof rkipc >/dev/null 2>&1")[0] == 0

    def stop_rkipc(self):
        """Stops rkipc. Important: when it exits, rkipc saves ITS OWN settings to
        /userdata/rkipc.ini, so the config must only be written after it has stopped."""
        self.run(self.ENV + r"""
killall rkipc 2>/dev/null
i=0
while pidof rkipc >/dev/null 2>&1 && [ $i -lt 20 ]; do sleep 1; i=$((i+1)); done
pidof rkipc >/dev/null 2>&1 && killall -9 rkipc 2>/dev/null
sleep 1
exit 0
""", timeout=60)
        return not self.is_running()

    def start_rkipc(self):
        script = self.ENV + r"""
BIN=$(command -v rkipc)
[ -z "$BIN" ] && [ -x /oem/usr/bin/rkipc ] && BIN=/oem/usr/bin/rkipc
if [ -z "$BIN" ]; then echo "rkipc not found" >/tmp/rkipc-meteor.log; exit 1; fi
A=""
[ -d /oem/usr/share/iqfiles ] && A="-a /oem/usr/share/iqfiles"
if command -v setsid >/dev/null 2>&1; then S=setsid; else S=nohup; fi
cd /
echo "start: $BIN $A" >/tmp/rkipc-meteor.log
$S $BIN $A </dev/null >>/tmp/rkipc-meteor.log 2>&1 &
exit 0
"""
        self.run(script, timeout=60)
        for _ in range(25):
            time.sleep(1)
            if self.is_running():
                time.sleep(3)                       # make sure it did not crash straight away
                if self.is_running():
                    return True
        return False

    def restart_rkipc(self):
        self.stop_rkipc()
        return self.start_rkipc()

    def status(self):
        rc, out, _ = self.run(self.ENV + "echo uptime: $(cat /proc/uptime | cut -d' ' -f1) s; "
                              "echo factory: $(readlink -f /tmp/rkipc-factory-config.ini); "
                              "echo --- /userdata/rkipc.ini:; grep -E "
                              "'^(output_data_type|exposure_mode|exposure_time|night_to_day|max_rate) ' "
                              "/userdata/rkipc.ini; "
                              "echo --- rkipc:; pidof rkipc; command -v rkipc; "
                              "ls -l /oem/usr/bin/rkipc 2>&1; echo ---; "
                              "tail -n 40 /tmp/rkipc-meteor.log 2>&1; echo ---; "
                              "free 2>/dev/null | head -3; dmesg | tail -n 15; "
                              "if [ -f %s ]; then echo --- day/night:; "
                              "echo clock: $(date -u) UTC, synced: "
                              "$([ -f %s ] && echo yes || echo no); "
                              "echo mode: $(cat /tmp/meteorcam.mode 2>/dev/null); "
                              "tail -n 15 /tmp/meteorcam.log 2>&1; fi"
                              % (DAYNIGHT_INIT, DAYNIGHT_TIMEOK))
        return out

    # ---- day/night switching ----
    def daynight_installed(self):
        return self.exists(DAYNIGHT_INIT)

    def daynight_location(self):
        """(lat, lon, angle, day_exposure or None, day_gain or None) from a previous install,
        or None."""
        rc, out, _ = self.run("cat %s/location 2>/dev/null" % DAYNIGHT_DIR)
        parts = out.split()
        try:
            return (float(parts[0]), float(parts[1]), float(parts[2]),
                    parts[3] if len(parts) > 3 else None,
                    int(parts[4]) if len(parts) > 4 else None)
        except (IndexError, ValueError):
            return None

    def daynight_stop(self):
        self.run("[ -x %s ] && %s stop </dev/null >/dev/null 2>&1; exit 0"
                 % (DAYNIGHT_INIT, DAYNIGHT_INIT))

    def daynight_start(self):
        self.run("%s start </dev/null >/dev/null 2>&1" % DAYNIGHT_INIT)

    def daynight_install(self, day_text, night_text, sched_text, location):
        self.run("mkdir -p %s" % DAYNIGHT_DIR)
        self.write(DAYNIGHT_DIR + "/meteorcam.sh", BOARD_SCRIPT)
        self.write(DAYNIGHT_DIR + "/day.ini", day_text)
        self.write(DAYNIGHT_DIR + "/night.ini", night_text)
        self.write(DAYNIGHT_DIR + "/schedule.txt", sched_text)
        self.write(DAYNIGHT_DIR + "/location", "%.6f %.6f %.2f %s %d\n" % location)
        self.write(DAYNIGHT_INIT, INIT_SCRIPT)
        self.run("chmod 755 %s %s/meteorcam.sh" % (DAYNIGHT_INIT, DAYNIGHT_DIR))

    def daynight_uninstall(self):
        self.daynight_stop()
        self.run("rm -f %s; rm -rf %s; sync" % (DAYNIGHT_INIT, DAYNIGHT_DIR))

    def sync_clock_from_pc(self):
        """Sets the board's clock from the PC if they differ by > 30 s. Returns the difference, s."""
        rc, out, _ = self.run("date +%s")
        try:
            offset = int(out.strip()) - time.time()
        except ValueError:
            offset = 0.0
        if abs(offset) > 30:
            now = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            self.run("date -u -s '%s' >/dev/null" % now)
        self.run("touch %s" % DAYNIGHT_TIMEOK)
        return offset

    def close(self):
        self.ssh.close()


# --------------------------------------------------------------------------

def find_factory_ini(board, forced=None):
    if forced:
        return forced
    rc, out, _ = board.run("readlink -f %s 2>/dev/null" % FACTORY_LINK)
    path = out.strip()
    if rc == 0 and path and path != FACTORY_LINK and board.exists(path):
        return path
    if board.exists(FALLBACK_FACTORY):
        return FALLBACK_FACTORY
    return None


def save_local_backup(host, name, text):
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "luckfox_backups")
    if not os.path.isdir(folder):
        os.makedirs(folder)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(folder, "%s_%s_%s" % (host.replace(":", "_"), stamp, name))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path


def ask_yes(question):
    try:
        ans = input(question + " [y/N]: ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes", "т", "так", "д", "да")


def print_status(board):
    print("\n===== board status (rkipc / log / memory / dmesg) =====")
    print(board.status())
    print("=" * 60)


def do_restore(board, factory, reboot=False):
    orig = factory + ".orig"
    if not board.exists(orig):
        print("There is no backup %s on the board - nothing to restore." % orig)
        return 1
    if not board.make_writable(factory):
        print("Directory %s is read-only." % os.path.dirname(factory))
        return 1
    if not reboot:
        board.stop_rkipc()
    rc, _, err = board.run("cp -f '%s' '%s' && cp -f '%s' '%s' && sync"
                           % (orig, factory, orig, USERDATA_INI))
    if rc != 0:
        print("Restore failed: " + err.strip())
        return 1
    print("Factory settings restored.")
    if reboot:
        reboot_board(board)
        return 0
    print("Starting rkipc...")
    if board.start_rkipc():
        print("rkipc is running.")
        return 0
    print_status(board)
    print("rkipc did not start. Try: python luckfox_meteor_setup.py --restore --reboot")
    return 1


def reboot_board(board):
    print("Rebooting the board...")
    try:
        board.run("sync; reboot", timeout=10)
    except Exception:  # noqa - the connection drops during the reboot
        pass
    print("Wait ~40 seconds, then check: python meteor_detect.py --preview")


def main():
    p = argparse.ArgumentParser(description="Set up a Luckfox Pico as a meteor camera")
    p.add_argument("--host", default="192.168.0.106")
    p.add_argument("--user", default="root")
    p.add_argument("--password", default="luckfox")
    p.add_argument("--port", type=int, default=22)
    p.add_argument("--fps", type=int, default=25, help="frames per second (default 25)")
    p.add_argument("--exposure", default="1/25",
                   help="exposure time, e.g. 1/25 (no longer than 1/fps)")
    p.add_argument("--gain", type=int, default=32,
                   help="gain 1..100. NOTE: because of a bug in rkipc, manual gain has no effect; "
                        "it stays automatic")
    p.add_argument("--bitrate", type=int, default=6144,
                   help="max. bitrate of the main stream, kbit/s (default 6144 - the rkipc maximum)")
    p.add_argument("--resolution", default="1280x720",
                   choices=["2304x1296", "1920x1080", "1280x720"],
                   help="resolution of the main stream (default 1280x720: easier on the PC, "
                        "less noise per pixel)")
    p.add_argument("--sharpness", type=int, default=50,
                   help="sharpening 0..100 (default 50 = factory; 0 = off)")
    p.add_argument("--spatial-nr", type=int, default=50,
                   help="spatial noise reduction 0..100 (50 = factory). Higher - less "
                        "grain, but slightly softer")
    p.add_argument("--temporal-nr", type=int, default=50,
                   help="temporal noise reduction 0..100 (50 = factory). Higher - less noise, "
                        "but faint fast meteors get dimmer")
    p.add_argument("--station",
                   help="station name shown before the date and time on the video, e.g. UA0005 "
                        "(kept from the board's config if not given; --station \"\" removes it)")
    p.add_argument("--no-osd", dest="osd", action="store_false",
                   help="do not draw the date and time on the video")
    p.add_argument("--rotate", type=int, default=0, choices=[0, 180],
                   help="rotate the picture on the board, degrees (180 for a camera mounted upside down)")
    p.add_argument("--record-sd", action="store_true",
                   help="the board records video to microSD (/mnt/sdcard) itself, 5-minute files")
    p.add_argument("--daynight", action="store_true",
                   help="normal picture by day, meteor mode at night (--lat and --lon are needed "
                        "the first time)")
    p.add_argument("--lat", type=float, help="latitude of the site, degrees (north +), e.g. 50.45")
    p.add_argument("--lon", type=float, help="longitude of the site, degrees (east +), e.g. 30.52")
    p.add_argument("--sun-angle", type=float,
                   help="meteor mode when the sun is below this angle, degrees (default -6)")
    p.add_argument("--day-exposure",
                   help="exposure time by day (default 1/1000, with the gain kept low: see --day-gain) "
                        "or auto - the factory auto-exposure (white frame in sunshine: it cannot "
                        "go below 1/100 s). Remembered on the board")
    p.add_argument("--day-gain", type=int,
                   help="sensor gain kept by day, %d (1x) .. 99614 (default %d, the lowest: rkipc "
                        "sometimes leaves it far too high, giving a white picture). 0 = do not pin. "
                        "Not used with --day-exposure auto. Remembered on the board"
                        % (DEFAULT_DAY_GAIN, DEFAULT_DAY_GAIN))
    p.add_argument("--daynight-off", action="store_true",
                   help="turn off day/night switching (camera stays in meteor mode)")
    p.add_argument("--sync-time", action="store_true",
                   help="set the board's clock from the PC (if the board has no internet)")
    p.add_argument("--factory-ini", help="give the factory ini on the board by hand")
    p.add_argument("--restore", action="store_true", help="restore the factory settings")
    p.add_argument("--status", action="store_true", help="show rkipc status and the log")
    p.add_argument("--dry-run", action="store_true", help="only show the changes")
    p.add_argument("--reboot", action="store_true",
                   help="reboot the board instead of restarting rkipc")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    args = p.parse_args()
    if args.day_gain is not None and args.day_gain != 0 and not 128 <= args.day_gain <= 99614:
        p.error("--day-gain must be 0 (do not pin) or 128..99614")

    if args.fps < 1 or args.fps > 30:
        p.error("--fps must be between 1 and 30")
    if not 1 <= args.gain <= 100:
        p.error("--gain must be between 1 and 100")
    for name in ("sharpness", "spatial_nr", "temporal_nr"):
        if not 0 <= getattr(args, name) <= 100:
            p.error("--%s must be between 0 and 100" % name.replace("_", "-"))
    if (args.lat is None) != (args.lon is None):
        p.error("--lat and --lon must be given together")
    if args.lat is not None and not (-90 <= args.lat <= 90 and -180 <= args.lon <= 180):
        p.error("--lat must be between -90 and 90, --lon between -180 and 180")
    if args.sun_angle is not None and not -18 <= args.sun_angle <= 0:
        p.error("--sun-angle must be between -18 and 0")
    if args.station and (len(args.station) > 16 or not all(33 <= ord(c) < 127 for c in args.station)):
        p.error("--station must be up to 16 Latin letters, digits or symbols, without spaces")
    if args.daynight and args.daynight_off:
        p.error("--daynight and --daynight-off cannot be used together")

    print("Connecting to %s@%s ..." % (args.user, args.host))
    try:
        board = Board(args.host, args.user, args.password, args.port)
    except Exception as e:  # noqa
        print("Could not connect: %s" % e)
        print("Check the IP (ping %s), the login/password and that the board is on the network." % args.host)
        return 1

    try:
        if not board.exists(USERDATA_INI):
            print("The board has no %s - the camera was not recognised or rkipc never started.\n"
                  "Check the camera ribbon cable (metal contacts as in the Luckfox instructions) "
                  "and reboot the board." % USERDATA_INI)
            return 1

        factory = find_factory_ini(board, args.factory_ini)
        if not factory:
            print("Could not find the factory ini. Give it with: --factory-ini /oem/usr/share/rkipc-XXX.ini")
            return 1
        print("Factory config: " + factory)

        if args.status:
            print_status(board)
            return 0

        installed = board.daynight_installed()

        if args.sync_time:
            off = board.sync_clock_from_pc()
            print("The board's clock was %s by %.0f s - %s." % (
                "fast" if off > 0 else "slow", abs(off),
                "corrected" if abs(off) > 30 else "no correction needed"))
            return 0

        if args.restore:
            if installed:
                board.daynight_uninstall()
                print("Day/night switching turned off.")
            return do_restore(board, factory, args.reboot)

        daynight = (args.daynight or installed) and not args.daynight_off
        events = None
        if daynight:
            stored = board.daynight_location()
            lat, lon = args.lat, args.lon
            if lat is None:
                if not stored:
                    print("For day/night switching, give your location: --lat 50.45 --lon 30.52 "
                          "(latitude and longitude, rounding to 0.1° is fine).")
                    return 1
                lat, lon = stored[0], stored[1]
            angle = args.sun_angle
            if angle is None:
                angle = stored[2] if stored else DEFAULT_SUN_ANGLE
            if args.day_exposure is None and stored and stored[3]:
                args.day_exposure = stored[3]
            if args.day_gain is None and stored and stored[4] is not None:
                args.day_gain = stored[4]
            events = sun_schedule(lat, lon, angle, time.time() - 86400, DAYNIGHT_DAYS)
        if args.day_exposure is None:
            args.day_exposure = DEFAULT_DAY_EXPOSURE
        if args.day_gain is None:
            args.day_gain = DEFAULT_DAY_GAIN
        if args.day_exposure == "auto":
            args.day_gain = 0               # automatic exposure sets the gain itself

        orig = factory + ".orig"
        # start from the original if the script has been run before
        base_path = orig if board.exists(orig) else factory
        original = board.read(base_path)
        if args.station is None:
            # keep the station name already shown on the video
            current_cfg = board.read(factory)
            if ini_get(current_cfg, "osd.0", "enabled") == "1":
                args.station = ini_get(current_cfg, "osd.0", "display_text") or ""
            else:
                args.station = ""
        night_text = build_ini(original, meteor_settings(args))
        day_text = build_ini(original, day_settings(args))
        # after boot the board uses the factory config; with day/night switching this
        # is the day profile (safe while the clock is not synced yet)
        new_text = day_text if daynight else night_text

        current = board.read(factory)
        diff = list(difflib.unified_diff(current.splitlines(), new_text.splitlines(),
                                         "now", "after", lineterm="", n=0))
        if not diff:
            print("Settings already applied, nothing to change.")
        else:
            print("\nChanges to the factory config%s:" %
                  (" (day profile - the board boots with it)" if daynight else ""))
            for d in diff:
                if not d.startswith(("---", "+++")):
                    print("  " + d)
        if daynight:
            print("\nDay/night switching: %.2f, %.2f; meteor mode when the sun is below %.1f°."
                  % (lat, lon, angle))
            print("Day picture: exposure %s, %s." % (
                args.day_exposure, "sensor gain kept at %d" % args.day_gain if args.day_gain
                else "gain not pinned"))
            print(describe_schedule(events, time.time()))
        elif installed:
            print("\nDay/night switching will be turned off; the camera stays in meteor mode.")
        if args.dry_run:
            return 0

        if args.record_sd and board.run("mount | grep -q /mnt/sdcard")[0] != 0:
            print("\nWARNING: microSD is not mounted at /mnt/sdcard - recording will not work "
                  "until you insert a card.")

        if (diff or daynight or installed) and not args.yes and not ask_yes("\nApply these changes?"):
            print("Cancelled.")
            return 0

        # so that the script on the board does not restart rkipc at the same time as us
        if installed:
            board.daynight_stop()
        if installed and not daynight:
            board.daynight_uninstall()
            print("Day/night switching removed from the board.")

        if diff:
            print("Local copy: " + save_local_backup(args.host, "factory.ini", current))
            print("Local copy: " + save_local_backup(
                args.host, "userdata.ini", board.read(USERDATA_INI)))

            if not board.make_writable(factory):
                print("\nDirectory %s is read-only. Writing only %s -\n"
                      "the settings will last until the board reboots." %
                      (os.path.dirname(factory), USERDATA_INI))
                args.reboot = False
            else:
                if not board.exists(orig):
                    rc, _, err = board.run("cp -f '%s' '%s'" % (factory, orig))
                    if rc != 0:
                        print("Could not make a backup on the board: " + err.strip())
                        return 1
                    print("Backup on the board: " + orig)
                board.write(factory, new_text)
                print("Factory config updated (applies after every reboot).")

        if daynight:
            board.run("mkdir -p %s" % DAYNIGHT_DIR)
            if not (board.make_writable(DAYNIGHT_INIT) and
                    board.make_writable(DAYNIGHT_DIR + "/meteorcam.sh")):
                print("Could not write %s or %s/ - day/night switching not installed."
                      % (DAYNIGHT_INIT, DAYNIGHT_DIR))
                return 1
            off = board.sync_clock_from_pc()
            if abs(off) > 30:
                print("The board's clock was %s by %.0f s - corrected from the PC." %
                      ("fast" if off > 0 else "slow", abs(off)))
            board.daynight_install(day_text, night_text, schedule_text(events, lat, lon, angle),
                                   (lat, lon, angle, args.day_exposure, args.day_gain))
            print("Day/night switching installed (%s, %s/)." % (DAYNIGHT_INIT, DAYNIGHT_DIR))

        if args.reboot:
            # at boot the board copies the factory config to /userdata by itself
            reboot_board(board)
            return 0

        # the profile needed right now
        live_text = night_text
        if daynight and mode_at(events, time.time()) == "day":
            live_text = day_text

        # rkipc overwrites /userdata/rkipc.ini when it stops, so stop it first
        print("Stopping rkipc...")
        if not board.stop_rkipc():
            print("rkipc will not stop. Reboot the board: python luckfox_meteor_setup.py --reboot")
            return 1
        board.write(USERDATA_INI, live_text)
        print("Config written. Starting rkipc...")
        ok = board.start_rkipc()
        if daynight:
            board.daynight_start()
        if ok:
            print("rkipc is running.")
        else:
            print_status(board)
            print("rkipc did not start. The simplest fix is to reboot the board:\n"
                  "  python luckfox_meteor_setup.py --reboot\n"
                  "If there is still no picture after that, restore the factory settings:\n"
                  "  python luckfox_meteor_setup.py --restore --reboot")
            return 1

        check = board.read(USERDATA_INI)
        if "H.264" not in check:
            print("WARNING: after rkipc started, the config does not contain the new settings. "
                  "Reboot the board: python luckfox_meteor_setup.py --reboot")

        print("\nDone. Video streams:")
        print("  main:   rtsp://%s/live/0" % args.host)
        print("  small:  rtsp://%s/live/1" % args.host)
        if daynight:
            print("The camera switches between day and meteor mode by itself. "
                  "Switching log: python luckfox_meteor_setup.py --status")
        print("Check the picture: python meteor_detect.py --preview")
        return 0
    finally:
        board.close()


if __name__ == "__main__":
    sys.exit(main())
