"""RS-485 bus access for firmware v7.

Rules (see docs/calibration-suite-design.md section 2):
- every command goes out in a single write, followed by a gap, because the
  firmware auto-commits partial numeric commands after 50 ms of silence;
- 'd' and 'c' are only ever sent to one module (replies would collide);
- motion commands send no reply, so completion is judged by the camera.
"""

import re
import threading
import time

DUMP_RE = re.compile(r"m(\d+)d:(-?\d+):(-?\d+):?([0-9=,]*)")
CAL_RE = re.compile(r"m(\d+):(\d+)")
VER_RE = re.compile(r"m(\d+)v:(\d+)")


class BusError(Exception):
    pass


class Bus:
    """Serial transport. Subclasses override _write/_readline (see sim.py)."""

    def __init__(self, port, baud=9600, gap_s=0.03):
        import serial  # pyserial

        self.ser = serial.Serial(port, baud, timeout=0.05)
        self.gap_s = gap_s
        self.lock = threading.RLock()
        self.log = None  # optional callable(str)
        # callables(cmd, origin) told about every command sent; the display
        # driver uses this to notice flaps moved by someone else
        self.listeners = []

    # -- transport ---------------------------------------------------------
    def _write(self, data: bytes):
        self.ser.write(data)
        self.ser.flush()

    def _readline(self, timeout):
        end = time.time() + timeout
        buf = b""
        while time.time() < end:
            chunk = self.ser.read(1)
            if not chunk:
                continue
            if chunk == b"\n":
                return buf.decode("ascii", "replace").strip()
            buf += chunk
        return None

    def _flush_input(self):
        self.ser.reset_input_buffer()

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    # -- protocol ----------------------------------------------------------
    def send(self, cmd, origin=None):
        if not cmd.endswith("\n"):
            cmd += "\n"
        with self.lock:
            self._write(cmd.encode("ascii"))
            if self.log:
                self.log(f"→ {cmd.strip()}")
            for fn in list(getattr(self, "listeners", ())):
                try:
                    fn(cmd.rstrip("\r\n"), origin)
                except Exception:
                    pass
            time.sleep(self.gap_s)

    def _query(self, cmd, regex, timeout):
        with self.lock:
            self._flush_input()
            self.send(cmd)
            end = time.time() + timeout
            while time.time() < end:
                line = self._readline(max(0.01, end - time.time()))
                if line is None:
                    continue
                if self.log:
                    self.log(f"← {line}")
                m = regex.search(line)
                if m:
                    # firmware keeps its RS-485 driver on for 100 ms after a
                    # reply (delay(100) before DE LOW): anything sent in that
                    # window collides and is lost
                    time.sleep(0.2)
                    return m
            return None

    def dump(self, mid, timeout=2.0):
        """Return {'offset','total','map'} or None if the module didn't reply."""
        m = self._query(f"m{mid}d", DUMP_RE, timeout)
        if not m or int(m.group(1)) != int(mid):
            return None
        mp = {}
        if m.group(4):
            for part in m.group(4).split(","):
                if "=" in part:
                    i, p = part.split("=")
                    mp[int(i)] = int(p)
        return {"offset": int(m.group(2)), "total": int(m.group(3)), "map": mp}

    def version(self, mid, timeout=1.0):
        """Firmware version (v8+ answers 'v'), or None (older firmware,
        receive-only module, or no reply)."""
        m = self._query(f"m{mid}v", VER_RE, timeout)
        if not m or int(m.group(1)) != int(mid):
            return None
        return int(m.group(2))

    def measure_total(self, mid, timeout=20.0):
        """Run 'c' on one module; returns measured steps/rev or None."""
        m = self._query(f"m{mid}c", CAL_RE, timeout)
        if not m or int(m.group(1)) != int(mid):
            return None
        return int(m.group(2))

    # convenience wrappers
    def home(self, mid="*"):
        self.send(f"m{mid}h")

    def goto(self, pos, mid="*"):
        self.send(f"m{mid}g{int(pos)}")

    def show_index(self, idx, mid="*"):
        self.send(f"m{mid}+{int(idx)}")

    def set_offset(self, mid, offset):
        self.send(f"m{mid}o{int(offset)}")

    def set_total(self, mid, total):
        self.send(f"m{mid}t{int(total)}")

    def write_map(self, mid, idx, pos):
        self.send(f"m{mid}w{int(idx)}:{int(pos)}")

    def erase_map(self, mid):
        self.send(f"m{mid}e")
