"""Camera capture, row geometry and settle detection."""

import threading
import time
from dataclasses import dataclass, field, asdict

import cv2
import numpy as np

from .vision import signature, sig_dist


@dataclass
class Row:
    """One row of modules as a quad in camera pixels, split into equal cells."""

    quad: list
    ids: list                    # left to right
    inset_x: float = 0.12
    inset_y: float = 0.08
    cell_w: int = 64
    cell_h: int = 96

    @property
    def n(self):
        return len(self.ids)

    def _matrix(self):
        w, h = self.cell_w * self.n, self.cell_h
        src = np.array(self.quad, dtype=np.float32)
        dst = np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float32)
        return cv2.getPerspectiveTransform(src, dst), (w, h)

    def warp(self, frame):
        m, size = self._matrix()
        gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return cv2.warpPerspective(gray, m, size)

    def cells(self, frame):
        """Dict module id -> grayscale crop of its character window."""
        if not self.ids:
            return {}
        row = self.warp(frame)
        ix = int(self.cell_w * self.inset_x)
        iy = int(self.cell_h * self.inset_y)
        out = {}
        for i, mid in enumerate(self.ids):
            x0 = i * self.cell_w
            out[mid] = row[iy:self.cell_h - iy, x0 + ix:x0 + self.cell_w - ix]
        return out

    def cell_polys(self):
        """Cell outlines (after inset) back in camera pixels, for overlays."""
        if not self.ids:
            return []
        m, _ = self._matrix()
        inv = np.linalg.inv(m)
        ix = self.cell_w * self.inset_x
        iy = self.cell_h * self.inset_y
        polys = []
        for i in range(self.n):
            x0 = i * self.cell_w
            pts = np.array([[[x0 + ix, iy], [x0 + self.cell_w - ix, iy],
                             [x0 + self.cell_w - ix, self.cell_h - iy], [x0 + ix, self.cell_h - iy]]],
                           dtype=np.float32)
            polys.append(cv2.perspectiveTransform(pts, inv)[0].astype(int))
        return polys


DEFAULT_QUAD = [[200, 300], [1080, 300], [1080, 420], [200, 420]]  # TL TR BR BL


@dataclass
class Geometry:
    """The display as rows of modules, top row first. Each row is its own
    quad (TL TR BR BL) split into equal cells; insets and cell size are
    shared. Old rig.json files with a single quad/ids load as one row."""

    rows: list = field(default_factory=lambda: [{"quad": DEFAULT_QUAD, "ids": list(range(12))}])
    inset_x: float = 0.12
    inset_y: float = 0.08
    cell_w: int = 64
    cell_h: int = 96

    def to_dict(self):
        d = asdict(self)
        d["ids"] = self.ids  # derived, for readers of rig.json
        return d

    @classmethod
    def from_dict(cls, d):
        d = dict(d or {})
        if "rows" not in d and "quad" in d:   # single-row rig.json from before rows
            d["rows"] = [{"quad": d["quad"], "ids": d.get("ids", list(range(12)))}]
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        g = cls(**known)
        g.rows = [{"quad": [[float(x), float(y)] for x, y in r["quad"]],
                   "ids": [int(i) for i in r.get("ids", [])]} for r in g.rows]
        return g

    def row_objs(self):
        return [Row(r["quad"], r["ids"], self.inset_x, self.inset_y, self.cell_w, self.cell_h)
                for r in self.rows]

    @property
    def ids(self):
        """All module ids in reading order: top row left to right, then the next row."""
        return [i for r in self.rows for i in r["ids"]]

    @property
    def n(self):
        return len(self.ids)

    @property
    def quads(self):
        return [r["quad"] for r in self.rows]

    def cells(self, frame):
        """Dict module id -> grayscale crop of its character window."""
        out = {}
        for r in self.row_objs():
            out.update(r.cells(frame))
        return out

    def cell_polys(self):
        """Cell outlines in camera pixels, in the order of self.ids."""
        return [p for r in self.row_objs() for p in r.cell_polys()]


class Camera:
    """Background capture thread that always holds the newest frame."""

    def __init__(self, index=0, width=1920, height=1080):
        self.index, self.width, self.height = index, width, height
        self.status = "starting"
        self._frame = None
        self._ts = 0.0
        self._seq = 0
        self._cond = threading.Condition()
        self._running = True
        self.cap = None
        self._open()
        if not self.cap.isOpened():
            raise RuntimeError(
                f"Could not open camera {index}. On macOS, grant camera access to the terminal "
                "running this tool (System Settings → Privacy & Security → Camera).")
        threading.Thread(target=self._loop, daemon=True).start()

    def _open(self):
        if self.cap is not None:
            self.cap.release()
        backend = cv2.CAP_AVFOUNDATION if hasattr(cv2, "CAP_AVFOUNDATION") else cv2.CAP_ANY
        self.cap = cv2.VideoCapture(self.index, backend)
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)

    def _loop(self):
        """Keep the newest frame. Watchdog: if the camera stops delivering, or
        only delivers flat grey frames, for 3 s, reopen it."""
        last_good = time.time()
        while self._running:
            ok, frame = self.cap.read()
            now = time.time()
            good = ok and frame is not None and float(frame[::8, ::8].std()) > 3.0
            if good:
                last_good = now
                if self.status != "ok":
                    print(f"[camera] ok ({frame.shape[1]}x{frame.shape[0]})", flush=True)
                self.status = "ok"
                with self._cond:
                    self._frame, self._ts = frame, now
                    self._seq += 1
                    self._cond.notify_all()
                continue
            if not ok:
                time.sleep(0.02)
            if now - last_good > 3.0:
                self.status = "no frames" if not ok else "flat grey frames"
                print(f"[camera] {self.status} for 3 s — reopening camera {self.index}", flush=True)
                try:
                    self._open()
                except Exception as e:
                    print(f"[camera] reopen failed: {e}", flush=True)
                    time.sleep(1.0)
                last_good = time.time()

    def latest(self):
        with self._cond:
            return self._frame, self._ts, self._seq

    def next_frame(self, after_seq, timeout=2.0):
        """Block until a frame newer than after_seq exists."""
        with self._cond:
            self._cond.wait_for(lambda: self._seq > after_seq, timeout)
            return self._frame, self._ts, self._seq

    def close(self):
        self._running = False
        self.cap.release()


def wait_settled(cam, geom, vp, min_wait, still_s=0.15, timeout=3.0, cancel=None, ids=None):
    """Wait min_wait (expected motion time), then until every cell is still
    for still_s. Returns the last frame. The firmware sends no move ACK, so
    this is how we know a move is done."""
    time.sleep(max(0.0, min_wait))
    t0 = time.time()
    _, ts, seq = cam.latest()
    frame, ts, seq = cam.next_frame(seq)
    watch = lambda f: {k: c for k, c in geom.cells(f).items() if ids is None or k in ids}
    prev = {k: signature(c, vp) for k, c in watch(frame).items()}
    still_since = time.time()
    while time.time() - t0 < timeout:
        if cancel and cancel():
            break
        frame, ts, seq = cam.next_frame(seq)
        cur = {k: signature(c, vp) for k, c in watch(frame).items()}
        moving = any(sig_dist(prev[k], cur[k], vp) > vp.settle_thresh for k in cur)
        prev = cur
        if moving:
            still_since = time.time()
        elif time.time() - still_since >= still_s:
            return frame
    return frame


# ---------------------------------------------------------------------------
# alignment guard: did the camera or the row move since the rig was saved?
# ---------------------------------------------------------------------------

def _row_region(geom, frame_shape, margin=0.25):
    q = np.array([p for quad in geom.quads for p in quad], np.float32)
    x0, y0 = q.min(axis=0)
    x1, y1 = q.max(axis=0)
    row_h = max(np.ptp(np.array(quad, np.float32)[:, 1]) for quad in geom.quads)
    mx, my = (x1 - x0) * 0.05, row_h * margin
    h, w = frame_shape[:2]
    return (int(max(0, x0 - mx)), int(max(0, y0 - my)), int(min(w, x1 + mx)), int(min(h, y1 + my)))


def fingerprint(frame, geom):
    """Edge image of the row and its surroundings with the flap windows
    blanked, so changing characters don't count — only the housing does."""
    gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    x0, y0, x1, y1 = _row_region(geom, gray.shape)
    crop = gray[y0:y1, x0:x1].copy()
    for poly in geom.cell_polys():
        cv2.fillPoly(crop, [poly - np.array([x0, y0])], int(np.median(crop)))
    crop = cv2.resize(crop, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    edges = cv2.Canny(cv2.GaussianBlur(crop, (5, 5), 0), 40, 120).astype(np.float32)
    return cv2.GaussianBlur(edges, (9, 9), 0)


def alignment_vector(ref, cur):
    """(dx, dy) full-resolution pixel shift of cur relative to ref, or None."""
    if ref is None or cur is None or ref.shape != cur.shape:
        return None
    win = cv2.createHanningWindow(ref.shape[::-1], cv2.CV_32F)
    (dx, dy), _ = cv2.phaseCorrelate(ref, cur, win)
    return float(dx * 2.0), float(dy * 2.0)


def alignment_shift(ref, cur):
    """Pixel shift distance (full-resolution) between two fingerprints."""
    v = alignment_vector(ref, cur)
    return None if v is None else float(np.hypot(*v))


def shifted(geom, dx, dy):
    """Copy of geom with every row quad moved by (dx, dy) pixels."""
    g = Geometry.from_dict(geom.to_dict())
    for r in g.rows:
        r["quad"] = [[p[0] + dx, p[1] + dy] for p in r["quad"]]
    return g
