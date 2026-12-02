"""Simulated row of modules: firmware v7 emulation + physics + fake camera.

Lets the whole calibration pipeline run without hardware:
    .venv/bin/python -m tools.flapcal serve --sim
"""

import queue
import random
import re
import threading
import time

import cv2
import numpy as np

from .bus import Bus
from .reel import appearance, NUM_FLAPS

HALL_WIDTH = 60


class SimModule:
    def __init__(self, mid, rng, can_reply=True, jitter=20, print_noise=10):
        self.mid = mid
        self.rng = rng
        self.can_reply = can_reply
        self.jitter = jitter
        self.T = rng.choice([4094, 4096])            # true steps per revolution
        phase = rng.randrange(self.T)
        w = self.T / NUM_FLAPS
        # absolute motor step where flap k starts showing (3D-print variation)
        self.bounds = [int(phase + k * w + rng.uniform(-print_noise, print_noise)) % self.T
                       for k in range(NUM_FLAPS)]
        self.hall = rng.randrange(self.T)
        self._hall_j = rng.randint(-jitter, jitter)
        self.a = rng.randrange(self.T)               # absolute motor position
        # fault injection (tests): stuck=(k, n) keeps flap k showing for the
        # next n flaps; slip = chance per step that the drum doesn't follow
        self.stuck, self.slip = None, 0.0
        # firmware state (EEPROM defaults)
        self.offset, self.total, self.map = 2832, 4096, {}
        self.cur_pos, self.cur_idx, self.last_hall = 0, -1, False
        self.home()

    # physics
    def hall_active(self):
        d = (self.a - (self.hall + self._hall_j)) % self.T
        return d < HALL_WIDTH

    def visible(self):
        am = self.a % self.T
        best, best_d = 0, None
        for k, b in enumerate(self.bounds):
            d = (am - b) % self.T
            if best_d is None or d < best_d:
                best, best_d = k, d
        if self.stuck:
            k, n = self.stuck
            if 0 < (best - k) % NUM_FLAPS <= n:
                return k
        return best

    def step(self, n=1):
        for _ in range(int(n)):
            h = self.hall_active()
            if h and not self.last_hall:
                self.cur_pos = self.total - self.offset
            self.last_hall = h
            if not (self.slip and self.rng.random() < self.slip):
                self.a = (self.a + 1) % self.T
            if (self.a - self.hall) % self.T == self.T // 2:  # far from the magnet
                self._hall_j = self.rng.randint(-self.jitter, self.jitter)
            self.cur_pos = (self.cur_pos + 1) % max(1, self.total)

    # firmware commands
    def home(self):
        s = 0
        while self.hall_active() and s < 4000:   # firmware: step off the magnet first
            self.step()
            s += 1
        s = 0
        while not self.hall_active() and s < self.total + 500:
            self.step()
            s += 1
        self.step(self.offset)
        self.cur_pos, self.cur_idx = 0, 0

    def goto(self, pos):
        n = pos - self.cur_pos
        if n < 0:
            n += self.total
        self.step(n)
        self.cur_idx = -2

    def move_to_index(self, t):
        if not 0 <= t < NUM_FLAPS or t == self.cur_idx:
            return
        if self.cur_idx == -1:
            self.home()
        target = self.map.get(t, t * self.total // NUM_FLAPS)
        n = target - self.cur_pos
        if n < 0:
            n += self.total
        self.step(n)
        self.cur_idx = t

    def dump_line(self):
        mp = ",".join(f"{i}={p}" for i, p in sorted(self.map.items()))
        return f"m{self.mid:02d}d:{self.offset}:{self.total}:{mp}"


CMD_RE = re.compile(r"^m(\*{1,2}|\d+)(.)(.*)$")


class SimWorld:
    def __init__(self, ids, seed=1, receive_only=()):
        rng = random.Random(seed)
        self.modules = {i: SimModule(i, rng, can_reply=i not in receive_only) for i in ids}
        self.ids = list(ids)
        self.lock = threading.Lock()
        self.out = queue.Queue()

    def handle(self, line):
        m = CMD_RE.match(line.lstrip().rstrip("\r\n"))  # keep a trailing space: "m3- " shows blank
        if not m:
            return
        target, cmd, arg = m.groups()
        with self.lock:
            for mod in self.modules.values():
                if target.startswith("*") or int(target) == mod.mid:
                    self._apply(mod, cmd, arg)

    def _apply(self, mod, cmd, arg):
        num = int(arg) if arg.lstrip("-").isdigit() else None
        if cmd == "h":
            mod.home()
        elif cmd == "g" and num is not None:
            mod.goto(num)
        elif cmd == "+" and num is not None:
            mod.move_to_index(num)
        elif cmd == "-" and arg:
            from .reel import FLAP_CHARS
            i = FLAP_CHARS.find(arg[0])
            if i >= 0:
                mod.move_to_index(i)
        elif cmd == "o" and num is not None:
            mod.offset = num
        elif cmd == "t" and num is not None:
            mod.total = num
        elif cmd == "s" and num is not None:
            mod.step(num)
            mod.offset += num
        elif cmd == "e":
            mod.map = {}
        elif cmd == "i" and num is not None:
            mod.mid = num
        elif cmd == "w" and ":" in arg:
            i, p = (int(x) for x in arg.split(":"))
            if p == 65535:
                mod.map.pop(i, None)
            else:
                mod.map[i] = p
        elif cmd == "v" and mod.can_reply:
            self.out.put(f"m{mod.mid:02d}v:{getattr(mod, 'fw', 8)}")
        elif cmd == "b":
            mod.home()                       # restarts; the sim has no bootloader
        elif cmd == "d" and mod.can_reply:
            self.out.put(mod.dump_line())
        elif cmd == "c":
            measured = mod.T
            mod.total = measured
            if mod.can_reply:
                self.out.put(f"m{mod.mid:02d}:{measured}")
            mod.home()

    def snapshot(self):
        with self.lock:
            return [(i, self.modules[i].visible()) for i in self.ids]


class SimBus(Bus):
    def __init__(self, world, gap_s=0.0):
        self.world = world
        self.gap_s = gap_s
        self.lock = threading.RLock()
        self.log = None

    def _write(self, data):
        for line in data.decode("latin-1").splitlines():
            self.world.handle(line)

    def _readline(self, timeout):
        try:
            return self.world.out.get(timeout=timeout)
        except queue.Empty:
            return None

    def _flush_input(self):
        while not self.world.out.empty():
            self.world.out.get_nowait()

    def close(self):
        pass


# Default geometry that matches the rendered frame below. Row 0 is the top
# row; further rows sit SIM_ROW_PITCH lower.
SIM_X0, SIM_PITCH, SIM_Y0, SIM_H, SIM_ROW_PITCH = 140, 84, 60, 140, 200


def sim_quad(n, row=0):
    y0 = SIM_Y0 + row * SIM_ROW_PITCH
    x1 = SIM_X0 + n * SIM_PITCH
    return [[SIM_X0, y0], [x1, y0], [x1, y0 + SIM_H], [SIM_X0, y0 + SIM_H]]


class SimCamera:
    """Renders the world on demand. Same interface as camera.Camera."""

    def __init__(self, world, reel="standard-v1", size=(1280, 720), rows=None):
        self.world = world
        self.rows = rows or [list(world.ids)]   # ids per row, top row first
        self.table = appearance(reel)
        self.size = size
        self._seq = 0
        self._lock = threading.Lock()
        self._np_rng = np.random.default_rng(0)

    def _render(self):
        w, h = self.size
        img = np.full((h, w, 3), 28, np.uint8)
        where = {mid: (i, r) for r, ids in enumerate(self.rows) for i, mid in enumerate(ids)}
        for mid, idx in self.world.snapshot():
            if mid not in where:
                continue
            i, r = where[mid]
            x = SIM_X0 + i * SIM_PITCH
            y0 = SIM_Y0 + r * SIM_ROW_PITCH
            cv2.rectangle(img, (x + 2, y0 - 10), (x + SIM_PITCH - 2, y0 + SIM_H + 10), (55, 55, 55), -1)
            cv2.rectangle(img, (x + 10, y0), (x + SIM_PITCH - 10, y0 + SIM_H), (12, 12, 12), -1)
            cv2.line(img, (x + 10, y0 + SIM_H // 2), (x + SIM_PITCH - 10, y0 + SIM_H // 2), (30, 30, 30), 1)
            g = self.table[idx]
            if g:
                cx, cy = x + SIM_PITCH // 2, y0 + SIM_H // 2
                if g == "°":
                    cv2.circle(img, (cx, cy - 25), 12, (235, 235, 235), 5)
                else:
                    (tw, th), _ = cv2.getTextSize(g, cv2.FONT_HERSHEY_SIMPLEX, 2.6, 6)
                    cv2.putText(img, g, (cx - tw // 2, cy + th // 2), cv2.FONT_HERSHEY_SIMPLEX,
                                2.6, (235, 235, 235), 6, cv2.LINE_AA)
            cv2.putText(img, str(mid), (x + 30, y0 + SIM_H + 40), cv2.FONT_HERSHEY_SIMPLEX,
                        0.6, (120, 120, 120), 1)
        noise = self._np_rng.normal(0, 4, img.shape)
        return np.clip(img + noise, 0, 255).astype(np.uint8)

    def latest(self):
        with self._lock:
            self._seq += 1
            return self._render(), time.time(), self._seq

    def next_frame(self, after_seq, timeout=2.0):
        return self.latest()

    def close(self):
        pass
