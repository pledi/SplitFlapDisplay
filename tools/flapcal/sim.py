"""Fake camera for the simulated modules (see tools/flapdisplay/sim.py).

Lets the whole calibration pipeline run without hardware:
    .venv/bin/python -m tools.flapcal serve --sim
"""

import threading
import time

import cv2
import numpy as np

from tools.flapdisplay.reel import appearance
from tools.flapdisplay.sim import SimModule, SimWorld, SimBus, HALL_WIDTH  # noqa: F401 (re-exported)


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
