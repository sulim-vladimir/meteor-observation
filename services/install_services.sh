#!/bin/sh
# Installs the meteor detector and the web page as systemd user services (Linux), so they
# start when you log in and restart if they stop. No admin rights needed.
#
#   sh services/install_services.sh             # install (or update) and start both
#   sh services/install_services.sh --remove    # stop and remove both
#
# Logs:    journalctl --user -u meteor-detect -f      (and -u meteor-web)
# Control: systemctl --user status|restart|stop meteor-detect   (or meteor-web)
#
# Extra options for the detector or the web page go in ~/.config/meteor-observation.env:
#   DETECT_OPTS=--station UA0005
#   WEB_OPTS=--readonly
set -e

REPO=$(cd "$(dirname "$0")/.." && pwd)
UNITS="$HOME/.config/systemd/user"
PYTHON=$(command -v python3)

if [ "$1" = "--remove" ]; then
    systemctl --user disable --now meteor-detect.service meteor-web.service 2>/dev/null || true
    rm -f "$UNITS/meteor-detect.service" "$UNITS/meteor-web.service"
    systemctl --user daemon-reload
    echo "Removed."
    exit 0
fi

mkdir -p "$UNITS"

cat >"$UNITS/meteor-detect.service" <<UNIT
[Unit]
Description=Meteor detector (meteor_detect.py)
After=network-online.target

[Service]
WorkingDirectory=$REPO
EnvironmentFile=-%h/.config/meteor-observation.env
# systemd-inhibit keeps the laptop awake (lid closed or idle) while the detector runs
ExecStart=/usr/bin/systemd-inhibit --what=handle-lid-switch:sleep --why="Meteor detector" \\
    $PYTHON -u $REPO/meteor_detect.py \$DETECT_OPTS
KillSignal=SIGINT
TimeoutStopSec=20
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
UNIT

cat >"$UNITS/meteor-web.service" <<UNIT
[Unit]
Description=Meteor detections web page (web_server.py)
After=network-online.target

[Service]
WorkingDirectory=$REPO
EnvironmentFile=-%h/.config/meteor-observation.env
ExecStart=$PYTHON -u $REPO/web_server.py \$WEB_OPTS
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable meteor-detect.service meteor-web.service
systemctl --user restart meteor-detect.service meteor-web.service
sleep 3
systemctl --user --no-pager --lines=0 status meteor-detect.service meteor-web.service || true
echo
echo "Installed. They start whenever you log in."
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]; then
    echo "To have them start at boot, before anyone logs in, run once:"
    echo "  sudo loginctl enable-linger $USER"
fi
