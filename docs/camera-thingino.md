# Camera notes: Thingino on a Cinnado D1

The reference camera is a Cinnado D1 (Ingenic T23N SoC, AltoBeam ATBM6012BX Wi-Fi, SC2331 sensor,
8 MB flash) running [Thingino](https://thingino.com). Most of this applies to any Thingino pan/tilt camera.
Main stream 1080p 25 fps VBR <= 1600 kbit/s, sub stream 640x360.

The archived camera inventory identifies the installed image as
`cinnado_d1_t23n_sc2331_atbm6012bx`; startup logs also record successful SC2331
chip detection. Cinnado D1 cameras have several hardware variants, including
SC2336 models, so the product name alone does not identify the board.


- **Thingino's CGIs only parse compact JSON.** `{"username": "root"}` (with spaces, Python's
  default) is rejected as "Username required"; `{"username":"root"}` works. Always
  `json.dumps(..., separators=(",", ":"))` for `/x/login.cgi` and `/x/json-imp.cgi`.
- **Tilt is inverted in the motor config (`invert: 2`), but only for commands.** A tilt step
  moves the reported position the opposite way, and the driver range-checks as if it didn't:
  it accepts a step only while `y + cmd` stays in `[0, 1000]`, yet moves to `y - cmd`.
  Absolute tilt (`d=x`) therefore lands mirrored and can run past the end stop (it reached
  1030 and then refused every tilt move until homed). `app.py` works in reported
  coordinates, sends relative steps with the tilt sign flipped, splits long tilts into
  steps the driver accepts and keeps a 40-step margin. An out-of-range reading
  blocks motion until a person checks the camera and recalibrates it on site.
- **A pan limit is a counter reading.** The physical view can drift while the
  counter stays in range. Watch compares up to 48 recent settled views in memory.
  If an interior view changes to match two visits to a distant endpoint, it pauses
  automatic turns and saved views across restarts. The check needs repeated,
  textured views and can miss slips. It never changes the range or applies an
  estimated offset. Relative steering still respects the driver's limits.
  Inspect the mount and make sure the cable has slack and the full path is clear.
  With someone at the camera, use **Settings → Recalibrate motors** once.
  **Confirm home view** only if the camera turns freely and returns to its
  usual view. Leave it paused if it binds or the view is wrong.
- **Wait for the motors to stop before computing a move.** A full homing sweep can take
  about a minute. Mid-move positions can send the next move to the wrong place.
  A step count alone cannot confirm motion. Watch compares settled pictures across
  large pans and warns if the scene stayed fixed. Check for binding before another sweep.
- **An optional private view check** can also recognize a known obstruction at one
  saved position. Put `view_reference.json` in the private state directory before starting
  Watch. Use `version` 1, `pose` as a pair of pan and tilt counts, and `clear` and
  `limited` arrays with 1–128 hand-checked examples each. Each example is an 8 × 16
  grid of grayscale values (0–255). Resize to 160 × 90, discard the top 10 rows
  and average each 10 × 10 block. Keep those grids private, validate on different days
  and remove the file if the mount changes.
- **Parking after an empty search** uses the room map's ranked views for the current
  hour. A saved Default or Corridor view is a fallback. The watcher excludes slipped
  or obstructed stops for that search. Optional private `park_reference.json` uses
  the same grids without a `pose` field and should cover multiple angles. If two fresh
  frames show an obstructed return and the detector sees no animal or person, the
  search may try one other ranked view it checked earlier. A recorded pan slip,
  cancellation or manual takeover rules out that extra turn. The check never re-homes.
- **Geometry** (measured by phase-correlating frames): one frame width ≈ 733 pan steps, one
  frame height ≈ 424 tilt steps. With the image flipped 180°, view-right = x down,
  view-up = y up. Re-measure with `tools/calibrate.py` if the mount changes.
- **Don't run the main stream at 15 fps.** Changing 25 → 15 fps (2026-11-01 23:12) broke
  recording all night without breaking live view: MediaMTX logged ~45/s "sample of track 2
  [audio] received too late, discarding" and 87 "detected drift between recording duration and
  absolute time, resetting". Clips lost their audio and "last hour" playback returned 404s.
  Back at 25 fps (VBR cap kept): 0 warnings, ~1.3 Mbit/s. Check `journalctl -u mediamtx` after
  any stream change, not just the live view.
- **A streamer restart can leave prudynt dead** (RTSP 554 and API 8080 closed, web UI up); a
  second restart fixed it. The watcher now self-heals that too: restart after 2 min of failed
  snapshots while the camera answers, again at 7 min, reboot at 12 min, at most one reboot/hour.
- **Changing stream settings through prudynt's API froze the encoder** (as did saving the
  image flip earlier). The freeze watchdog restarted it after 90 s. Expect ~2 min of outage
  after any streamer change; then `save_config` (see `tools/streamcfg.py`).
- **Day/night flapping when the camera faces something close** (2026-11-02 00:47, after it was
  turned toward a wall/ceiling by hand): its own IR light reads as daylight, so auto mode flips
  every ~34 s (thresholds: night < 25 for 6 s, day > 50 for 4 s, `/x/json-config-daynight.cgi`).
  Each flip clicks the IR-cut filter, which the mic heard as a "loud sound" (58 false events
  in 2 h), and swaps colour/IR, which reads as huge motion. The watcher now locks to night for
  2 h after 4 flips in 10 min (only while on Auto), and the audio detector drops single
  bursts <= 0.5 s.
- The camera burns a ticking clock into the picture, so a bit-identical picture for 90 s
  means the encoder hung. That is the freeze watchdog's signal.

## Audio

- **Camera mic is Opus** (48 kHz). It was AAC, and browsers' WebRTC can't carry AAC, so live view
  was silent. iPhone plays Opus-in-MP4 clips on iOS 17+. Switching took `{"audio":{"mic_format":"OPUS"}}`,
  then `save_config`, then a streamer restart. Until the restart the RTSP description still said
  AAC and MediaMTX logged "unable to decode ADTS".
- Mic volume 100 (was 80) of 120, gain 25 of 31, noise suppression 1 of 3.
- **Live player is our own WHEP client** (`index.html`), so the Sound button can unmute on iPhone. It
  reconnects on failure or an 8 s stall, and disconnects when the page is hidden.
- **Recording segments are 10 min**: each segment boundary drops ~0.4 s of Opus ("received too late").
- **Sound moments come from YAMNet** on episodes found by the loudness gate (dog classes 69-75:
  barking, howling, whining, growling, dog sound). Non-dog sounds become a moment only above
  -28 dBFS, labelled with what YAMNet heard. If the model can't load, the old loudness rule is the fallback.

- **Software noise suppression costs about a fifth of the camera's CPU.** Profiling every prudynt thread
  (2026-11-03, 30 s from /proc) put the microphone thread at 19-20% of the single core. Setting
  `audio.mic_noise_suppression` to 0 (live through `prudyntctl json`, then `{"action":{"save_config":null}}`)
  took the camera from 67% to 45% busy; `mic_hq` made no measurable difference. `audio.tap_enabled` (a raw PCM
  copy nothing reads) can only change in the config file with a prudynt restart.

