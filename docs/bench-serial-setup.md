# Bench Serial Setup — Testing Modules from a Computer

How to talk to split-flap modules over RS-485 from a laptop, using a USB-serial
(FTDI) cable and a cheap TTL→RS-485 converter. Verified working on macOS with
an FT232R cable and a JZK MAX485-style auto-direction converter.

## What you need

| Item | Notes |
|------|-------|
| USB-serial cable (FTDI FT232R or similar) | Plain TTL UART output |
| TTL→RS-485 converter, auto direction control | e.g. JZK 5-pack, or the isolated Waveshare "TTL to RS485 (C)" from the build guide |
| 12 V supply for the module(s) | Modules auto-home at power-up — a good no-serial health check |

> **A plain FTDI cable wired directly to A/B does not work.** TTL UART is
> single-ended 0–3.3 V; the bus is differential RS-485. Commands may appear to
> work by luck, but replies come back inverted/garbled. Use a converter.

## Wiring

**FTDI ↔ converter (TTL side)** — straight through, *not* crossed:

```
FTDI VCC ── VCC
FTDI GND ── GND
FTDI TX  ── TX
FTDI RX  ── RX
```

**Converter ↔ module (RS-485 side)** — note the crossed labels; the two boards
use opposite naming conventions:

```
converter A+ ── module B
converter B− ── module A
```

No ground wire is needed between the converter and the module board.

If nothing responds, swap A/B first — it's harmless and the single most common
fix. Label conventions vary between vendors.

## LED sanity checks

The converter's LEDs pinpoint where a broken link stops:

- **TXD LED blinks when the computer sends** → data wires are the right way
  round. If instead the RXD LED blinks on send, swap the TX/RX wires.
- **RXD LED blinks after a `d` (dump) or `c` (calibrate) command** → the module
  is replying.

## Talking to modules

```sh
python3 -m venv .venv
.venv/bin/pip install pyserial
.venv/bin/python firmware/splitflapfirmwarev7/splitflap_test.py --port /dev/cu.usbserial-XXXXXXXX
```

On macOS the port appears as `/dev/cu.usbserial-*`; on Linux `/dev/ttyUSB0`.
Baud is 9600 (firmware default).

Quick smoke test without the interactive tool: send `m*h\n` (broadcast home) —
every powered module should spin to its home position.

## Calibrating a module

1. **Measure the revolution**: menu 4 (`m<ID>c`). The module spins once past
   the Hall sensor and reports its true steps/rev (typically 4094–4096).
2. **Erase junk from the position map**: menu 13 (`m<ID>e`) if the dump
   (menu 5, `m<ID>d`) shows map entries larger than the steps/rev — these can
   appear if line noise ever hit the parser.
3. **Find the offset window (midpoint method).** The Hall trigger point
   jitters a little between homing runs (up to ±32 steps observed), so an
   offset that works once can land one flap off the next time. Don't stop at
   the first offset that shows the right letter:
   - Home (menu 3), show a letter (menu 1). Off by a whole flap → move the
     home offset by one flap (steps/rev ÷ 64 ≈ 64 steps), using menu 6 to set
     it directly or menu 8 to nudge.
   - Note the offset that reads one flap *early* and the one that reads one
     flap *late* — they're typically ~64 steps apart.
   - Set the offset to the **midpoint** of those two values (menu 6). This
     centers the landing zone so homing jitter stays within the right flap.
4. **Stress-test**: repeat home → show letter 5 times. All 5 must land on the
   same correct letter. If it still flips occasionally, the jitter exceeds one
   flap width — check the Hall magnet seating and gap on that module.
5. Offset and steps/rev persist in EEPROM — but **reflashing the firmware
   erases EEPROM** (chip erase), so recalibrate after every flash.

## Known issue: EEPROM corruption on 12 V power loss

Observed on real hardware (twice, two different modules): after abrupt 12 V
sags/cut-offs, stored calibration reverts to defaults or individual EEPROM
cells show bit-flips (e.g. map entries `0xFFFF` → `0xFF01`). Cause: without
Brown-Out Detection the ATtiny executes garbage as the supply collapses and
can corrupt EEPROM — the magic byte at address 0 is a classic victim, and the
firmware writes EEPROM (`saveState()`) after every move, so a power cut often
lands mid-write.

Mitigations:

- **Enable BOD** (the real fix): Arduino IDE + megaTinyCore → Tools → BOD →
  2.6 V, Enabled → "Burn Bootloader" once per board to set the fuse.
  **Never 4.2 V**: the ATtiny runs on 3.3 V (driver-v4 U1 VCC = +3V3) and
  would stay in reset.
- **Clock 10 MHz internal**: 20 MHz is out of spec at 3.3 V. Step timing
  uses `delay()`, so speed and calibration don't change.
- **Save EEPROM: retained** (EESAVE fuse): later reflashes keep the ID and
  calibration.
- Boards with the RS-485 bootloader (`firmware/bootloader`) get all of this
  from `make install`, and must not be uploaded from the IDE afterwards
  (see docs/rs485-bootloader-design.md).
- A stable 12 V supply avoids the trigger; flaky bench supplies make it
  frequent.
- After any unexpected behaviour (letters suddenly one flap off), dump the
  config (`m<ID>d`) **before** re-tuning — check whether the stored values
  reverted to defaults (2832/4096) rather than the calibration being wrong.
- Firmware hardening ideas (not yet implemented): redundant magic byte away
  from address 0. (Range checks on boot are in v9; `saveState()` already
  skips the write when auto-home is on.)

## EEPROM wear: keep auto-home on

With auto-home **off** (`m<ID>a0`), the firmware saves its position to
EEPROM after every move. The ATtiny's EEPROM is good for about 100k writes
per cell, and a minute digit moves ~1440 times a day: worn out in about 70
days. With auto-home **on** (the default) nothing is written per move.

flapcal and flapdisplay never send `a0`; only `splitflap_test.py` and the
old `frontend/` could. The firmware can't report the setting, so
flapdisplay sends `m*a1` once each time it starts (one EEPROM byte write
per module). Don't turn auto-home off on a module that shows text.

## Troubleshooting quick table

| Symptom | Likely cause |
|---------|--------------|
| Flood of `0x00` bytes | A/B swapped (line polarity inverted) |
| Flood of `0xFF` / random garbage | Floating RX wire, loose jumper |
| Commands work, replies garbled | Reading the wrong bus line / no converter |
| TXD LED blinks, motor silent | A/B swapped or loose screw terminal |
| Nothing at all, no LEDs | Converter VCC/GND not connected |
| Serial port opens but `termios` errors (macOS) | Stuck AppleUSBFTDI driver — unplug and replug the adapter |
