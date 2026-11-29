"""Firmware update over the RS-485 bus via the flapboot bootloader.

Protocol (firmware/bootloader/flapboot.c, docs/rs485-bootloader-design.md):
Intel HEX text only, so modules running the app never see an 'm'.

  START  type 0x0B, 8 bytes: target mask (bit n = module ID n)
  DATA   type 0x00, 16 bytes each, 4 per 64 B page, page-aligned
  COMMIT type 0x0C, 4 bytes: padded image size, CRC-16/XMODEM (both BE)

Every record is followed by FILL (0xFF bytes): the bit-banged receiver
misses start bits while it processes a record, and a 0xFF byte has a single
falling edge, so it resyncs before the next ':'. Modules running the app
ignore 0xFF (not an 'm').

Nothing is acknowledged (modules 1 and 7 can't reply): the host repeats
the stream; the bootloader writes each page once all 4 of its records
arrived back to back, and only accepts COMMIT when every page is there and
the CRC over flash matches. Flash writes stall the module's CPU, so the
host leaves a pause after every page.
"""

import binascii
import time

APP_START = 0x0600
FLASH_END = 0x4000
PAGE = 64
REC = 16
BAUD = 9600
CHAR_S = 10.0 / BAUD          # 8N1
PAGE_PAUSE_S = 0.02           # erase+write of one page takes a few ms; the CPU stalls

FILL = "\xff" * 3            # after every record, see above

T_DATA, T_EOF, T_START, T_COMMIT = 0x00, 0x01, 0x0B, 0x0C


class HexError(ValueError):
    pass


# -- Intel HEX in -------------------------------------------------------------

def parse_ihex(text):
    """{address: byte} from Intel HEX text (types 00, 01, 02, 04)."""
    mem, base = {}, 0
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise HexError(f"line {n}: no ':'")
        raw = bytes.fromhex(line[1:])
        if len(raw) < 5 or raw[0] != len(raw) - 5 or sum(raw) & 0xFF:
            raise HexError(f"line {n}: bad length or checksum")
        ln, addr, typ, data = raw[0], (raw[1] << 8) | raw[2], raw[3], raw[4:-1]
        if typ == T_DATA:
            for i, b in enumerate(data):
                mem[base + addr + i] = b
        elif typ == T_EOF:
            break
        elif typ == 0x02:
            base = ((data[0] << 8) | data[1]) << 4
        elif typ == 0x04:
            base = ((data[0] << 8) | data[1]) << 16
    return mem


def app_image(hex_text, app_start=APP_START):
    """The app as bytes from app_start, padded with 0xFF to whole pages.
    Refuses images that don't start at app_start (built for the wrong
    board) or that would overwrite the bootloader."""
    mem = parse_ihex(hex_text)
    if not mem:
        raise HexError("empty hex file")
    lo, hi = min(mem), max(mem) + 1
    if lo < app_start:
        raise HexError(f"image starts at 0x{lo:04X}: it must be built for 0x{app_start:04X} "
                       f"(bootloader below it) — wrong board/build settings?")
    if lo != app_start:
        raise HexError(f"image starts at 0x{lo:04X}, expected 0x{app_start:04X}")
    if mem.get(app_start, 0xFF) == 0xFF:
        raise HexError("first byte is 0xFF: the bootloader would treat the app as missing")
    if hi > FLASH_END:
        raise HexError(f"image too large: ends at 0x{hi:04X}, flash ends at 0x{FLASH_END:04X}")
    size = -(-(hi - app_start) // PAGE) * PAGE
    img = bytearray(b"\xff" * size)
    for a, b in mem.items():
        img[a - app_start] = b
    return bytes(img)


def crc16(data):
    """CRC-16/XMODEM (poly 0x1021, init 0) — same as avr-libc _crc_xmodem_update."""
    return binascii.crc_hqx(data, 0)


# -- Intel HEX out ------------------------------------------------------------

def record(addr, typ, data=b""):
    raw = bytes([len(data), (addr >> 8) & 0xFF, addr & 0xFF, typ]) + bytes(data)
    return ":" + (raw + bytes([(-sum(raw)) & 0xFF])).hex().upper() + "\r\n"


def start_record(ids):
    mask = 0
    for i in ids:
        if not 0 <= int(i) < 64:
            raise ValueError(f"module ID {i} can't be addressed by the bootloader (0-63)")
        mask |= 1 << int(i)
    return record(0, T_START, mask.to_bytes(8, "little")) + FILL


def commit_record(img):
    return record(0, T_COMMIT, len(img).to_bytes(2, "big") + crc16(img).to_bytes(2, "big")) + FILL


def page_chunks(img, app_start=APP_START):
    """One text chunk per page: its 4 data records, sent back to back."""
    for p in range(0, len(img), PAGE):
        yield "".join(record(app_start + p + r, T_DATA, img[p + r:p + r + REC]) + FILL for r in range(0, PAGE, REC))


def stream(img, ids, passes=2, starts=3):
    """Everything the host sends, as [(text, pause_after_s)] — for tests and
    for estimating time."""
    out = [(start_record(ids), 0.05)] * starts
    for _ in range(passes):
        out += [(c, PAGE_PAUSE_S) for c in page_chunks(img)]
    out += [(commit_record(img), 0.1)] * 2
    return out


def estimate_s(img, passes=2):
    return sum(len(t) * CHAR_S + p for t, p in stream(img, [0], passes))


# -- bus job ------------------------------------------------------------------

def send_chunk(bus, text, pause):
    """Write and wait until it has left the wire (USB-serial adapters buffer
    a few hundred bytes, so flush() returning isn't enough) plus pause."""
    t0 = time.time()
    with bus.lock:
        bus._write(text.encode("latin-1"))
    left = t0 + len(text) * CHAR_S + pause - time.time()
    if left > 0:
        time.sleep(left)


def job_flash(ctx, ids, hex_text, passes=2, enter=True, recover_s=0.0, all_ids=None):
    """Update the firmware of `ids` over the bus.

    enter: send the app's 'b' command first (needs firmware with the
           bootloader command; not v7).
    recover_s: keep sending START for this long first, while the user
           switches the 12 V off and on — reaches modules whose app is
           broken, through the bootloader's 300 ms window after power-on.
    """
    img = app_image(hex_text)
    ids = [int(i) for i in ids]
    bus = ctx.bus
    ctx.log(f"firmware: {len(img)} bytes ({len(img) // PAGE} pages), CRC 0x{crc16(img):04X}, "
            f"modules {ids}, {passes} passes, ~{estimate_s(img, passes):.0f} s")
    if enter:
        if all_ids is not None and sorted(ids) == sorted(all_ids):
            bus.send("m*b")
        else:
            for i in ids:
                bus.send(f"m{i}b")
        time.sleep(0.5)                       # reset + bootloader start
    st = start_record(ids)
    if recover_s > 0:
        ctx.log(f"recovery: sending START for {recover_s:.0f} s — switch the 12 V off and on now")
        end = time.time() + recover_s
        while time.time() < end:
            ctx.check()
            send_chunk(bus, st, 0.02)
            ctx.progress(1 - (end - time.time()) / recover_s * 0.999, "waiting for power cycle")
    for _ in range(3):
        send_chunk(bus, st, 0.05)             # erases each target's first app page
    chunks = list(page_chunks(img))
    total = passes * len(chunks)
    for p in range(passes):
        for k, c in enumerate(chunks):
            ctx.check()
            send_chunk(bus, c, PAGE_PAUSE_S)
            ctx.progress((p * len(chunks) + k + 1) / total, f"pass {p + 1}/{passes}")
        ctx.log(f"  pass {p + 1}/{passes} sent")
    for _ in range(2):
        send_chunk(bus, commit_record(img), 0.1)
    ctx.log("COMMIT sent — modules that got every page restart into the new firmware and home")
    # boot: 300 ms window + staggered start (ID x 150 ms) + homing
    wait = 0.5 + max(ids) * 0.15 + 8.0
    ctx.log(f"waiting {wait:.0f} s for restart and homing")
    end = time.time() + wait
    while time.time() < end:
        ctx.check()
        time.sleep(0.2)
    res = {}
    for i in ids:
        m = ctx.store.module(i)
        if not m["can_reply"]:
            res[i] = "receive-only: check that it homed"
            ctx.log(f"  module {i}: can't reply — did it home? (camera/eyes)")
            continue
        v = bus.version(i)
        res[i] = f"v{v}" if v is not None else "no version reply"
        ctx.log(f"  module {i}: " + (f"firmware v{v}" if v is not None else
                                     "no reply to 'v' — still in the bootloader (retry) or old firmware"))
    return {"bytes": len(img), "crc": f"0x{crc16(img):04X}", "modules": res}


def job_versions(ctx, ids):
    res = {}
    for i in ids:
        ctx.check()
        if not ctx.store.module(i)["can_reply"]:
            res[i] = None
            ctx.log(f"module {i}: receive-only")
            continue
        v = ctx.bus.version(i)
        res[i] = v
        ctx.log(f"module {i}: " + (f"firmware v{v}" if v is not None else "no 'v' reply (v7 or older, or not answering)"))
    return res
