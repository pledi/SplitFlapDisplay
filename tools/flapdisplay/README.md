# flapdisplay — the display controller

Runs apps (time + date, messages, countdown, …) on the split-flap modules
over RS-485, with a playlist, pushed messages, quiet hours and a nightly
re-home. Needs only Flask and pyserial, so it runs on a Raspberry Pi.

On the Mac, `python -m tools.flapcal serve` runs the same display in its
**Apps** tab, next to calibration, on the one serial port (it pauses while
a calibration job runs). On the Pi it runs on its own.

## Parts

| File | What |
|------|------|
| `bus.py` | RS-485 protocol (shared with flapcal) |
| `reel.py` | Reel characters |
| `text.py` | Character mapping (Ä→AE, …), time formats, wrap, placing text on the grid |
| `apps.py` | App types: pure `render(settings, time) → lines` + a settings schema for the form |
| `driver.py` | Sends only changed flaps, transitions (wave/random/all), max motors at once |
| `engine.py` | Playlist, pushed messages, quiet hours, re-home, pause during calibration |
| `config.py` | `display.json` (layout, app instances, playlist, settings) |
| `server.py` + `templates/display.html` | Web API and page |
| `sim.py` | Simulated modules (`--sim`) |

## Raspberry Pi setup

Hardware: the same USB-serial (FT232R) + auto-direction RS-485 converter
as on the Mac → `/dev/ttyUSB0`. (The Pi's GPIO UART would need a converter
with its own direction control.)

```sh
sudo apt install python3-venv git
git clone <your fork> SplitFlapDisplay && cd SplitFlapDisplay
python3 -m venv .venv
.venv/bin/pip install -r tools/flapdisplay/requirements.txt
sudo usermod -aG dialout $USER          # serial port access (log out/in)
sudo timedatectl set-timezone Europe/Berlin
.venv/bin/python -m tools.flapdisplay serve --port /dev/ttyUSB0 --host 0.0.0.0
```

Open `http://<pi>:8080/display`. Settings are kept in `calibration/display.json`
(`--config DIR` to change; created on first start). To start at boot, see
`flapdisplay.service`.

The Pi has no battery clock: until NTP has set the time after boot, the
display waits instead of showing 1970.

Calibration stays on the Mac: it lives in each module's EEPROM, so the Pi
only sends characters. Copy `calibration/display.json` from the Mac to the
Pi to take the apps and playlist along.

## Push API

```sh
curl -X POST http://<pi>:8080/api/display/show -H 'Content-Type: application/json' \
  -d '{"text": "DOORBELL|FRONT DOOR", "seconds": 30, "priority": 10}'
```

`|` or a new line starts the next row. Optional: `area` ({row, col, rows,
cols}), `align`, `token` (if one is set in Settings; or header `X-Token`).
`DELETE /api/display/show` clears pushed messages.

## Adding an app

Add an entry to `TYPES` in `apps.py`: a title, default settings, a schema
(fields: `text`, `textarea`, `number`, `select`, `lines`, `datetime`) and a
pure `render(cfg, now) → list of lines`. The page builds the form from the
schema. Apps that need data from the network should fetch it outside
`render` (a small cache refreshed in the background) so `render` stays fast.
