# Meteor camera on Luckfox Pico

Scripts that turn a **Luckfox Pico** board (Plus, Pro or Max) with an **SC3336** camera into a meteor camera:

| Script | Runs on | What it does |
|---|---|---|
| `luckfox_meteor_setup.py` | your PC | Connects to the board over SSH and changes its camera settings for night-sky video: manual exposure, night mode, the date and time in UTC on the video, H.264 stream. It can also make the camera switch by itself between a normal day picture and meteor mode at night. |
| `snapshots.py` | your PC | Saves a picture from the stream at a regular interval (once a minute by default), for example for a time-lapse. It can run alongside the detector. |
| `meteor_detect.py` | your PC | Watches the board's RTSP video stream (or any camera, video file or folder of videos), detects meteors and saves an image, a short clip and a CSV row for each one. |
| `web_server.py` | your PC | A web page for reviewing detections, with live video and the camera's status. |
| `board/` | the board | The day/night switching script and its boot script. `luckfox_meteor_setup.py` uploads them; edit them here and run the setup again to update the board. |
| `services/` | your PC (Linux) | Runs the detector and the web page permanently as services. |

The Python scripts run on Windows 7 or later and on Linux, with Python 3.8 or later.

## Contents

- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Setting up the camera](#setting-up-the-camera-luckfox_meteor_setuppy)
- [Day/night switching](#daynight-switching)
- [Detecting meteors](#detecting-meteors-meteor_detectpy)
- [Tuning the detector](#tuning-the-detector)
- [Taking pictures regularly](#taking-pictures-regularly-snapshotspy)
- [Browsing detections in a web browser](#browsing-detections-in-a-web-browser-web_serverpy)
- [Running everything permanently](#running-everything-permanently-linux)
- [After a reinstall](#after-a-reinstall)
- [Troubleshooting](#troubleshooting)

## Requirements

**Hardware:** a Luckfox Pico Plus, Pro or Max with an SC3336 camera, connected to your local network. The board's default address is `192.168.0.106`, with login `root` and password `luckfox`.

**Python packages:** the versions below are the last ones that still work on Windows 7 with Python 3.8. On a newer system, you can install the current versions without the version numbers.

```bash
# for luckfox_meteor_setup.py
pip install paramiko==2.12.0 cryptography==3.3.2 bcrypt==3.2.2 pynacl==1.5.0

# for meteor_detect.py
pip install numpy==1.24.4 opencv-python==4.5.5.64
```

## Quick start

```bash
# 1. Set up the camera: a normal picture by day, meteor mode at night.
#    Use your own latitude and longitude (north and east are positive).
python luckfox_meteor_setup.py --daynight --lat 50.45 --lon 30.52

# 2. Check the picture and set the focus
python meteor_detect.py --preview

# 3. Leave the detector running: it pauses by day and works at night
python meteor_detect.py
```

If you want the camera in meteor mode around the clock, leave out `--daynight` and its location in step 1.

Meteors are saved to the `meteors/` folder.

## Setting up the camera (`luckfox_meteor_setup.py`)

The board's video service, `rkipc`, ships with settings meant for a daytime security camera. This script connects over SSH, edits the `rkipc` config file and restarts the service.

### What it changes

- **Exposure:** set to manual, 1/25 s at 25 frames per second.
- **Night mode:** black-and-white image, with the IR-cut filter moved out of the way if the camera has one.
- **HDR, WDR, highlight compensation and dehaze:** all turned off.
- **Sharpness and noise reduction:** left at the factory level of 50%. You can change them with options.
- **Date and time on the video:** in UTC, small white text at the bottom-left, optionally after a station name, for example `UA0005 2026-12-05  17:01:43 UTC`. The board has no time zone set, so its clock shows UTC. The detector ignores that corner, because the digits change every second.
- **`rkipc`'s built-in time sync:** turned off. It queries a server in China every minute and sets the board's clock 8 hours fast. With day/night switching, the board's clock is kept correct by a proper NTP sync instead.
- **Main stream:** H.264, 1280×720, 6 Mbit/s.
- **Rotation (optional):** `--rotate 180` turns the picture 180° on the board, for a camera mounted upside down.
- **Optional:** the board records video to its microSD card itself (`--record-sd`).

> **Gain:** a bug in `rkipc` keeps gain on automatic, so the `--gain` option has no effect at the moment.

### Usage

```bash
python luckfox_meteor_setup.py                    # show the changes, ask, then apply them
python luckfox_meteor_setup.py --dry-run          # only show the changes
python luckfox_meteor_setup.py -y                 # apply without asking
python luckfox_meteor_setup.py --reboot           # apply, then reboot the board instead of restarting rkipc
python luckfox_meteor_setup.py --status           # show rkipc status, its log, memory and dmesg
python luckfox_meteor_setup.py --restore          # put the factory settings back
python luckfox_meteor_setup.py --restore --reboot # same, then reboot the board
```

If the board has a different address or login, add `--host 192.168.1.50 --user root --password luckfox`.

### Options

| Option | Default | Meaning |
|---|---|---|
| `--host`, `--user`, `--password`, `--port` | `192.168.0.106`, `root`, `luckfox`, `22` | SSH connection to the board |
| `--fps` | `25` | Frames per second, from 1 to 30 |
| `--exposure` | `1/25` | Exposure time. It must not be longer than 1/fps. |
| `--resolution` | `1280x720` | Choose `2304x1296`, `1920x1080` or `1280x720`. Lower resolutions are easier on an old PC and have less noise per pixel. |
| `--bitrate` | `6144` | Maximum bitrate in kbit/s. 6144 is the highest `rkipc` allows. |
| `--sharpness` | kept | Sharpening from 0 to 100. 0 turns it off; 50 is the factory value. |
| `--spatial-nr` | kept | Spatial noise reduction from 0 to 100. Higher values give less grain and a slightly softer image. |
| `--temporal-nr` | kept | Temporal noise reduction from 0 to 100. Higher values give less noise, but faint fast meteors get dimmer and leave a trail. |

Given on the command line, these three apply to both the day and the night profile. Without them, each profile keeps its current values, for example ones you set in the web page (50 the first time).
| `--gain` | `32` | Gain from 1 to 100. This has no effect at the moment (see the note above). |
| `--station` | | Station name shown before the date and time on the video, up to 16 characters without spaces, for example `UA0005`. Later runs keep it; `--station ""` removes it. |
| `--no-osd` | | Don't draw the date and time on the video. The text is white at night and dark blue by day, when white would disappear against sunlit buildings. |
| `--rotate` | `0` | Rotate the picture on the board: `0` or `180`. The ISP does this, so it costs nothing. |
| `--record-sd` | off | The board records 5-minute MP4 files to `/mnt/sdcard` |
| `--daynight` | | Turn on [day/night switching](#daynight-switching). The first time, `--lat` and `--lon` are also needed. |
| `--lat`, `--lon` | | Your location in degrees. North and east are positive, and rounding to 0.1° is fine. |
| `--sun-angle` | `-6` | Meteor mode starts when the sun is this many degrees below the horizon. -6 is the end of civil twilight; -12 waits for a darker sky. |
| `--day-exposure` | `1/1000` | Exposure time in day mode, or `auto` for the factory auto-exposure. The board remembers the choice, so later runs keep it. |
| `--day-gain` | `128` | Sensor gain the board keeps in day mode: from `128` (1×, the lowest) up to `99614`, or `0` to leave the gain to `rkipc`. Not used with `--day-exposure auto`. The board remembers the choice. |
| `--daynight-off` | | Remove day/night switching, so the camera stays in meteor mode |
| `--sync-time` | | Set the board's clock from the PC. Use this if the board has no internet. |
| `--factory-ini` | auto | Path to the factory config on the board, if it cannot be found automatically |
| `--dry-run` | | Show the changes without applying them |
| `-y`, `--yes` | | Apply without asking for confirmation |
| `--reboot` | | Reboot the board instead of restarting `rkipc` |
| `--status` | | Print diagnostic information and exit |
| `--restore` | | Put back the factory config |

### Why the factory file is edited and how the backups work

At every boot, the board copies its factory config (`/oem/usr/share/rkipc-*.ini`) over `/userdata/rkipc.ini`. For the new settings to survive a reboot, the script edits the factory file itself. To make this safe:

- Before the first change, it makes a backup on the board, next to the original: `<factory file>.orig`. Later runs always start again from this original, so running the script more than once is safe.
- Before every change, it saves copies of both config files to `luckfox_backups/` next to the script on your PC.
- `--restore` copies the `.orig` backup back into place.

If the board's file system is read-only, the script writes only `/userdata/rkipc.ini`. In that case the settings last until the next reboot.

When it finishes, the script prints the stream addresses:

- Main stream: `rtsp://<host>/live/0`
- Small stream: `rtsp://<host>/live/1`

## Day/night switching

In meteor mode, a fixed 1/25 s exposure gives a white frame in daylight. With `--daynight`, the camera instead streams a normal colour picture by day and switches itself to meteor mode once the sun is 6° below the horizon:

```bash
python luckfox_meteor_setup.py --daynight --lat 50.45 --lon 30.52   # turn on (use your own location)
python luckfox_meteor_setup.py --status                             # current mode, clock and switching log
python luckfox_meteor_setup.py --daynight-off                       # turn off: meteor mode around the clock
```

The setup script prints the upcoming switch times so you can check them. To change other settings later (such as `--sharpness`), run the script again with the new options. It keeps the location and updates both the day and night settings.

### How it works

- **The PC works out the schedule.** The setup script calculates the sun's position for your location and saves every switch time for the next 3 years. Run the setup script again before the schedule runs out; the board stays in day mode once it has.
- **The board only compares times.** A small shell script on the board checks the schedule once a minute. When it is time to switch, it restarts `rkipc` with the day or night settings, which interrupts the video for about 5 seconds. This avoids running Python on the board, because the Luckfox Pico Plus has only about 9 MB of free memory.
- **The board's clock comes from the internet.** The board has no battery-backed clock, so after each boot the script sets the time over NTP and resyncs every 6 hours. It stops the board's own `ntpd` service for this, because that service holds the NTP port. Until the first sync, it doesn't switch, and the camera stays in day mode, which is how it boots. If the board has no internet access, run `python luckfox_meteor_setup.py --sync-time` after each boot to set its clock from your PC.
- **Day mode uses a fixed exposure and a fixed, low gain.** The factory auto-exposure never goes shorter than 1/100 s, because of the 50 Hz anti-flicker setting that `rkipc` always applies. On a sunny day that gives a completely white frame: in a test on 6 December 2026, auto-exposure settled at 1/100 s with the lowest gain, and 99.9% of the pixels were saturated. So day mode uses a manual exposure, `1/1000` by default.
- **The switching script keeps the gain low.** With a manual exposure, `rkipc` picks a sensor gain when it starts and doesn't adapt it afterwards. When day mode starts before sunrise, that gain is far too high (1280 was seen), and the picture stays white all day. So in day mode the switching script checks the gain once a minute and sets it back to 128 (1×, the lowest), logging each correction. Choose another value with `--day-gain`, or `0` to turn this off.
- **The day picture doesn't adapt to the light.** 1/1000 s at the lowest gain suits a sunny day, though part of a bright blue sky still clips. On a dull day the picture is darker. Try `--day-exposure 1/500` for a brighter picture or `1/2000` for a darker one. `--day-exposure auto` is still available (without gain pinning); it works in dim light but gives a white frame in sunshine. The board remembers these choices, so later runs of the setup script keep them.

### Files on the board

| Path | Contents |
|---|---|
| `/etc/init.d/S98meteorcam` | Starts the switching script at boot (from `board/S98meteorcam`) |
| `/oem/meteorcam/meteorcam.sh` | The switching script, from `board/meteorcam.sh` in this repository. `meteorcam.sh switch day` or `switch night` switches by hand; the schedule takes over again within a minute. |
| `/oem/meteorcam/day.ini`, `night.ini` | The full `rkipc` settings for each mode |
| `/oem/meteorcam/schedule.txt` | Switch times: a Unix time and a mode on each line |
| `/oem/meteorcam/location` | Latitude, longitude, sun angle, day exposure and day gain, so later runs of the setup script can keep them |
| `/tmp/meteorcam.log` | Switching log, shown by `--status` |

`--restore` and `--daynight-off` remove all of these files.

## Detecting meteors (`meteor_detect.py`)

### How it works

1. For every pixel, the script keeps track of the background brightness and the noise level.
2. Pixels that suddenly become brighter than the background are grouped into an "event".
3. Two tests then decide whether the event is saved; by default, passing either one is enough:
   - **The original test** follows the brightest spot in each frame. It passes if the spot moves forward along a straight line, fast enough but never jumping more than `--max-step` pixels between frames, and the event lasts between 3 frames and a few seconds.
   - **The steady-track test** follows only the *new* light in each frame: the moving head of a meteor, not the glowing trail it can leave behind. It passes if one spot moves smoothly in a straight line for at least 5 frames, with no sudden jumps or turns. Flickering lit windows and noise don't do that.

   On the evening of 6 December 2026 (overcast, people switching lights on), the original test saved 118 false detections in two hours: in a few frames, the brightest spot jumped between windows hundreds of pixels apart that happened to line up. The step limit and the forward-only rule now reject that.

   The two tests catch different things. On the night of 5 December 2026, the original test let through dozens of flickering windows and nearly missed the one real meteor (its fading trail made the track look less straight), while the steady-track test found the meteor and rejected everything else. `--strict` saves only what passes the steady-track test; it gives far fewer false detections, but use it only once you trust it on your own sky.

The steady-track test also measures how long the meteor itself was moving, so the duration in `meteors.csv` and on `*_mark.jpg` doesn't include the trail. The `track_frames` column says how many frames of steady motion were found: a high number means a real moving object, 0–4 means the event was saved only by the original test.

Planes and satellites are slower and last longer, and twinkling stars do not move in a straight line, so these are rejected. If a large part of the frame changes at once (clouds, car headlights, a flash), the frame is ignored.

**Day pause:** meteor mode gives a black-and-white picture and day mode gives a colour one. When the picture is in colour, the detector stops analysing it. On a live stream it disconnects and checks again every minute; in video files it skips the colour frames. For a camera that is in colour at night, turn this off with `--no-day-pause`.

### Modes

**Preview: point the camera and set the focus**

```bash
python meteor_detect.py --preview
```

This opens a window showing the image size, the codec, the display frame rate, the brightness, a **sharpness** value for the centre of the frame and the camera mode (`DAY` or `NIGHT`). Turn the lens until the sharpness value is as high as you can get it. Keys:

- `z`: switch between the full frame and the centre at 1:1 scale
- `s`: save a snapshot (`snapshot_YYYYMMDD_HHMMSS.png`)
- `q` or `Esc`: quit

**Live: watch the stream**

```bash
python meteor_detect.py                                  # default stream rtsp://192.168.0.106/live/0
python meteor_detect.py --start 17:00 --stop 07:00       # only at night; the window can cross midnight
python meteor_detect.py --source rtsp://192.168.1.50/live/0
python meteor_detect.py --show                           # also show a window with detected pixels in red
```

The script reconnects on its own if the stream drops, for example when the camera switches between day and night mode. It also reconnects if almost no frames arrive for 20 seconds, which is what happens after the computer wakes from sleep. It can't observe while the computer sleeps, though: see [Keeping a laptop awake](#keeping-a-laptop-awake). Every 10 minutes it prints how many meteors it has found so far. Press `Ctrl+C` to stop.

**Files: check recorded video**

```bash
python meteor_detect.py --source D:\video          # every video in a folder, including subfolders
python meteor_detect.py --source night.mp4         # a single file
```

Supported formats are `.mp4`, `.avi`, `.mkv`, `.mov`, `.ts`, `.flv`, `.h264` and `.h265`. Use this with recordings from the board's microSD card (`--record-sd`). Each file's time is worked out from its last-modified time minus its length, so the times are only as accurate as the file dates.

### Keeping a laptop awake

The detector can only watch while the computer is awake. On the night of 5 December 2026, closing the laptop's lid put it to sleep at 01:13, and the rest of the night was lost. Closing the lid is fine as long as sleep is blocked; the screen still switches off.

If you run the detector as a service with `services/install_services.sh`, this is already taken care of. Otherwise:

**Linux, only while the detector runs (recommended).** Start the detector through `systemd-inhibit`. While it runs, neither closing the lid nor being idle puts the laptop to sleep; once it stops, the normal settings apply again. No admin rights are needed.

```bash
systemd-inhibit --what=handle-lid-switch:sleep --why="Meteor detector" python meteor_detect.py
```

Check that it works with `systemd-inhibit --list` in another terminal: the detector should be listed.

**Linux, permanently.** Run `sudo nano /etc/systemd/logind.conf`, remove the `#` in front of these lines and set them to `ignore`, then reboot:

```ini
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
HandleLidSwitchDocked=ignore
```

On Ubuntu, also turn off *Settings → Power → Automatic Suspend*, so that the laptop doesn't sleep when idle either.

**Windows.** In *Power Options*, set *When I close the lid* to *Do nothing* and sleep to *Never* (when plugged in). Or from the command line:

```bat
powercfg /setacvalueindex scheme_current sub_buttons lidaction 0
powercfg /change standby-timeout-ac 0
powercfg /setactive scheme_current
```

Keep the laptop plugged in overnight; on battery it may still sleep when the battery runs low.

### Output

Everything is saved to the `--out` folder, which is `meteors/` by default. Each meteor gets files named by its **UTC** start time, for example `meteor_20261205_213004_517Z`:

| File | Contents |
|---|---|
| `*_stack.jpg` | All frames of the event combined, keeping the brightest value of each pixel |
| `*_mark.jpg` | The same image with the start (green circle) and end (red circle) of the track marked, plus the UTC time and duration in the top-left corner |
| `*.mp4` (or `*.avi`) | A clip from 1.5 s before the meteor to 1 s after it. The date and time come from the camera's overlay. |
| `meteors.csv` | One row per meteor: UTC and local time, duration, number of frames, track length and speed in pixels, start and end coordinates, file names, source and `track_frames` (frames of steady motion) |

### General options

| Option | Default | Meaning |
|---|---|---|
| `--source` | `rtsp://192.168.0.106/live/0` | An RTSP address, a video file or a folder |
| `--out` | `meteors` | Folder for the results |
| `--preview` | | Only show the picture |
| `--show` | | Show detected pixels in a window while running |
| `--flip` | | Rotate the frame 180°, for a camera mounted upside down |
| `--start`, `--stop` | | Observing window in `HH:MM` format. Both must be given. |
| `--mask` | `meteors/mask.png` if it exists | A black-and-white PNG: white areas are analysed, black areas are ignored. Use it to hide trees, street lights or buildings. Any size works, because it is scaled to fit the frame. The easiest way to make one is the *Mask* page of the web server. The detector reads the file again when it changes, so no restart is needed. |
| `--fps` | `25` | Frame rate to use if the source does not report one |
| `--proc-width` | `960` | The frame is scaled down to this width for analysis |
| `--pre`, `--post` | `1.5`, `1.0` | Seconds of clip to keep before and after the meteor |
| `--station` | | Station name written before the UTC time on the `_mark.jpg` images, for example `UA0005` |
| `--no-osd-mask` | | Also analyse the bottom-left corner. By default it's ignored, because the camera draws the date and time there. |
| `--no-day-pause` | | Analyse colour frames too. By default, a colour picture means the camera is in day mode and the detector waits. |
| `-v`, `--verbose` | | Print why each rejected event was rejected |

## Tuning the detector

Run with `-v` to see why events were rejected, and with `--show` to see which pixels trigger. The length and speed limits are set for an analysis width of 960 and scale with `--proc-width`.

| Option | Default | Meaning |
|---|---|---|
| `--sigma` | `5.0` | How far above the noise level a pixel must rise to count. Lower values are more sensitive but give more false alarms. |
| `--min-bright` | `10` | The smallest brightness rise above the background, on the 0–255 scale |
| `--min-area` | `2` | The smallest spot size, in pixels |
| `--min-pixels` | `4` | The smallest number of bright pixels in a frame |
| `--max-fraction` | `0.02` | If more than this share of the frame changes, the frame is ignored (clouds, headlights) |
| `--min-frames` | `3` | The shortest event, in frames (original test) |
| `--min-track` | `5` | The fewest frames of steady straight motion (steady-track test) |
| `--strict` | | Save only events that pass the steady-track test |
| `--max-step` | `60` | The largest move between two frames, in pixels at an analysis width of 960 (both tests). 60 is about 125° per second with the stock lens, faster than any meteor. |
| `--max-duration` | `4.0` | The longest event, in seconds |
| `--min-length` | `15` | The shortest track, in pixels |
| `--min-speed` | `1.5` | The lowest speed, in pixels per frame |
| `--bg-alpha` | `0.02` | How fast the background model adapts |

**Common adjustments**

- **Faint meteors are missed:** try `--sigma 4 --min-bright 6`.
- **Too many false detections:** check the `track_frames` column (or the steady track score in the web page). If your real meteors all have high values, use `--strict`. Also raise `--sigma`, and use `--mask` to hide trees, lamps and anything that moves.
- **Planes are detected as meteors:** lower `--max-duration` or raise `--min-speed`.

## Taking pictures regularly (`snapshots.py`)

`snapshots.py` saves a picture from the stream at a fixed interval. It uses the same packages as the detector and can run at the same time.

```bash
python snapshots.py                              # a picture once a minute
python snapshots.py --interval 300               # every 5 minutes
python snapshots.py --only night --stack 25      # night only; each picture averages 25 frames (1 s)
python snapshots.py --keep-days 14               # delete folders older than 14 days
```

The pictures show the camera's own date and time overlay. Pictures are saved as `snapshots/YYYY-MM-DD/YYYYMMDD_HHMMSS.jpg`, named by the planned time in local time. The first picture is taken as soon as the script starts, and is named by when it was taken. After that, once a minute means on the minute, which keeps a time-lapse evenly spaced. For intervals of 30 s or more, the script connects for each picture, so the PC isn't decoding video in between. Connecting and catching up with the live picture takes about 7 seconds, so it starts 8 seconds early and takes the picture at the planned time.

| Option | Default | Meaning |
|---|---|---|
| `--interval` | `60` | Seconds between pictures |
| `--only` | `all` | `day` saves only colour pictures (camera in day mode); `night` saves only black-and-white ones (meteor mode) |
| `--start`, `--stop` | | Time window in `HH:MM` format |
| `--stack` | `1` | Combine this many consecutive frames into one picture. `25` (1 s) gives much less noise at night. |
| `--stack-mode` | `mean` | `mean` averages the frames (less noise); `max` keeps the brightest value, so meteors and satellites stay visible |
| `--label` | | Also write the PC's capture time (UTC) at the top-left. Usually not needed, because the camera already shows the time. |
| `--station` | | Station name written before the time with `--label` |
| `--quality` | `92` | JPEG quality, 1–100 |
| `--keep-days` | `0` | Delete folders older than this many days. `0` keeps everything. |
| `--out` | `snapshots` | Folder for the pictures |
| `--source` | `rtsp://192.168.0.106/live/0` | Stream address |

At 1280×720, a picture is roughly 60–300 KB depending on the scene, so one a minute is about 85–430 MB a day. `--keep-days` stops the folder growing for ever.

## Browsing detections in a web browser (`web_server.py`)

`web_server.py` serves a page for reviewing what the detector saved. It uses the same packages as the detector, plus [ffmpeg](https://ffmpeg.org/) to make the clips playable in a browser (`sudo apt install ffmpeg` on Ubuntu). It can run at the same time as the detector.

```bash
python web_server.py                  # then open http://localhost:8642
python web_server.py --readonly       # view only: no marking or deleting
```

When it starts, it also prints the address to open from a phone or another computer on your network.

- **The list** groups detections by night, newest first. You can filter by *Not reviewed*, *Likely meteors*, *Meteors* and *Not meteors*.
- **Each detection** has a page with the clip, the marked picture and the data. Mark it with **M** (meteor) or **F** (not a meteor); the page then moves on to the next one, so reviewing a night is quick. **U** clears the mark, **Del** deletes, and the arrow keys go to the previous or next detection.
- **Steady track score:** for each clip, the server counts the most frames in a row in which one spot moves smoothly in a straight line. Real objects score high: the meteor of 5 December 2026 scored 24, while flickering windows and noise score 0–3. *Likely meteors* shows clips with 8 or more.
- **Deleting** moves the files to `meteors/trash/`, so a mistake can be undone by moving them back. *Delete all 'not a meteor'* does this for every detection of the night marked as not a meteor.
- **Live view** shows live video from the camera (about 5 frames per second, a few seconds behind), and below it the camera's status: mode, the exposure and gain the sensor is using right now, the board's clock, the settings, the next switch times and the switching log. Charts show the gain and exposure over the last 24 hours, with night mode shaded, so you can see, for example, which gain the camera chose for the night. The server reads all this from the board over SSH once a minute. The video is decoded only while someone is watching.
- **Mask** draws the areas the detector ignores, over a fresh picture from the camera. A *line* ignores everything below it (click along the rooftops); a *shape* ignores everything inside it (the window frame, a lamp). Dots show where the detections of the last 48 hours started and ended, so you can see what needs covering. *Save mask* writes `meteors/mask.png` (and `mask.json`, so the shapes can be edited later), and the running detector uses it within a minute.
- **Picture tuning** (on the Live view page) sets sharpness and spatial and temporal noise reduction. *Try now* applies the values at once, so you can compare them in the live video; they last until the next day/night switch. *Keep for night* and *Keep for day* save them in that profile on the board, and later runs of the setup script keep them. *Back to saved* undoes a test. Each change restarts the camera software, so the video and the detector pause for about 5 seconds. Judge night values at night, on stars and noise. Not shown with `--readonly`.

The marks are kept in `meteors/labels.json`. Converted videos, thumbnails, scores and the camera readings (`camera_history.csv`, kept for 14 days) are in `meteors/.web/`; that folder is safe to delete, and the server makes them again.

| Option | Default | Meaning |
|---|---|---|
| `--dir` | `meteors` | Folder with the detections |
| `--port` | `8642` | Port |
| `--host` | `0.0.0.0` | Address to listen on. The default accepts connections from your whole network; `127.0.0.1` allows this computer only. |
| `--readonly` | | View only: no marking or deleting |
| `--no-scores` | | Don't compute the steady track score |
| `--source` | `rtsp://192.168.0.106/live/0` | Camera stream for the live video |
| `--board` | `192.168.0.106` | Camera board to read the status from |
| `--board-user`, `--board-password` | `root`, `luckfox` | SSH login on the board |
| `--no-camera` | | Don't read or record the camera's status |

The server has no password. Anyone on your network can open it and, without `--readonly`, mark and delete detections. Don't make it reachable from the internet.

## Running everything permanently (Linux)

`services/install_services.sh` installs the detector and the web page as systemd user services. They start whenever you log in, restart by themselves if they stop, and the detector keeps the laptop awake while it runs (see [Keeping a laptop awake](#keeping-a-laptop-awake)). No admin rights are needed.

```bash
sh services/install_services.sh             # install (or update) and start both
sh services/install_services.sh --remove    # stop and remove both
```

Then open the web page at `http://localhost:8642`, or at the address of this computer from a phone.

| Task | Command |
|---|---|
| See what the detector is doing | `journalctl --user -u meteor-detect -f` |
| See the web server's messages | `journalctl --user -u meteor-web -f` |
| Status | `systemctl --user status meteor-detect meteor-web` |
| Restart after updating the code | `systemctl --user restart meteor-detect meteor-web` |
| Stop until the next login | `systemctl --user stop meteor-detect` |

Don't start `meteor_detect.py` by hand while the service runs, or every meteor is saved twice.

**Extra options** go in `~/.config/meteor-observation.env`, then restart the services:

```bash
DETECT_OPTS=--station UA0005 --strict
WEB_OPTS=--readonly
```

**Starting at boot.** User services start when you log in. To start them at boot, before anyone logs in (for example after a power cut), run this once:

```bash
sudo loginctl enable-linger $USER
```

## After a reinstall

Everything the camera needs is created by `luckfox_meteor_setup.py`, so nothing has to be copied by hand.

**After reflashing the Luckfox board:** run the setup once with your location. The location and other choices were stored on the board, so they have to be given again:

```bash
python luckfox_meteor_setup.py --daynight --lat 50.45 --lon 30.52   # use your own location
```

This recreates the day and night settings, the UTC overlay, the switching script, the 3-year sun schedule and the day gain pinning. Add any options you had changed, such as `--day-exposure`, `--station` or `--rotate 180`.

**After reinstalling the PC:**

1. Clone the repository.
2. Install the Python packages listed under [Requirements](#requirements), and ffmpeg for the web page (`sudo apt install ffmpeg` on Ubuntu).
3. Install the services again: `sh services/install_services.sh` (see [Running everything permanently](#running-everything-permanently-linux)). This starts the detector and the web page, and keeps the laptop awake.

These folders are not in git, so copy them to safety before reinstalling if you want to keep them:

| Folder | Contents |
|---|---|
| `meteors/` | Detections, your marks (`labels.json`), `trash/` and anything you moved to `keep/` |
| `snapshots/` | The regular pictures from `snapshots.py` |
| `luckfox_backups/` | Copies of the board's config files from before each change. A reflashed board brings its own factory config, so these are only for reference. |

## Troubleshooting

**The setup script cannot connect**
Check the address with `ping 192.168.0.106`, and check the login and password. Find the board's actual IP in your router's list of connected devices.

**"/userdata/rkipc.ini not found"**
The camera was not recognised. Check the camera ribbon cable (the metal contacts must face the way the Luckfox instructions show) and reboot the board.

**`rkipc` does not start after setup**
Run `python luckfox_meteor_setup.py --reboot`. If there is still no picture after that, go back to the factory settings with `python luckfox_meteor_setup.py --restore --reboot`. To look at the logs, use `--status`.

**The preview cannot open the stream**
Make sure `rkipc` is running (`--status`), then wait about 40 seconds after a reboot before connecting.

**"Frames dropped (the computer cannot keep up)"**
Use `--proc-width 640`, or switch to the small stream with `--source rtsp://192.168.0.106/live/1`.

**Day/night switching doesn't switch**
Run `--status`. If it shows "synced: no" and the log says NTP is unavailable, the board can't reach the internet. Run `python luckfox_meteor_setup.py --sync-time` to set its clock from your PC.

**The day picture is too dark or too bright**
Try another fixed time: `--daynight --day-exposure 1/500` for a brighter picture or `1/2000` for a darker one. Avoid `auto` for daytime: it gives a white frame in sunshine. If the picture is completely white although the exposure is short, check the switching log (`--status`) for "day gain" lines: the gain pinning should correct it within a minute.

**VLC can't open the stream**
On Ubuntu and Debian, the VLC package has no RTSP support: it is built without the live555 library, and fails with "Failed to setup RTSP session". Use one of these instead:
- `python meteor_detect.py --preview`
- the Snap version of VLC, which includes RTSP: `sudo snap install vlc`, then run `/snap/bin/vlc rtsp://192.168.0.106/live/0`
- mpv: `sudo apt install mpv`, then run `mpv --rtsp-transport=tcp rtsp://192.168.0.106/live/0`

On Windows, VLC does support RTSP. If it shows nothing there, a firewall is probably blocking UDP. Switch VLC to TCP: **Tools → Preferences → Show settings: All → Input / Codecs → Demuxers → RTP/RTSP → Use RTP over RTSP (TCP)**.

**The image is upside down**
Run the setup script with `--rotate 180` to turn the picture on the board, which costs nothing. Don't also use `meteor_detect.py --flip`, because that would rotate the picture back.
