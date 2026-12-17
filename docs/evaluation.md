# Detector evaluation on the reference install

The reference install watches the author's golden retriever. These are the numbers behind the
defaults (thresholds, verifier) that ship with OpenPetCam; re-check them on your own camera with
`tools/evaluate.py` and `tools/bootstrap_pet.py`.

## Detector: evidence so far

### Routine checks after a camera move and beside a person

The first detection after a turn now waits for an image from the new view.
The watcher estimates capture time from frame arrival and the source delay.
Processing a buffered image used to spend the refresh on the old view.
Test this with `tests/server/detection_evidence_test.py`, including a turn
that happens during inference. Source delay is an estimate, so measure
settling on the actual camera as well.

Overlapping person and animal proposals can represent the same pet. When
only people survive suppression, the routine check can now verify the
strongest discarded animal proposal. It must have won an animal class on
its own anchor and cleared the usual score cutoff. Person detections stay
intact. This runs only with the dynamic detector, a fine-tuned verifier
and available CPU headroom. A rejected candidate supplies no Follow hint.
Set `"recover_overlap": false` in the private settings to disable it.
Find and tile searches keep their prior suppression rules.

In a paired regression replay, the overlap option increased recall from
37/58 to 40/58. Both runs had zero false positives in 534 absent frames.
All three gains came from diagnostic cases. Another 35 reviewed frames
showed no change. These samples include repeated scenes, a mix of owner
and visual review, and few person-only examples. Check new, independently
labelled days with people in view before generalizing those rates.

### Initial detector baseline

Detector: YOLOX-nano (Apache-2.0) on the camera's 640x360 JPEG snapshot, any COCO animal
class except "teddy bear". "the dog is here" at animal score >= 0.30 (`watch.py PRESENT_SCORE`).
Tool: `tools/evaluate.py` (pull → numbered contact sheets with no scores → hand labels written
first → score → report with a dev/test split by calendar hour).

## Night 1 (2026-11-01 22:57 → 2026-11-02 03:32), 276 per-minute frames

| | frames | with the dog (hand label) | detector >= 0.30 | max score |
|---|---|---|---|---|
| all | 276 | 0 | 0 | 0.000 |

Labels: every frame inspected on 10 contact sheets before scoring. The dog was not in view all
night. Scenes: living room in IR with her ball, rope toy and rug (22:57-00:46), then the camera
tipped/sagged to face a wall at close range (00:47 →), including day/night flapping frames
(dark, noisy, magenta).

**Result: 0 false alarms, max score 0.000.** The 0.30 threshold has a wide margin on this
apartment's empty scenes, toys included.

**Not measured: recall.** With no frames of the dog tonight, how often the detector *misses* her is
unknown beyond the first spot-check (3 frames of the dog from 2026-11-01, IR and upside-down,
scored 0.34-0.78, all >= 0.30; 7 empty frames all 0.00). Three positives is far too few to
trust. Single annotator, so no inter-annotator agreement yet.

## Next

Collect a day with the dog in view (`evaluate.py pull`, then label), aim for >= 100 frames with her
across day and IR, have a second person label a 50-frame subsample for
agreement, then pick the threshold on the dev half and report on the test half. If recall is
poor at 0.30 (likely failure: curled-up sleeping dog in IR, partial views), the cheapest
fix is lowering the threshold, given 0 false alarms at any score above 0 tonight.

## Sounds (2026-11-02 morning): loudness rule vs YAMNet

The loudness rule ("≥ 2 short bursts = barking") produced ~40 "barking" moments between 06:32 and
07:37 as the household woke up. YAMNet over the 26 that had clips:

| YAMNet dog score | clips | what YAMNet heard |
|---|---|---|
| ≥ 0.55 | 6 | Dog / Animal / Domestic animals (07:19-07:35, around the dog's first sighting at 07:23) |
| 0.40-0.55 | 4 | Speech, Squeak, Finger snapping, Silence/Breathing (borderline) |
| < 0.40 | 16 | Taps and sinks, dishes, frying, finger snaps, music, speech, crumpling |

**Caveat: YAMNet is a second model, not ground truth.** Nobody has listened to these clips yet.
Her sounds score high on "Squeak", "Bird", "Chicken": likely yelps/whines rather than deep barks.
The threshold 0.55 is provisional. The app now asks "Was this <pet>? 👍/👎" on every sound moment;
those answers (`events.label`) are the labels to fit it on (dev/test split by day). Borderline
example to label first: 07:21:01 "Squeak", dog 0.41, peak -12 dBFS.

Applied: 6 events kept as dog sounds, 5 relabelled "loud sound" with YAMNet's label, 15 quiet
household sounds deleted with their clips, 16 events whose audio was no longer available marked
"Sound (not checked)".

## Toys vs the dog (2026-11-02 morning) and the verifier

YOLOX over 488 morning frames: 51 animal candidates; by eye 8 were the dog, 43 her black plush toy
(detected every minute from 07:26). `claude -p` labelled the same 51-crop sheet identically to my
reading (I am also a Claude model, so this is consistency, not independent confirmation).

After de-duplication, 16 unique crops (11 of the dog incl. one IR night frame, 5 toy), labelled by `claude -p`:

| scorer | separates toy from the dog? |
|---|---|
| YOLOX score | no: toy up to 0.435, the dog down to 0.10 |
| zero-shot MobileNetV2 P(any dog breed) | yes on all 16: toy <= 0.294, the dog >= 0.393 |
| trained logistic regression | not evaluable: the hour-split test set held 1 crop |

Deployed: zero-shot at 0.34 (midpoint). Re-checked on frames: 07:30 toy-only -> rejected (0.09);
08:03 and 08:12 the dog -> accepted (0.96-1.00), toy beside her at 08:12 rejected (0.04).
Today's per-minute presence recomputed with it: pet-present minutes 51 -> 9.

**Still owed:** a held-out test across days (needs more labelled days; the watcher now saves
candidate frames), and human labels as the independent check (the 👍/👎 on its moments in the app).

## The trained verifier only knows places it has seen (2026-11-02 afternoon)

Owner's report 13:59: the dog plainly on the rug, app said "out of sight". The trained (logreg) verifier,
built from morning crops in the hallway and by the door, gave her **0.11** (rejected); zero-shot gave 0.62.
Follow then searched the room and reported "not found" with her in view. Out-of-fold by hour, the
rug crops were all rejected: the model memorises scenes. Two fixes:

- 95 more labelled crops (rug, afternoon sun), checked by eye; retrained (157 crops).
- **Zero-shot backup**: accept when P(any dog breed) >= 0.5 even if the trained model says no. The bar
  sits above the worst toy seen live (octopus, 0.43). Held-out: toys accepted 0, pets rejected 3
  (trained alone 4, zero-shot alone 8).

On the report frames: rug 0.11 -> 0.97, door 0.98 -> 1.00, octopus 0.00 -> 0.00.

Owner's report 13:26 ("box includes her toy"): YOLOX-nano draws one box over a curled-up dog and the
rope toy touching her. YOLOX-tiny (3.5x slower) draws the same box and calls her a cat, so it is not
worth it. Presence and identity were right; only the outline is wide.

### Zero-shot backup removed (2026-11-02, afternoon)

The backup above failed within hours. While the dog was out on a walk (14:28 to 15:45), the sun moved across the
black octopus toy and its zero-shot "any dog breed" score swung between 0.03 and 0.72. That is above the 0.5 bar,
so the app showed "<pet>, seen 54 s ago", called it resting, and the search "found her while panning". The
trained model scored the toy 0.00 in every one of those frames. One earlier sample (0.43) had been taken as
the toy's worst case; it was not.

Re-scoring every saved candidate frame with the detector and verifier as deployed:

| frames | accepted as the dog, with backup | accepted, trained model only |
|---|---|---|
| 118 from the walk (she was out) | 23 | **0** |
| 26 at home, 13:55 to 14:27 (she was there) | 24 | 24 |

Also checked: the trained model must not be used to re-check an arbitrary spot in the picture (for example,
"is she still where she was?"). On 2,000 fixed crops from random frames it accepted about 40% of them,
including empty rug crops taken while she was out. It only learned to tell the dog from the toy among what the
detector proposes.

## A native-size second look in the routine check (2026-11-13)

Question: when the dog is in plain view and the app says she is not, which stage failed? The deployed detector
(256x416) and verifier were run on the frames of 8 owner reports:

| stage | reports |
|---|---|
| the 256x416 pass proposes nothing (2), calls her a person (1) or gives a weak box that comes and goes (1); the 384x640 pass sees her and the verifier accepts | 4 |
| nothing proposed at any size (only a nose or legs showing) | 2 |
| proposed, verifier rejects | 1 |
| no dog in the saved frame | 1 |

Data: 1,328 of the watcher's own minute pictures over 6 days (every 3rd minute; the hours kept back for the
release gate were never read). Labels by eye. The baseline accepted a box in 398 pictures. A random 120 of the 930
others were labelled for "dog visible" before any second-look result was opened: 14 showed her (7 with no proposal,
7 rejected by the verifier), 3 unclear, 103 empty. Then every picture the second look newly accepted was labelled.

| rule for a miss | newly accepted pictures | of her | false |
|---|---|---|---|
| native look on every miss, verifier threshold | 58 | 53 | **5** (plush toy, a tan object in 3 pictures, clothing) |
| the same with a score cut chosen on 3 of the days, applied to the other 3 | 29 | 25 | **4** |
| native look only beside a sighting the usual pass verified <= 120 s ago, camera unmoved, boxes overlapping (IoU >= 0.3) | 30 | 30 (28 day, 2 night) | **0** |

No detector or verifier score separates the 5 false boxes from the dog (false: verifier 0.84-0.97; her: 0.83-1.00), so
the unrestricted look would add false sightings and was not shipped. The third rule is `watch.py NATIVE_ROUTINE`:
16 of her and 0 false on the 3 days it was chosen on, 14 and 0 on the other 3. Every window from 30 to 1800 s and
IoU from 0.2 to 0.5 gave 0 false, so the labels do not pin these down; the existing 120 s bound was kept as the
cautious end. In 22 of the 30 pictures the live detector answer at that moment was "not seen". On the blind sample
the unrestricted look recovered 8 of 14, with 0 of 103 empty pictures accepted.

## Toy memory: the owner's "not her" over a shown box (2026-11-20)

The trained verifier scored a plush toy 1.0 at one view, and the app reported the pet "resting" over it for 72 minutes
(an earlier plush-toy report, 2026-11-02, was the same kind). No score separates such a toy from her (see the table
above: false boxes 0.84-0.97), and retraining needs labelled crops this report did not have. So the owner's own tap is
used: "Not in this picture" while a box is shown stores that box, pose and picture (`app.py _update_decoys`), and
`watch.py is_decoy` ignores a verified box at that view overlapping it (IoU >= 0.5) while its grey patch is unchanged
(<= 6.0, the still hold's "nothing moved" bound). On the report's two frames 8 s apart the toy's patch differed by 1.2;
the same patch against plain rug differs by ~70. Expires after 3 days, at most 20 kept; a "she is here" tap inside the
box forgets it. Not measured yet: how far daylight drift over hours moves the patch (refreshed on every match to
follow it), and how often the pet resting on the exact spot in the exact pose would match a stored toy.

Limits: one labeller, no second annotator; pictures are 3 minutes apart, so runs of one resting pose count several
times; the still hold may already have kept her present in some of these, which the log does not record. Not fixed
by this: views with only a nose or legs, a first sighting after a camera move or a privacy pause, and the
verifier's rejections of her at a spot it has few examples of (7 of the 14 blind-sample misses).
