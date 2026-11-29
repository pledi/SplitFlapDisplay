# RS-485 bootloader: flashing modules in the rig

Status: implemented; PC tests pass; **bench smoke test passed on module 0
(2026-11-29)**:
- installed with `make install` at 57600 baud (230400 failed on the
  FT232R + breadboard SerialUPDI);
- homes after power-on;
- `m0v` answers 8;
- EEPROM survived the install;
- `m0b` waits 30.6 s, then homes;
- bus update v8 → v9 → v8 in 56 s; modules 4 and 8 unchanged;
- 12 V cut mid-transfer: module 0 stayed in the bootloader (no homing), and
  a retry restored v8.
Written 2026-11-29 as a plan; the "As built" section below wins where the
plan differs.

## As built (2026-11-29)

| Item | Where |
|---|---|
| Bootloader | `firmware/bootloader/flapboot.c` (1026 of 1536 B) |
| Firmware with `b`/`v` | `firmware/splitflapfirmwarev8/` |
| Host side | `tools/flapcal/flash.py`; Modules tab → "Firmware over the bus" |
| Tests | `cd firmware/bootloader && make test` (16 scenarios, real bootloader code on the PC) |

Differences from the plan below:

- **Boot section is 1.5 KB** (BOOTEND=0x06) and the app starts at **0x0600**.
  - In C, the bootloader needs about 1 KB, so 512 B would have meant
    hand-written assembly.
  - The layout can't change once installed without a UPDI visit for every
    module, so it has headroom.
  - The app is limited to 14.5 KB; v8 uses 7.9 KB.
  - Build the app with `make app`, which runs arduino-cli on the `atxy6o`
    board at 10 MHz with `.text=0x600`.
- **Bootloader runs at 10 MHz** (prescaler /2), not at the reset clock.
- **Bus format:**
  - Data records are exactly 16 bytes, 4 per 64 B page, page-aligned.
  - The host pads the image to whole pages with 0xFF.
  - COMMIT carries the padded length.
- **0xFF fill:** every record is followed by three 0xFF bytes.
  - The bit-banged receiver processes a record at the end of its line and
    misses the next start bit.
  - A 0xFF byte has one falling edge, so missing it costs nothing and the
    receiver resyncs before the next `:`.
  - Modules running the app ignore 0xFF (it isn't `m`).
  - The tests show updates fail without the fill, and also without the
    pauses after each page.
- **Magic word:** 0xB007 at RAMSTART (0x3800).
  - The bootloader reads it before anything else runs. The build checks that
    `main` is at 0x0000; a libgcc `.bss` clear placed before `main` once
    erased the word.
- **ID filter:** IDs 0–63 only. An unassigned module (ID 255) is never
  targeted.
- **Fuses** (`make install`): `0:0x00 1:0x45 2:0x02 5:0xC5 6:0x04 7:0x00 8:0x06`.
  This supersedes the table in section 6 (BOOTEND there was 0x02).
- **Verification after flashing:** modules that reply answer `m<ID>v` with
  their version; receive-only modules have to be watched homing.

- **Repeated START** erases the app's first page only if it isn't erased
  already, to spare flash in recovery mode, which sends START about 20
  times a second.

Open before hardware: section 0's datasheet check on the CPU stall during
flash writes. The host pauses 20 ms after every page, so either answer
works. Even without pauses, two passes are enough (tested).

**Not covered by the PC tests:**
- the entry decision in `main()`;
- the 10 MHz prescaler;
- TCA0 bit timing on the real pin;
- the jump to the app.

Bench smoke test, on one module that replies:
1. After power-on it homes after about 0.3 s plus its staggered delay.
2. `m<ID>v` answers 8.
3. `m<ID>b`: the module stays still for about 30 s, then homes.
4. Flash that module with 2 passes.
5. Cut the 12 V mid-transfer: the module stays put, and a retry works.
6. The other modules' `d` dumps are unchanged.

### Warnings

- **No Arduino IDE uploads to a board that has the bootloader.** "Upload
  Using Programmer" and "Burn Bootloader" chip-erase the board and write
  BOOTEND from the selected board (0x00), which removes the bootloader.
  Over UPDI, use only `make install`; otherwise update over the bus.
- **First install:** `prog.py` writes the fuses before its chip erase, so
  it's not certain the EEPROM survives that first time.
  - Set `HARDCODED_ID` in the v8 sketch to the board's ID before
    `make install`. Otherwise a wiped board comes up as ID 7 and collides
    with module 7.
  - Afterwards, use "Read & diff" to see whether the calibration survived;
    if not, use Restore.

Goal: update module firmware over the existing RS-485 bus from flapcal,
without taking modules out of the rig. The EEPROM (ID, offset, map) stays
untouched, so no recalibration is needed afterwards. This works with modules
that cannot reply (1 and 7 today).

---

## 0. Facts this plan is built on (checked)

| Item | Value | Source |
|---|---|---|
| MCU | ATtiny1616: 16 KB flash, 64 B pages, 256 B EEPROM, 2 KB SRAM | megaTinyCore 2.6.11 |
| **MCU supply** | **3.3 V** (U1 VCC = `+3V3` from the SPX3819-3.3 regulator) | `PCBs/driver-v4` PCB nets |
| Current clock | 20 MHz internal (build output `…t1616.20c0…`) | firmware folder |
| RS-485 | SN65HVD72, `~RE` and `DE` tied together → one pin | PCB nets |
| RX / TX / DE | PA7 / PA5 / PA6 (Arduino pins 3 / 1 / 2), SoftwareSerial 9600 8N1 | firmware + `pins_arduino.h` |
| Motor | ULN2003 inputs on PB0–PB3 (pins 9–6) | firmware + PCB |
| Hardware USART0 pins | PB2/PB3 or PA1/PA2: **not** the RS-485 pins → stock Optiboot can't be used | datasheet |
| App size today | ≈ 7.9 KB (`__data_load_end` = 0x1EDE) | `.map` |
| UPDI | J1 header (3V3, GND, UPDI); per chip and can't be shared on the bus | PCB |
| Toolchain | DxCore avr-gcc `7.3.0-atmel3.6.1-azduino7b1` (has `specs-attiny1616`), `arduino-cli` installed | local |

### Consequence: the clock and BOD advice changes

At 3.3 V the ATtiny1616 is specified up to about 10 MHz. 20 MHz needs 4.5 V
or more. **The modules are overclocked today.** That alone can explain flaky
behaviour and corrupted NVM writes.

- **Do not set BOD to 4.2 V.** At 3.3 V the chip would be held in brown-out
  reset forever.
- Set BOD to **2.6 V**, which megaTinyCore specifies for "10 MHz or less". In
  the BODCFG fuse, level bits `010` plus Enabled/Enabled bits `00101` give
  `0x45`.
- Build the app at **10 MHz internal**. SoftwareSerial at 9600 and the
  stepper timing are fine at 10 MHz; recheck the step delays once.

---

## 1. Memory layout

```
0x0000 ┌──────────────────────┐
       │ BOOT: bootloader     │  512 B (BOOTEND=0x02), 1 KB fallback (0x04)
0x0200 ├──────────────────────┤
       │ APPCODE: firmware    │  vectors at 0x0200 (IVSEL=0, default)
       │                      │
0x3FFF └──────────────────────┘     EEPROM 0x1400–0x14FF: never written by the bootloader
```

- **512 B target.** The app builds unchanged with the stock board
  `megaTinyCore:megaavr:atxy6o:chip=1616,clock=10internal`, which already links
  `.text` at 0x200.
  - That board defines `USING_OPTIBOOT`, which only skips the core's
    reset-flag check (`main.cpp` `init_reset_flags`). The bootloader does that
    job instead: it clears RSTFR and copies it to GPIOR0, as Optiboot does.
- **1 KB fallback,** if the bootloader doesn't fit in 512 B: BOOTEND=0x04, and
  build with `--build-property build.text_section_start=.text=0x400`.
- Code in BOOT can write APPCODE, but nothing can overwrite BOOT. The
  bootloader sets `NVMCTRL.CTRLB.BOOTLOCK` before jumping to the app.

---

## 2. Bus protocol: Intel HEX, no `m` byte ever

**Constraint (most important):** modules not being updated keep running the
app. The app parser starts a command on every `m` (0x6D), checks no values,
and acts on half-received commands after 50 ms. Raw binary on the bus would
write junk into the EEPROM of uninvolved modules.

So everything on the bus is plain **Intel HEX text**: `:` `0-9` `A-F` `\r\n`.
None of these is `m`, so app parsers stay idle. Intel HEX is what arduino-cli
already outputs. Every record carries its own address and checksum.

| Record | Use |
|---|---|
| `:LLAAAA00DD…CC` | data (16 or 32 bytes, as arduino-cli emits) |
| `:0800000Bxxxxxxxx…CC` | **START** (custom type 0x0B): target list, see below |
| `:0600000Cllllcccc vv CC` | **COMMIT** (custom type 0x0C): image length, CRC-16/CCITT of the image, version |
| `:00000001FF` | standard EOF, ignored |

- **START** carries a 64-bit target mask: bit n = module ID n, all ones =
  everyone. A bootloader whose EEPROM ID (address 5) isn't in the mask ignores
  the session. A module that missed the enter command and is still in the app
  isn't affected either, because there's no `m`.
- **Bootloader receive:** bit-banged on PA7 with interrupts off, at 9600 8N1.
  The bootloader runs at the reset clock, 20 MHz/6 = 3.33 MHz, which is within
  spec at 3.3 V; that gives about 347 cycles per bit. It reads FUSE.OSCCFG so
  the timing is still right if the 16 MHz oscillator is ever selected.
- **Flash writes stall the CPU** for a few ms per page; confirm in the
  NVMCTRL chapter. Bytes arriving during the stall are lost, so the host
  sends records grouped per 64 B page and pauses **≥ 10 ms** after each page.

### One-way delivery, repeatable

Nothing is acknowledged, because modules 1 and 7 can't reply. Instead:

1. The bootloader collects data records into a 64 B page buffer. When a
   record for a different page arrives, or the gap after a page, it writes
   the buffered page. It skips the write if the flash already holds the same
   bytes, which spares wear when a stream is repeated.
2. It keeps a bitmap of pages written: 248 pages → 31 B of RAM. A record with
   a bad checksum is dropped and its page stays unmarked.
3. The host sends the whole stream **2–3 times**. On COMMIT the bootloader
   checks that the bitmap covers `length` and that the CRC over the flash
   matches. Only then does it finish (section 3).

Time: about 7.9 KB → about 250 records of 32 B × 77 chars ≈ 20 s per pass at
9600. Two passes ≈ 40 s, and this is for all modules at once.

---

## 3. All-or-nothing commit

- At START the bootloader **erases the page at 0x0200 first** (the app's
  reset vector). From then on a cut leaves "no app": the bootloader sees
  0xFFFF at 0x0200 and stays in the bootloader.
- It writes every page except 0x0200 (that page is kept in RAM).
- On COMMIT, when the bitmap and CRC are correct, it writes page 0x0200
  **last**, then jumps to the app.
- A power cut at any point leaves either the old app (before START), or no
  app and a waiting bootloader. Never a half app that starts.

No CRC check runs at boot, so booting stays as fast as now.

---

## 4. Entering the bootloader

**App side (new command):**
- `m<ID>b` or `m*b`.
- The app releases the motor, writes the magic `0xB007` into a `.noinit`
  variable at a fixed SRAM address, and triggers a software reset
  (`_PROTECTED_WRITE(RSTCTRL.SWRR, 1)`).
- The letter `b` is unused today, and v7 firmware ignores unknown commands.

**Bootloader decision after every reset:**

| Condition | Action |
|---|---|
| No app (0xFFFF at 0x0200) | stay forever |
| software reset **and** magic in RAM | stay up to 30 s waiting for START (restarted by every valid record), then jump to the app |
| any other reset (power-on, brown-out) | listen **300 ms** for START; none → jump to the app |
| always | clear the magic, put RSTFR into GPIOR0 |

The magic in RAM is needed because a software reset alone isn't a safe
signal: the core issues its own software resets on dirty resets.

**Recovery path,** for a new app that crashes or never handles `b`:
- flapcal sends START repeatedly;
- you switch the 12 V off and on;
- every bootloader catches START inside its 300 ms window.

Over the bus, only a broken *bootloader* needs UPDI again.

**The bootloader's first instructions:**
- PA6 (DE) output LOW, so it never drives the bus. There's no pulldown on DE
  in the schematic, so this matters.
- PB0–PB3 output LOW, so no motor coil is energised.

---

## 5. Firmware (app) changes that go with it

- `b` command (section 4).
- **Version** in the `d` dump: `m05d:<offset>:<total>:v<N>:…` (flapcal parses
  it). The version comes from the build; the same number goes into COMMIT.
- Built for **10 MHz** on `atxy6o`.
- Recommended at the same time (separate change):
  - range checks on `o`/`t`/`w`;
  - no half-received writes after the 50 ms timeout;
  - a checksummed EEPROM config.

---

## 6. One-time install per module (UPDI, jig)

The one-time install chip-erases the board. EESAVE is still 0 today, so this
erases the EEPROM once more. After that, EESAVE=1 protects it on any later UPDI
flash.

1. In flapcal, **back up** every module's EEPROM: a `d` dump compared with
   `modules.json`. Modules 1 and 7 can't dump; their backup is the stored
   calibration.
2. One `prog.py` call (megaTinyCore SerialUPDI) per board writes the fuses
   and a merged hex (bootloader + app):
   ```
   prog.py -t uart -u <port> -d attiny1616 -a write -f merged.hex \
     --fuses 0:0x00 1:0x45 2:0x02 5:0xC5 6:0x04 7:0x00 8:0x02
   ```

   | Fuse | Value | Meaning |
   |---|---|---|
   | 1 BODCFG | 0x45 | BOD 2.6 V, enabled/enabled |
   | 2 OSCCFG | 0x02 | 20 MHz oscillator, divided by the app to 10 MHz |
   | 5 SYSCFG0 | 0xC5 | CRC off, RSTPIN = **UPDI** (never GPIO: that locks UPDI out), **EESAVE=1** |
   | 6 SYSCFG1 | 0x04 | SUT 8 ms; check against the core default |
   | 8 BOOTEND | 0x02 | 512 B boot (0x04 for the 1 KB fallback) |

   Don't use the `atxy6o` board's "Burn Bootloader": it writes Optiboot and
   forces EESAVE=0. Check every fuse value against the datasheet before the
   first burn.
3. Restore the ID and calibration from flapcal (the Restore button, see
   section 7), then run a quick Verify.

Since every board goes through the jig once anyway, BOD and the clock fix
come with it at no extra cost.

---

## 7. flapcal side

- **`tools/flapcal/flash.py`**:
  - parse the Intel HEX;
  - check that it starts at 0x0200 and fits below 0x4000;
  - compute length and CRC;
  - group records per page;
  - build START and COMMIT.
- **Flash job:**
  1. Send `m<ID>b` for each target (or `m*b`), then wait 200 ms.
  2. Send START.
  3. Run 2–3 passes with page gaps.
  4. Send COMMIT and wait for the staggered homing (ID × 150 ms + home).
  5. Verify:
     - repliers: `d` shows the new version and the EEPROM is unchanged
       against the backup;
     - non-repliers (1, 7): the camera sees them home.
- **Recovery mode:** keep sending START while the user cycles 12 V.
- **Restore button:** write `o`, `t`, `w` from `modules.json` and check by
  readback. It's also useful on its own after EEPROM corruption.
- Web: a "Firmware" panel with the hex file, IDs, passes and progress.

---

## 8. Build steps

| Phase | What | Done when |
|---|---|---|
| 0 | Confirm in the datasheet: CPU stall during NVM writes, the BODCFG/SYSCFG0 bits, IVSEL behaviour | notes in this doc |
| 1 | Write the bootloader in C (`firmware/bootloader/`, Makefile, avr-gcc azduino, `-nostartfiles`), plus a size check | builds ≤ 512 B (or the 1 KB decision is made) |
| 2 | App: `b` command, version in `d`, 10 MHz build | compiles on `atxy6o` |
| 3 | flapcal `flash.py` + job + Restore; a sim with a fake bootloader module for tests | flash job runs in `--sim` |
| 4 | Bench test on **one** module (section 9) | all tests pass |
| 5 | Roll out to 0–11 through the jig, once each | all modules show the new version or home |

## 9. Test plan (one bench module first)

1. Normal update: the version changes and the EEPROM dump is byte-identical
   before and after.
2. Cut 12 V mid-transfer: the module stays in the bootloader (no homing) and
   a retry succeeds.
3. Corrupt records: drop or flip a byte in the host stream; a repeat pass
   fills the gaps; COMMIT with a wrong CRC is refused.
4. Flash a deliberately broken app (`b` removed): recover through the
   power-cycle window.
5. Bystanders: update a single ID while the other modules run the app. The
   others don't move, and their `d` dumps are unchanged.
6. Brown-out: dim the 12 V slowly; the module resets cleanly and the EEPROM
   is unchanged (also tests BOD 2.6 V).
7. Two module types: one that replies, and module 1 or 7 (camera check).

## 10. Risks

- **Bugs in the bootloader itself** brick over the bus; UPDI is still the way
  back. Mitigation: phase 4 on one module, and keep the bootloader small and
  simple.
- **The 512 B budget** is tight (bit-banged receive, hex parse, CRC, NVM,
  decision logic). The fallback costs 512 B of app space, which is fine (7.9
  of 15.5 KB used).
- **Internal oscillator tolerance** (±2 %) at 9600 baud is fine for
  bit-banging with sampling mid-bit.
