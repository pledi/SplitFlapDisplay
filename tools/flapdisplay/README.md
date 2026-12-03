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

Runs headless on a Raspberry Pi 3B+ (1 GB) as `flappi`, started at boot by
systemd. Hardware: the same FT232R USB-serial adapter + auto-direction RS-485
converter as on the Mac (the Pi's GPIO UART would need a converter with its
own direction control). The FTDI driver is in the Pi's kernel; nothing to
install.

Two things that cost time: the Pi needs a real 5.1 V / 2.5 A supply
(`vcgencmd get_throttled` should say `0x0`; `0x50005` = under-voltage now),
and the adapter's USB-C socket needs a USB-A→C cable **with data lines**.
Charge-only cables give it power but the Pi sees nothing: no entry in
`lsusb` or `dmesg`, no `/dev/ttyUSB0`.

### SD card

Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. Lite boots
to the console (multi-user.target) and leaves more of the 1 GB free than the
desktop image. In Imager's OS customisation set:

- hostname `flappi` (Imager adds avahi, so `flappi.local` resolves)
- user `pi` with a password (needed once, for sudo)
- Wi-Fi: a **2.4 GHz** network (the 3B has no 5 GHz), country `DE`
- timezone `Europe/Berlin`
- SSH: public-key only, with the Mac's `~/.ssh/id_ed25519.pub`

Then, still on the Mac, edit `config.txt` on the `bootfs` volume for a
headless box: comment out `dtoverlay=vc4-kms-v3d` (it reserves memory for
graphics), set `camera_auto_detect=0`, `display_auto_detect=0`,
`dtparam=audio=off`, and add `gpu_mem=16` and `dtoverlay=disable-bt`.

### First boot

On the Mac, `~/.ssh/config`:

```
Host flappi
  HostName flappi.local
  User pi
  IdentityFile ~/.ssh/id_ed25519
  IdentitiesOnly yes
  ServerAliveInterval 30
```

`ssh flappi` should log in without a password. Then (the sudo rule lets
the deploy script install and restart the service; SSH stays key-only):

```sh
ssh -t flappi "echo 'pi ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/010-pi-nopasswd && sudo chmod 440 /etc/sudoers.d/010-pi-nopasswd"
ssh flappi 'sudo apt-get update && sudo apt-get -y full-upgrade && sudo apt-get -y install python3-venv rsync'
# not needed on a headless display box
ssh flappi 'sudo systemctl disable --now bluetooth udisks2 rpi-eeprom-update man-db.timer apt-daily-upgrade.timer; sudo touch /etc/cloud/cloud-init.disabled'
# keep logs across reboots, capped at 64 MB
ssh flappi 'sudo mkdir -p /etc/systemd/journald.conf.d && printf "[Journal]\nStorage=persistent\nSystemMaxUse=64M\n" | sudo tee /etc/systemd/journald.conf.d/flappi.conf && sudo systemctl restart systemd-journald'
ssh flappi 'id; timedatectl'      # pi is in dialout; NTP synchronized, Europe/Berlin
```

### Deploy

From the Mac, in the repo (no git on the Pi):

```sh
tools/flapdisplay/deploy.sh            # code → ~/flapdisplay, venv, service, restart
tools/flapdisplay/deploy.sh --config   # also replace the Pi's display.json
```

It copies `tools/flapdisplay` (rsync), creates `~/flapdisplay/.venv` with
`--system-site-packages` (gpiozero for the presence sensor comes from the
OS) and reinstalls requirements when they change, installs
`flapdisplay.service` and `99-flapbus.rules` when they change, and restarts.
`calibration/display.json` goes over only on the first deploy or with
`--config`: after that the Pi's copy is the live one (the web page edits it),
and the old one is kept as `display.json.bak-<date>`. To fetch the Pi's copy:
`scp flappi:flapdisplay/calibration/display.json /tmp/`.

The Pi has no battery clock: after boot it runs on the time saved at the
last shutdown until NTP has synced. The display waits for
`/run/systemd/timesync/synchronized` before showing anything (status:
"waiting for the clock to be set (NTP)"); the web page is up at once.

### Watching and debugging

```sh
ssh flappi journalctl -fu flapdisplay                 # live log
ssh flappi systemctl status flapdisplay
curl http://flappi.local:8080/api/display/state       # API from the Mac
open http://flappi.local:8080/display
```

In the foreground (stop the service first: only one program can own the
serial port):

```sh
ssh -t flappi 'sudo systemctl stop flapdisplay && cd flapdisplay && .venv/bin/python -m tools.flapdisplay serve --port /dev/flapbus --host 0.0.0.0'
ssh flappi sudo systemctl start flapdisplay           # afterwards
ssh flappi 'cd flapdisplay && .venv/bin/python -m tools.flapdisplay serve --sim --host 0.0.0.0 --http 8081'   # no hardware needed
```

VS Code: install **Remote - SSH**, then *Remote-SSH: Connect to Host…* →
`flappi` and open `/home/pi/flapdisplay`. Edits made there are overwritten
by the next deploy; make them in the repo on the Mac.

### Serial port

`99-flapbus.rules` gives the FTDI cable a stable name, `/dev/flapbus`,
from its serial number (`udevadm info /dev/ttyUSB0 | grep SERIAL_SHORT`);
the service uses that name. With another adapter, change the serial number in
the rule and deploy. Without the cable plugged in the service exits and
systemd retries every 5 s.

### Calibrating again (back to the Mac)

Calibration (flapcal, camera) stays on the Mac and only one program may use
the bus. To calibrate:

1. `ssh flappi sudo systemctl stop flapdisplay`
   (`disable` too if the Pi will reboot meanwhile)
2. Move the USB-RS485 cable to the Mac and run flapcal as usual.
3. Move it back to the Pi: `ssh flappi sudo systemctl start flapdisplay`
   (or `enable --now`).

Calibration lives in each module's EEPROM, so the Pi only sends characters.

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
