"""Tests the bus flashing protocol end to end: tools/flapcal/flash.py
generates the stream, the real bootloader code (firmware/bootloader/
flapboot.c, built for the PC as test/host_test) consumes it.

    cd firmware/bootloader && make test
"""

import os
import random
import subprocess
import sys
import tempfile

from . import flash as F

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOST = os.path.join(ROOT, "firmware", "bootloader", "test", "host_test")
PAUSE = b"\x00"


def to_ihex(img, base=F.APP_START, rec=16):
    lines = [F.record(base + i, F.T_DATA, img[i:i + rec]) for i in range(0, len(img), rec)]
    return "".join(lines) + ":00000001FF\r\n"


def wire(chunks):
    """flash.stream() output -> bytes as the module sees them (pause = 0x00)."""
    out = b""
    for text, pause in chunks:
        out += text.encode("latin-1") + (PAUSE if pause > 0 else b"")
    return out


def run(stream_bytes, mid, flash_in):
    with tempfile.TemporaryDirectory() as d:
        fi, fo = os.path.join(d, "in.bin"), os.path.join(d, "out.bin")
        with open(fi, "wb") as f:
            f.write(flash_in)
        r = subprocess.run([HOST, str(mid), fi, fo], input=stream_bytes, capture_output=True, check=True)
        with open(fo, "rb") as f:
            out = f.read()
    st = dict(kv.split("=") for kv in r.stdout.decode().split())
    run.erases = int(st.get("erases", 0))
    return out, st["rebooted"] == "1", st["session"] == "1"


def old_flash(rng):
    fl = bytearray(b"\xff" * F.FLASH_END)
    fl[:F.APP_START] = bytes(rng.randrange(256) for _ in range(F.APP_START))          # bootloader
    old = bytes(rng.randrange(256) for _ in range(5000))
    fl[F.APP_START:F.APP_START + len(old)] = old
    return bytes(fl)


def app_ok(fl, img):
    return fl[F.APP_START:F.APP_START + len(img)] == img


def main():
    rng = random.Random(7)
    img_raw = bytes(rng.randrange(256) for _ in range(7902))                         # like v7: 0x1EDE
    hexText = to_ihex(img_raw)
    img = F.app_image(hexText)
    assert len(img) % F.PAGE == 0 and img[:len(img_raw)] == img_raw
    fl0 = old_flash(rng)
    fails = []

    def check(name, cond):
        print(("  ok   " if cond else "  FAIL ") + name)
        if not cond:
            fails.append(name)

    # 1. normal update, 2 passes
    out, rb, _ = run(wire(F.stream(img, [5], passes=2)), 5, fl0)
    check("normal update: new app in flash, rebooted", rb and app_ok(out, img))
    check("bootloader section untouched", out[:F.APP_START] == fl0[:F.APP_START])

    # 2. text on the wire: never an 'm' (app parsers stay idle)
    w = wire(F.stream(img, list(range(12)), passes=2))
    allowed = set(b":0123456789ABCDEF\r\n\x00\xff")
    check("stream has only ':', hex digits, CR/LF, 0xFF fill", set(w) <= allowed and b"m" not in w)

    # 3. a corrupted record in pass 1 is repaired by pass 2
    chunks = F.stream(img, [5], passes=2)
    starts = 3
    t, p = chunks[starts + 10]
    bad = t[:20] + ("0" if t[20] != "0" else "1") + t[21:]
    assert t[20] in "0123456789ABCDEF"
    chunks[starts + 10] = (bad, p)
    out, rb, _ = run(wire(chunks), 5, fl0)
    check("corrupted record, second pass fills the gap", rb and app_ok(out, img))

    # 4. one pass with a dropped record: no commit, app marked invalid, waits
    chunks = F.stream(img, [5], passes=1)
    t, p = chunks[starts + 4]
    chunks[starts + 4] = (t.split(F.FILL, 1)[1], p)     # drop the page's first record
    out, rb, sess = run(wire(chunks), 5, fl0)
    check("missing page: COMMIT refused, stays in bootloader", not rb and sess)
    check("missing page: app start erased (won't boot half an image)", out[F.APP_START] == 0xFF)

    # 5. not a target: nothing changes
    out, rb, sess = run(wire(F.stream(img, [3, 4], passes=2)), 5, fl0)
    check("other ID: flash unchanged, no session", out == fl0 and not rb and not sess)

    # 6. COMMIT with the wrong CRC is refused
    chunks = F.stream(img, [5], passes=2)
    wrong = F.record(0, F.T_COMMIT, len(img).to_bytes(2, "big") + ((F.crc16(img) ^ 1).to_bytes(2, "big")))
    chunks = [c for c in chunks if not c[0].startswith(":0400000C")] + [(wrong, 0.1)]
    out, rb, sess = run(wire(chunks), 5, fl0)
    check("wrong CRC: refused", not rb and sess)

    # 7. power cut half way: app start erased, then a full retry works
    w = wire(F.stream(img, [5], passes=1))
    out, rb, _ = run(w[:len(w) // 2], 5, fl0)
    check("cut mid-transfer: app start erased", not rb and out[F.APP_START] == 0xFF)
    out2, rb, _ = run(wire(F.stream(img, [5], passes=2)), 5, out)
    check("retry after cut: new app", rb and app_ok(out2, img))

    # 8. without the page pauses, characters are lost during flash writes
    out, rb, _ = run(wire(F.stream(img, [5], passes=1)), 5, fl0)
    check("one pass with page pauses: enough", rb and app_ok(out, img))
    nopause = b"".join(t.encode("latin-1") for t, _ in F.stream(img, [5], passes=1))
    out, rb, _ = run(nopause, 5, fl0)
    check("one pass without page pauses: fails (record after each page write lost)", not rb)
    nopause = b"".join(t.encode("latin-1") for t, _ in F.stream(img, [5], passes=2))
    out, rb, _ = run(nopause, 5, fl0)
    check("two passes without pauses: second pass fills the gaps", rb and app_ok(out, img))
    nofill = wire([(t.replace(F.FILL, ""), p) for t, p in F.stream(img, [5], passes=2)])
    out, rb, _ = run(nofill, 5, fl0)
    check("no 0xFF fill after records: fails (the fill matters)", not rb)

    # 9. broadcast to all 12 modules: each one takes it
    for mid in (0, 7, 11):
        out, rb, _ = run(wire(F.stream(img, list(range(12)), passes=2)), mid, fl0)
        check(f"broadcast reaches module {mid}", rb and app_ok(out, img))

    # 9b. recovery mode: START repeated many times erases page 0 only once
    out, rb, sess = run(wire([(F.start_record([5]), 0.02)] * 200), 5, fl0)
    check("200 x START: app page erased once (flash wear)", sess and run.erases == 1 and out[F.APP_START] == 0xFF)

    # 10. images built for the wrong address are refused by the host
    try:
        F.app_image(to_ihex(img_raw, base=0))
        check("hex at 0x0000 refused", False)
    except F.HexError:
        check("hex at 0x0000 refused", True)

    # 11. the real firmware build, if present (make app)
    real = os.path.join(ROOT, "firmware", "bootloader", "build", "app.hex")
    if os.path.exists(real):
        with open(real) as f:
            rimg = F.app_image(f.read())
        out, rb, _ = run(wire(F.stream(rimg, [5], passes=2)), 5, fl0)
        check(f"real build/app.hex ({len(rimg)} bytes) goes through", rb and app_ok(out, rimg))
    else:
        print("  skip real build (run make app)")
    print(f"stream: {len(img)} bytes, ~{F.estimate_s(img, 2):.0f} s for 2 passes")
    if fails:
        print(f"{len(fails)} FAILED")
        sys.exit(1)
    print("all passed")


if __name__ == "__main__":
    main()
