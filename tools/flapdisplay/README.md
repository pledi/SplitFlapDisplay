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
| `astro.py` | Sunrise/sunset and moon phase, offline |
| `weather.py` | Weather app (Open-Meteo, no key) and place search |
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
python3 -m venv --system-site-packages .venv   # uses the Pi's own gpiozero (presence sensor)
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

## Apps

| App | Shows |
|-----|-------|
| Time + date | Time/date per row, any format (`HH:mm`, `ddd DD MMM`, week `WW`, …) |
| World clock | Several time zones, `LABEL Zone/Name` per line, paged |
| Messages | Your texts in turn, in order or shuffled |
| Countdown | Days/hours to a date (`{D}`, `{H}`, …) |
| Timer / Pomodoro | Start/Pause/Reset buttons on the app page; work/break rounds |
| Sun, moon + calendar | Sunrise/sunset, day length, moon phase, week, day of year (no network) |
| Weather | Now, today, next 3 days from Open-Meteo, refreshed every 15 min |
| Flap test | Cycles every character, for checking the reels |

Apps with pages (calendar, weather) show one page at a time, switching
every few seconds; in the form, an empty line starts the next page.

## Room presence (mmWave sensor)

Settings → **Room presence**: when nobody has been in the room for a few
minutes the display stops changing (or blanks once), and updates at once
when someone comes back. Without a reading, it keeps running.

- **On the Pi:** an HLK-LD2410 (or similar) with OUT → a GPIO pin (BCM
  number, 3.3 V logic), VCC → 5 V, GND → GND. Uses gpiozero, which Raspberry
  Pi OS already has (hence `--system-site-packages` above). Set its range and
  sensitivity with the maker's phone app so it doesn't see through walls.
- **From elsewhere** (Home Assistant, ESPHome, a sensor on another device, or
  flapcal on the Mac): `POST /api/display/presence {"present": true}` /
  `false`, with the token if one is set.

## Push API

```sh
curl -X POST http://<pi>:8080/api/display/show -H 'Content-Type: application/json' \
  -d '{"text": "DOORBELL|FRONT DOOR", "seconds": 30, "priority": 10}'
```

`|` or a new line starts the next row. Optional: `area` ({row, col, rows,
cols}), `align`, `token` (if one is set in Settings; or header `X-Token`).
`DELETE /api/display/show` clears pushed messages.

Show one app instead of the playlist (the **Show now** button on the Apps
page does the same):

```sh
curl -X POST http://<pi>:8080/api/display/now -H 'Content-Type: application/json' \
  -d '{"app": "Weather", "minutes": 15}'     # app id or name; minutes 0 = until switched back
curl -X DELETE http://<pi>:8080/api/display/now  # back to the playlist
```

## Adding an app

Add an entry to `TYPES` in `apps.py`: a title, default settings, a schema
(fields: `text`, `textarea`, `number`, `select`, `lines`, `pages`,
`datetime`, `location`) and a pure `render(cfg, now, data) → list of lines`.
The page builds the form from the schema. Apps that need the network add
`fetch(cfg)`, `fetch_key(cfg)` and `fetch_every_s`: the engine fetches in the
background and passes the result as `data`, so `render` stays fast (see
`weather.py`). Buttons such as the timer's come from `actions` + `act(cfg,
action, now) → cfg`.
