# Flap Calibration Suite — Design

A camera-assisted tool that tests split-flap modules and writes per-character
step positions into each module's EEPROM map. Modules sit side by side in front
of a webcam (for example modules 0–11 as one row). The tool moves them over
RS-485, watches the result, and tunes positions automatically.

Status: **v1 implemented** in [`tools/flapcal/`](../tools/flapcal/README.md). Decisions taken are listed in section 10.

---

## 1. Goals

- Calibrate a whole row of modules in one run without hand-tuning each one.
- Tune the home offset so that homing lands on the blank flap.
- Tune a per-character step position (the firmware's `w<idx>:<pos>` map) for
  every flap, centred in the step window where that flap is fully shown.
- Test repeatability: homing jitter, character accuracy, margin per character.
- Treat the host JSON as the source of truth. EEPROM gets wiped by reflashing
  and corrupted by 12 V sags, so it must be easy to diff and re-push.

Non-goals for v1: deep learning, multi-row capture in one frame (supported
later), firmware changes.

---

## 2. Firmware facts the design relies on

From `firmware/splitflapfirmwarev7/splitflapfirmwarev7.ino`:

| Fact | Consequence |
|------|-------------|
| Motion is forward-only (`stepBackward` is the only direction). | Any retry or overshoot costs up to one full revolution. Sweeps go in ascending order. |
| `g<pos>` moves forward to raw step `pos` relative to homed zero and sets index to `-2`. `+<idx>` after `-2` moves from the current step position without re-homing. | `g` is the probing tool: step through the revolution in small increments. |
| `moveToIndex` returns early if already showing that index. | After a `w` tweak, re-sending the same index does nothing. Move elsewhere (or home) before re-testing. |
| Map entries are absolute step positions relative to homed zero. | Changing the home offset by Δ means every map entry must shift by −Δ. Tune the offset **first**, then the map. |
| Moves (`- + g h s`) send no reply. Only `c` and `d` transmit. | Without an ACK, the camera has to decide when a move is finished (§5.3). |
| 50 ms partial-command auto-commit, no value validation. | Write each command in one `write()`, leave a gap between commands, and read back with `d` after writes. |
| `d` and `c` replies have no collision avoidance. | Never broadcast `d` or `c`. |
| One flap ≈ 64 steps (4094–4096 steps/rev). Hall trigger jitters about ±32 steps between homes. | The real margin per flap is small. Positions must be window **midpoints**, and jitter must be measured, not assumed. |

---

## 3. Architecture

Python package `tools/flapcal/`, using the repo's `.venv` (Python 3.13, since
3.14 had termios trouble on this Mac).

```
tools/flapcal/
  bus.py        RS-485 protocol: paced writes, dump parsing, per-module capabilities
  camera.py     capture, row/module ROIs, perspective warp, settle detection
  vision.py     preprocessing, classifier (templates + colour), change/transition detection
  sweep.py      step sweeps → per-module flap windows
  calibrate.py  offset fix, cyclic alignment, map computation, verify
  tests.py      jitter, accuracy and stress tests
  store.py      calibration JSON, session logs, captured crops
  web/          local editor UI (Flask + MJPEG stream)
  cli.py        headless entry point
```

### 3.1 Bus layer (`bus.py`)

- One serial owner with a lock. Each command goes out in a single `write()`,
  then waits a fixed inter-command gap (default 30 ms).
- `dump(id)` sends `m<id>d`, parses `m<ID>d:<offset>:<total>:<idx>=<pos>,...`,
  and times out after 2 s. Only ever addressed to one module.
- Per-module capabilities in config: `can_reply: false` for modules like
  module 1 (receive-only). Those are verified by camera only.
- `push(id, config)` writes offset, total and map, then dumps and diffs. A
  mismatch triggers one retry, then a reported failure.
- No broadcasts for config writes. Broadcasts only for motion (`m*h`,
  `m*g<pos>`).

### 3.2 Camera layer (`camera.py`)

- OpenCV `VideoCapture`, fixed exposure and focus where the camera allows it.
  Auto-exposure fights white-on-black content.
- **ROI setup (once per rig):** the user clicks the four corners of the row in
  the live view. The tool warps that quad to a rectangle and splits it into N
  equal module cells. Each cell can be nudged by hand. Saved in the rig config.
  The tool then lights up the cells one by one (`m<id>+1`, `A`) to confirm the
  ID ↔ cell mapping.
- Inside each cell: an optional inner crop for the character window, and a
  split line between the top and bottom flap halves (see §4.4).

---

## 4. Vision

### 4.1 Label by flap index, not by glyph

The two character tables in the repo disagree:

- firmware/frontend `FLAP_CHARS`: `" ABC…Z0…9!@#$&()-+=;q:%'.,/?*roygbpw"` (leading blank, colour flaps `roygbpw`)
- `flaps-generator/flaps.scad` `chars`: `"ABC…Z0…9?!@#$&[]-+=:%'€\"↑↓₿°☺.♥    "` (starts at `A`, several trailing blanks)

The vision layer works in **flap indices 0–63** and a per-reel *appearance
table* (`index → expected glyph / colour / blank`). The display string is only
a display concern. One table per reel type, chosen in config.

### 4.2 Recognition stack (no deep learning in v1)

Per module cell, after warp and crop:

1. **Preprocess:** grayscale, then Otsu threshold (white on black is
   high-contrast), then resize to a fixed 48×64.
2. **Blank test:** white-pixel ratio below a threshold means blank.
3. **Colour flaps:** mean HSV of the cell, nearest-centroid against the reel's
   colour entries (`r o y g b p w`).
4. **Glyphs:** normalized cross-correlation against templates, top-1 plus
   score. The second-best score gives a confidence margin.

Templates are bootstrapped in two stages:

- **Stage A (synthetic):** render each glyph from the reel font
  (`Consolas Bold`, as in `flaps.scad`) with PIL at the cell's aspect ratio.
  Good enough when combined with sequence alignment (§5.4), which tolerates
  many single misreads.
- **Stage B (learned):** after a module is calibrated and verified, save its
  real crops per index into `templates/<reel>/<idx>/*.png`. Later runs match
  against real captures (k-nearest-neighbour over several samples per index).
  The library improves with every module.

Upgrade path if needed later: a small classifier (HOG + SVM, or a tiny CNN)
trained on the Stage B library. Labels come free from calibrated runs.

### 4.3 Change and settle detection

- **Settle:** after a motion command, poll frames until the per-cell
  mean-absolute-difference stays below a threshold for k consecutive frames
  (default 3), with a timeout. This replaces fixed sleeps and the missing ACK.
- **Transition:** in a sweep, a flap drop shows as a large single-step jump in
  the cell's image signature (thresholded-image XOR count against the previous
  settled frame).

### 4.4 Top/bottom half check (assembly check)

The window shows the top half of flap k and the bottom half of flap k−1's back.
Both halves should show the same character. Classifying the halves separately
catches flaps installed out of order or misprinted, and a flap stuck halfway.

---

## 5. Calibration algorithm (per row, all modules in parallel)

### 5.1 Pre-flight

1. `dump` every module that can reply. Store it as a "before" snapshot.
   Flag values that look like defaults (2832/4096) or garbage (map entries above
   steps/rev).
2. Optional: `c` per module (one at a time, never broadcast) to measure
   steps/rev.
3. `m*h`, then wait for settle.

### 5.2 Coarse sweep

Broadcast `m*g<p>` for p = 0, 16, 32 … up to steps/rev, and capture one settled
frame per step. That's 256 positions per revolution for the whole row at once.
Rough cost is 256 × (command + settle) ≈ 40–60 s per row.

Per module this yields a signature trace over p, with transitions at the steps
where a flap fell.

### 5.3 Window extraction and fine sweep

- Transitions t₀ < t₁ < … give windows `W_k = [t_k, t_{k+1})`. Sanity check:
  you should get 64 windows per revolution, each about 64 steps wide. Too few
  or too many means a flap stuck or a double drop. That module is reported, not
  tuned.
- Refine each boundary with a second, finer pass (4-step increments around
  each coarse boundary). This only needs to happen once per revolution, also
  as a broadcast.

### 5.4 Identify which window is which index (cyclic alignment)

Classify one settled frame from the middle of each window to get an observed
sequence `O[0..63]`. Find the cyclic shift `s` that maximizes agreement between
`O` and the expected appearance table `E`. Use classifier scores, not just
top-1.

- This handles identical-looking flaps (several blanks, similar symbols). Their
  identity comes from position in the sequence, not from the image.
- A low best score, or two shifts scoring close together, means low confidence.
  Stop and ask the user.

### 5.5 Fix the home offset

The window that belongs to index 0 (blank) has midpoint `m`, measured from the
current zero. Set `new_offset = (offset + m) mod total` and shift every window
by `−m`. Push `o<new_offset>`, then `h`, then verify the blank by camera.

### 5.6 Write the map

For each index k: `pos_k = midpoint(W_k)` (after the shift). Write
`w<k>:<pos_k>` for every index, or only where `|pos_k − k·total/64|` exceeds a
tolerance, to keep the evenly spaced fallback for well-behaved flaps. This is
configurable: "write all" is the safer default because it pins down 3D-print
variation.

Report margin per index as `width(W_k)/2 − measured_jitter` (§6.1). Negative
margin means that character will flip occasionally. Flag it for mechanical
attention.

### 5.7 Verify

1. `m*h`, then step through the indices in ascending order (`m*+k`,
   k = 1…63, then 0). Classify each at settle.
2. Repeat R times (default 3), re-homing between passes so homing jitter gets
   sampled.
3. Per module, report a pass/fail grid of 64 × R. Store crops of failures.

---

## 6. Test suite (`tests.py`)

| Test | What it does | Output |
|------|--------------|--------|
| Homing jitter | N × (`h`, then fine sweep around the 0→1 boundary) | Mean and spread of the hall trigger point per module. Flags magnet seating if the spread exceeds 32 steps. |
| Character accuracy | Random index sequences (ascending-run chunks to limit full revolutions) | Accuracy per module and per index, confusion pairs |
| Stress | Home + show sequence × N, mimicking real use | Pass/fail plus failure crops |
| Reel assembly | Top/bottom half check over one revolution | Flaps out of order or misprinted |
| EEPROM audit | `dump` vs host JSON | Diff, with a one-click re-push |
| Bus health | `d` round trip per module | Which modules reply. Updates `can_reply`. |

---

## 7. Data model (`store.py`)

`calibration/rig.json`: camera index, exposure, row quad corners, cell nudges,
module IDs in left-to-right order.

`calibration/modules.json`: per module:

```json
{
  "0": {
    "reel": "standard-v1",
    "can_reply": true,
    "offset": 2871,
    "total": 4094,
    "map": { "0": 0, "1": 64, "26": 1680 },
    "windows": { "0": [-30, 33], "1": [34, 97] },
    "jitter": { "mean": 0, "spread": 31 },
    "last_verified": "2026-11-27T14:02:00",
    "history": []
  }
}
```

**Export** to the frontend's existing `settings.json` schema: `offsets`,
`calibrations` and `tuned_chars` keyed by module ID string, so
`frontend/app.py` (`/sync_module`, `/custom_tune`) works unchanged.

Each session writes `calibration/sessions/<timestamp>/` with the before and
after dumps, sweep traces (CSV) and crops, so any calibration can be reproduced
and rolled back.

---

## 8. UI

Local web UI (Flask, like the existing frontend) on `localhost`:

- **Rig:** live MJPEG stream with row quad and cell overlays. Drag corners and
  confirm ID ↔ cell.
- **Calibrate:** start a row run. Live per-cell status (sweeping, aligned,
  written, verified) and a sweep trace plot per module.
- **Editor:** a 64-column grid per module. Each cell shows the stored position,
  window, margin and last crop. Click to jog ±1/±8 steps (`g`), save (`w`),
  and re-verify that index.
- **Tests:** run the §6 tests and view reports.
- **EEPROM:** diff and re-push per module or for all.

The CLI (`cli.py calibrate --row 0-11`) runs the same core headless.

macOS note: the Python or terminal process needs camera permission (System
Settings → Privacy → Camera) the first time.

---

## 9. Implementation order

1. `bus.py` + `store.py` + EEPROM audit/re-push. Useful on its own right away.
2. `camera.py` ROI setup + settle detection, with a live preview.
3. Coarse/fine sweep + transition detection. Verify window counts on one module.
4. Templates (Stage A) + cyclic alignment + offset fix + map write + verify.
5. Test suite, Stage B template library.
6. Web editor UI.

---

## 10. Decisions (v1)

1. **Reel table:** the reels are printed in firmware order with `*` printed as
   `°`, and the colour slots `roygbpw` left blank. That gives a run of 8 blank
   flaps (57–63 and 0), and that run alone identifies which window is which
   index. No glyph recognition is needed for alignment. Reference crops come
   from the sweep itself and are used for verification.
2. **Camera:** the laptop webcam, with a movable mount and fixed lighting. The
   row quad is dragged into place in the UI.
3. **Map:** all 64 positions are written.
4. **UI:** a separate local web page (`python -m tools.flapcal serve`).
5. **Hall re-anchoring:** the firmware resets its step counter at every hall
   edge, so the flaps a sweep reaches after the magnet are measured against a
   second, independently jittered anchor. v1 averages 3 sweeps, re-centres
   the offset over 5 homes, and shifts the post-magnet flaps using a second
   probe past the magnet.
6. **Fine sweep:** dropped. An 8-step sweep gives ±4-step boundaries, which is
   well inside the observed jitter.
