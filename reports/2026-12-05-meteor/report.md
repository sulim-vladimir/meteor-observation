# Bright meteor, 5 December 2026, 22:21 UTC, Sumy, Ukraine

![The measured track among identified stars](measured.jpg)

*The meteor's track on a 20-second stack of the same view, with catalogue stars marked.
Green circle: first measured position. Red circle: where it burned out.*

## Summary

On the night of 5–6 December 2026, the indoor test camera recorded a bright meteor in the
northern sky. It passed just to the side of Polaris and burned out in the middle of the
field of view.

| | |
|---|---|
| Time | 2026-12-05 22:21:48 UTC (00:21 local time, 6 December), ±1 s |
| Station | Sumy, Ukraine (50.91° N, 34.80° E) |
| Start (first frame in view) | azimuth 356.7°, altitude 56.6° (RA 65.7°, Dec +83.9°) |
| End (burned out) | azimuth 2.7°, altitude 46.6° (RA 242.7°, Dec +85.4°) |
| Visible path | 10.7° of sky in 0.88 s (22 frames) |
| Angular speed | 12.1° per second, almost constant (very slight slowing) |
| Straightness | deviation from a great circle: 0.006° (root mean square) |
| Peak brightness | about magnitude −2, uncertain by ±1 (similar to Jupiter) |
| Shower | **not a Geminid**; possibly a late Northern Taurid, or a sporadic meteor |

The meteor entered the picture from above the top edge, so it started higher in the sky
than we could see. It brightened to a peak about halfway along its visible path, flared
briefly just before the end, and disappeared in mid-sky.

## Equipment

- **Camera:** Luckfox Pico Plus board with the stock SC3336 camera module: 3.95 mm f/2.0
  lens, 84° horizontal field of view
- **Location:** indoors, looking out through window glass towards the north
- **Video:** 1280×720 at 25 frames per second, 1/25 s exposure, black-and-white night mode
- **Detection:** `meteor_detect.py` on a PC, reading the camera's RTSP stream

## Frame by frame

![Frame sequence](frames.jpg)

*A crop around the track, every second frame. Times are counted from the first frame with
the meteor in view. The bright head moves steadily down. A faint trail stays behind it and
fades over about 2 seconds after the meteor is gone (frames 66 and 74).*

The original detection, with all frames combined into one picture:

![All frames combined](stack.jpg)

**Video:** [meteor.mp4](meteor.mp4): the original clip, 4.7 s at 25 frames per second,
from 1.5 s before the meteor to about 2 s after it. The meteor appears at 1.48 s, near
the top of the picture, just above Polaris.

## How it was measured

1. **Star calibration.** I averaged 20 s of live video (500 frames, 22:35:43–22:36:03 UTC,
   same camera position) to reveal stars, and found 25 candidate spots. A blind search
   matched them against the Yale Bright Star Catalogue: for each pair of detected spots, it
   tried every pair of catalogue stars with the same angular separation, solved the
   rotation, and counted how many other stars then lined up. The best solution matched 11
   stars: Polaris, Kochab, Pherkad, Dubhe, Alioth, Mizar, Alderamin, Errai, Alfirk, Altais
   and Caph.
2. **Lens model.** A least-squares fit of the camera direction, rotation, focal length,
   lens distortion and optical centre to those 11 stars gives an average error of
   **0.28 pixel**.

   | Parameter | Value |
   |---|---|
   | Camera pointing | azimuth 358.2°, altitude 35.9° |
   | Rotation (roll) | −11.6° |
   | Scale at centre | 930 px per radian (about 0.062° per pixel) |
   | Distortion (r = F·θ·(1 + k·θ²)) | k = −0.103 |
   | Optical centre | (652.9, 329.2) px |
   | Faintest star matched | magnitude 3.2 (in the 20 s stack) |

3. **Meteor positions.** In each frame, the meteor's head is the brightest new light
   compared with the previous frame. Its position was measured to a fraction of a pixel and
   converted to azimuth and altitude with the lens model. Right ascension and declination
   are for the meteor's time.
4. **Brightness.** The light in each frame (after undoing the video's gamma) was compared
   with Polaris, Kochab, Dubhe, Alioth and Alderamin. This is a rough estimate: the
   camera's image processing, its noise reduction and the glowing trail all affect it, and
   the calibration stars agree with each other only to about ±0.6 magnitude.

### Per-frame measurements

Frame numbers are from the saved clip. *t* is the time since the first frame with the
meteor in view. *x* and *y* are pixel positions in the 1280×720 picture.

| Frame | t (s) | x | y | Azimuth (°) | Altitude (°) | Magnitude (rough) |
|---|---|---|---|---|---|---|
| 37 | 0.00 | 706.9 | 1.8 | 356.72 | 56.59 | -1.3 |
| 38 | 0.04 | 708.4 | 8.6 | 357.04 | 56.18 | -1.8 |
| 39 | 0.08 | 709.8 | 16.1 | 357.37 | 55.73 | -2.1 |
| 40 | 0.12 | 711.2 | 23.9 | 357.69 | 55.26 | -2.2 |
| 41 | 0.16 | 712.9 | 31.8 | 358.04 | 54.79 | -2.1 |
| 42 | 0.20 | 714.2 | 38.6 | 358.32 | 54.38 | -2.0 |
| 43 | 0.24 | 715.4 | 45.8 | 358.59 | 53.95 | -2.3 |
| 44 | 0.28 | 717.0 | 54.3 | 358.93 | 53.44 | -2.2 |
| 45 | 0.32 | 718.3 | 61.9 | 359.21 | 52.98 | -2.3 |
| 46 | 0.36 | 720.0 | 69.3 | 359.51 | 52.54 | -2.6 |
| 47 | 0.40 | 721.7 | 77.6 | 359.83 | 52.04 | -3.2 |
| 48 | 0.44 | 723.0 | 85.0 | 0.09 | 51.60 | -3.0 |
| 49 | 0.48 | 724.3 | 92.4 | 0.35 | 51.16 | -2.9 |
| 50 | 0.52 | 725.6 | 100.0 | 0.60 | 50.70 | -2.8 |
| 51 | 0.56 | 727.2 | 107.6 | 0.87 | 50.25 | -2.7 |
| 52 | 0.60 | 728.5 | 115.5 | 1.11 | 49.78 | -2.5 |
| 53 | 0.64 | 730.0 | 123.3 | 1.37 | 49.31 | -2.5 |
| 54 | 0.68 | 731.2 | 130.6 | 1.60 | 48.87 | -2.8 |
| 55 | 0.72 | 732.5 | 138.1 | 1.82 | 48.42 | -2.5 |
| 56 | 0.76 | 733.9 | 145.2 | 2.05 | 48.00 | -2.3 |
| 57 | 0.80 | 735.2 | 152.4 | 2.27 | 47.57 | -2.1 |
| 58 | 0.84 | 736.7 | 160.1 | 2.50 | 47.11 | -2.7 |
| 59 | 0.88 | 737.9 | 168.6 | 2.72 | 46.60 | -1.8 |
| 60 | 0.92 | 738.8 | 173.1 | 2.86 | 46.33 | -1.4 |

Frame 60 is the fading end and is not counted in the path length or the speed.

## Is it a meteor?

| Possible cause | Why it doesn't fit |
|---|---|
| Plane | no blinking lights; disappears in mid-sky; about 12° per second is far too fast for an airliner |
| Satellite | about 10 times too fast; at midnight in December, low satellites are in Earth's shadow |
| Glare or a lit window | one sharp point moving smoothly in a straight line for 22 frames, not a flicker |
| Insect or bird | a sharp, in-focus point, not a blurred blob; brightness changes smoothly |

The bright head with a tail, the rise to a peak brightness, the flare at the end and the
disappearance in mid-sky are all typical of a meteor.

## Which shower?

Traced backwards, a meteor's path points to its *radiant*, the spot in the sky its shower's
meteors seem to come from. I checked the radiants of showers active in early December:

| Shower | Radiant (approx., 5 Dec) | Distance from the backward path | Verdict |
|---|---|---|---|
| Geminids | RA 103°, Dec +33° | 31.5° | **no**: much too far from the line |
| Northern Taurids | RA 70–82°, Dec +23–25° | 5–16° | **possible**: the radiant is broad |
| December Monocerotids | RA 100°, Dec +8° | 35° | no |
| sigma-Hydrids | RA 124°, Dec +2° | 60° | no |
| December Leonis Minorids | RA 150°, Dec +35° | 55° | no |

For a Northern Taurid at this position, the expected angular speed is about 11.8° per
second. The measured speed is 12.1° per second. Taurids are slow meteors and are known for
bright ones, which also fits. Still, with only one camera any radiant on the backward line
is possible, so a sporadic (non-shower) meteor is just as likely.

## Limitations

- **Time:** the PC records when each frame arrives. The stream runs about 1 s behind the
  camera, so the true time is probably about 22:21:47 UTC.
- **Brightness:** uncertain by about ±1 magnitude (see step 4 of the method).
- **The glowing trail:** the trail left behind may be a real afterglow, but the camera's
  temporal noise reduction (set at the factory value of 50) can also smear moving bright
  spots over time.
- **Shower radiants:** the positions are approximate values, not official tables for
  this date.
- **Calibration time:** the star calibration was made 14 minutes after the meteor. The
  camera did not move in between, and the azimuth and altitude mapping does not change
  with time.
- **One station:** a single camera gives only directions. Height, real speed in km/s and
  the orbit need a second station that recorded the same meteor.

## Next steps

- **Find a second station:** check whether another station in the Global Meteor Network
  (there are several in Ukraine) recorded the same meteor at 22:21:47–48 UTC.
- **Turn the measurement into a tool:** make the star calibration and track measurement a
  reusable script, so every new detection is measured automatically.
- **Recalibrate after moving the camera:** the calibration is valid only for the current
  position, and must be redone when the camera moves outdoors.

## Files

| File | Contents |
|---|---|
| `measured.jpg` | the track with catalogue stars marked |
| `frames.jpg` | frame-by-frame crop of the track |
| `stack.jpg` | all frames of the event combined by maximum |
| `meteor.mp4` | the original video clip |
