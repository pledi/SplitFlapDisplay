"""Sends frames to the modules: only what changed, with a transition, and
never more than `max_moving` motors started at once.

The firmware gives no feedback while moving, so the driver keeps what it
believes each module shows. Commands that someone else sends on the bus
(flapcal's Text tab, the editor, a calibration job, a home) mark the
affected modules as unknown; they are repaired on the next full send.
"""

import random
import re
import threading
import time

from .reel import FLAP_CHARS, NUM_FLAPS

CMD_RE = re.compile(r"^m(\*{1,2}|\d+)(.)")
MOVES = set("-+gh")     # commands that move a reel
STEPS_PER_REV = 4096


class Driver:
    ORIGIN = "display"

    def __init__(self, bus, settings, log=None):
        self.bus = bus
        self.settings = settings            # callable → settings dict
        self.log = log or (lambda m: None)
        self.lock = threading.Lock()
        self.shown = {}                     # module id → firmware code, missing = unknown
        self.busy_until = {}                # module id → time its move should be done
        if not hasattr(bus, "listeners"):
            bus.listeners = []
        bus.listeners.append(self._heard)

    # -- state -------------------------------------------------------------
    def _heard(self, cmd, origin):
        if origin == self.ORIGIN:
            return
        m = CMD_RE.match(cmd)
        if not m or m.group(2) not in MOVES and m.group(2) != "c":
            return
        target = m.group(1)
        with self.lock:
            if target.startswith("*"):
                self.shown.clear()
            else:
                self.shown.pop(int(target), None)

    def invalidate(self, mids=None):
        with self.lock:
            if mids is None:
                self.shown.clear()
            else:
                for mid in mids:
                    self.shown.pop(mid, None)

    def move_time(self, old, new):
        """Rough seconds for a move (reels only turn forward)."""
        if old is None:
            flaps = NUM_FLAPS          # unknown start: assume up to a full turn (+ homing)
        else:
            flaps = (FLAP_CHARS.index(new) - FLAP_CHARS.index(old)) % NUM_FLAPS
        return flaps * STEPS_PER_REV / NUM_FLAPS * float(self.settings().get("ms_per_step", 1.05)) / 1000.0

    # -- sending -----------------------------------------------------------
    def ensure_auto_home(self):
        """Turn "home on boot" on in every module. With it off, the firmware
        saves its position to EEPROM after every move, which wears the
        EEPROM out within months on a busy digit (~100k write cycles).
        Nothing here turns it off; the old bench tool and frontend could.
        Costs one EEPROM byte write per module, so only once per start."""
        self.bus.send("m*a1", origin=self.ORIGIN)

    def rehome(self):
        """Home every module (fixes drift). Returns the time to wait before
        sending anything else."""
        self.bus.send("m*h", origin=self.ORIGIN)
        self.invalidate()
        return 2 * STEPS_PER_REV * float(self.settings().get("ms_per_step", 1.05)) / 1000.0 + 2.0

    def show(self, cells, cancelled=lambda: False):
        """cells: [(module id, code, column)], in reading order. Sends the
        ones that differ from what is shown (unknown counts as different).
        Returns the number of modules sent."""
        s = self.settings()
        with self.lock:
            todo = [(mid, code, col) for mid, code, col in cells if self.shown.get(mid) != code]
        if not todo:
            return 0
        how = s.get("transition", "wave")
        delay = max(0.0, float(s.get("wave_ms", 80))) / 1000.0
        if how == "wave":
            groups = {}
            for item in todo:
                groups.setdefault(item[2], []).append(item)
            batches = [groups[c] for c in sorted(groups)]
        elif how == "random":
            random.shuffle(todo)
            batches = [[item] for item in todo]
        else:
            batches, delay = [todo], 0.0
        limit = int(s.get("max_moving", 0) or 0)
        for n, batch in enumerate(batches):
            if cancelled():
                break
            if n and delay:
                time.sleep(delay)
            for mid, code, _ in batch:
                if limit:
                    self._wait_for_room(limit, cancelled)
                with self.lock:
                    old = self.shown.get(mid)
                self.bus.send(f"m{mid}-{code}", origin=self.ORIGIN)
                with self.lock:
                    self.shown[mid] = code
                    self.busy_until[mid] = time.time() + self.move_time(old, code)
        return len(todo)

    def _wait_for_room(self, limit, cancelled):
        while not cancelled():
            now = time.time()
            with self.lock:
                moving = sorted(t for t in self.busy_until.values() if t > now)
            if len(moving) < limit:
                return
            time.sleep(max(0.02, min(0.5, moving[0] - now)))
