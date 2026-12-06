#!/bin/sh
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
#   meteorcam.sh load FILE     - restart rkipc with another config, e.g. to try settings from the
#                                web page; the next switch (or "switch") brings back the profile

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
    restart_with "$DIR/$1.ini"
}

restart_with() {
    # rkipc writes its settings to $INI when it exits, so stop it first
    killall rkipc 2>/dev/null
    i=0
    while pidof rkipc >/dev/null 2>&1 && [ $i -lt 20 ]; do sleep 1; i=$((i + 1)); done
    pidof rkipc >/dev/null 2>&1 && killall -9 rkipc 2>/dev/null
    sleep 1
    cp -f "$1" "$INI.tmp" && mv -f "$INI.tmp" "$INI" && sync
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

if [ "$1" = load ]; then
    [ -f "$2" ] || { echo "No such file: $2"; exit 1; }
    log "trying settings from $2"
    restart_with "$2"
    sleep 10
    pin_gain
    exit 0
fi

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
