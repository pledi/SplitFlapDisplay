# flapcal: camera-assisted calibration for split-flap modules

Put a row of modules in front of the laptop webcam. flapcal sweeps every
module through one revolution, watches the flaps fall, and writes a home
offset and 64 per-character step positions into each module's EEPROM.
Design notes: [docs/calibration-suite-design.md](../../docs/calibration-suite-design.md).

## Run it

```sh
.venv/bin/pip install opencv-python numpy flask pyserial
.venv/bin/python -m tools.flapcal serve            # real bus + webcam → http://localhost:5050
.venv/bin/python -m tools.flapcal serve --sim      # simulated row of 12, no hardware
```

Run it from your own terminal (Terminal or iTerm). The first run asks for
camera permission for that terminal app: System Settings → Privacy & Security
→ Camera. Serial port and camera index are stored in `calibration/rig.json`.
You can override them with `--port` and `--camera`.

## Workflow

1. **Rig tab.** Line the modules up left to right (0–11). Set *Module IDs*
   (`0-11`), then drag the four orange corners onto the outer corners of the
   row of character windows. Each cell box should hold one character window.
   Green boxes mean ink was detected, gray means blank. Tune *White threshold*
   until blank flaps read blank and every glyph, including `.` and `,`, reads
   ink. Press **Identify modules** to check that each module lights the right
   cell.
2. **Calibrate & test tab → Calibrate.** For all modules in parallel it:
   - reads every EEPROM into a "before" snapshot,
   - homes,
   - sweeps one revolution in 8-step moves (`m*g<pos>`), 3 times,
   - finds every flap's step window,
   - identifies the flaps from the blank run on the reel (indices 57–63 and 0),
   - writes the new home offset and the centre of each window,
   - re-centres the offset over 5 homes, plus a second probe past the hall
     magnet,
   - verifies by camera.

   Expect roughly 6–8 minutes for a row.
3. **Modules tab.** Shows offset, steps/rev, hall spread (red when it's more
   than half a flap: check magnet seating), narrowest window, and when the
   module was last verified.
   - **Read & diff** compares the module's EEPROM with the stored calibration.
   - **Push** restores the EEPROM from the stored calibration (use after a
     reflash or a 12 V sag).
   - **Adopt EEPROM** does the opposite: it takes the module's EEPROM as the
     stored calibration.
4. **Editor tab.** Shows a 64-tile grid per module with the reference image,
   stored position and window width. Narrow windows are outlined. Click a tile
   to select it, jog with the step buttons, then **Save position**
   (`w<idx>:<pos>`). Moves are forward only, so a negative jog travels almost a
   full turn.
5. **Export for frontend** writes `calibration/frontend_settings_export.json`
   in the `offsets` / `calibrations` / `tuned_chars` format that
   `frontend/app.py` uses.

## Files

| Path | What |
|------|------|
| `calibration/rig.json` | Camera, port, row corners, thresholds, timing |
| `calibration/modules.json` | Per module: offset, steps/rev, map, windows, jitter, history (the source of truth) |
| `calibration/refs/<id>/<idx>.png` | Reference crop of every flap, used by verify |
| `calibration/sessions/…` | Before dumps, sweep CSVs, summaries, failure crops (gitignored) |

## Reel table

`reel.py` holds what is printed at each index: the firmware order, with `*`
printed as `°`, and the colour slots `roygbpw` left blank. If the reels change,
add a new table there.
