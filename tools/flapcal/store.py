"""Calibration storage. The host JSON is the source of truth: EEPROM is wiped
by reflashing and can be corrupted by 12 V sags, so it gets re-pushed from here."""

import json
import os
import threading
import time

import cv2

from .camera import Geometry
from .reel import DEFAULT_REEL, NUM_FLAPS
from .vision import VisionParams

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "calibration")

DEFAULT_RIG = {
    "port": "/dev/cu.usbserial-A5069RR4",
    "camera_index": 0,
    "reel": DEFAULT_REEL,
    "geometry": Geometry().to_dict(),
    "vision": VisionParams().to_dict(),
    "timing": {"ms_per_step": 1.3, "gap_s": 0.03, "still_s": 0.15},
    "receive_only": [1],
}


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class Store:
    def __init__(self, root=ROOT):
        self.root = root
        os.makedirs(os.path.join(root, "refs"), exist_ok=True)
        os.makedirs(os.path.join(root, "sessions"), exist_ok=True)
        self.lock = threading.RLock()
        self.rig = self._load("rig.json", DEFAULT_RIG)
        for k, v in DEFAULT_RIG.items():
            self.rig.setdefault(k, v)
        self.modules = self._load("modules.json", {})

    def _load(self, name, default):
        p = os.path.join(self.root, name)
        if os.path.exists(p):
            with open(p) as f:
                return json.load(f)
        return json.loads(json.dumps(default))

    def _save(self, name, data):
        p = os.path.join(self.root, name)
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, p)

    def save_rig(self):
        with self.lock:
            self._save("rig.json", self.rig)

    def save_modules(self):
        with self.lock:
            self._save("modules.json", self.modules)

    # -- modules -----------------------------------------------------------
    def module(self, mid):
        with self.lock:
            m = self.modules.setdefault(str(mid), {})
            m.setdefault("reel", self.rig["reel"])
            m.setdefault("can_reply", int(mid) not in self.rig.get("receive_only", []))
            m.setdefault("offset", 2832)
            m.setdefault("total", 4096)
            m.setdefault("map", {})
            m.setdefault("windows", {})
            m.setdefault("history", [])
            return m

    def update_module(self, mid, note, **fields):
        with self.lock:
            m = self.module(mid)
            m.update(fields)
            m["history"] = (m["history"] + [{"t": _now(), "note": note,
                                              "offset": m["offset"], "total": m["total"]}])[-50:]
            self.save_modules()
            return m

    def export_frontend(self):
        """Write the frontend/app.py settings.json fragment (offsets,
        calibrations, tuned_chars) so the display app can use the results."""
        out = {"offsets": {}, "calibrations": {}, "tuned_chars": {}}
        with self.lock:
            for mid, m in self.modules.items():
                out["offsets"][mid] = m.get("offset", 2832)
                out["calibrations"][mid] = m.get("total", 4096)
                out["tuned_chars"][mid] = {str(k): v for k, v in m.get("map", {}).items()}
        p = os.path.join(self.root, "frontend_settings_export.json")
        with open(p, "w") as f:
            json.dump(out, f, indent=2, sort_keys=True)
        return p

    # -- reference crops (per module, per flap index) ----------------------
    def ref_path(self, mid, idx):
        return os.path.join(self.root, "refs", str(mid), f"{int(idx):02d}.png")

    def save_ref(self, mid, idx, crop):
        p = self.ref_path(mid, idx)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        cv2.imwrite(p, crop)

    def load_refs(self, mid):
        refs = {}
        for idx in range(NUM_FLAPS):
            p = self.ref_path(mid, idx)
            if os.path.exists(p):
                refs[idx] = cv2.imread(p, cv2.IMREAD_GRAYSCALE)
        return refs

    # alignment reference (see camera.fingerprint)
    def align_path(self):
        return os.path.join(self.root, "align_ref.npy")

    def save_align(self, fp):
        import numpy as np
        np.save(self.align_path(), fp)

    def load_align(self):
        import numpy as np
        p = self.align_path()
        return np.load(p) if os.path.exists(p) else None

    def new_session(self, kind):
        p = os.path.join(self.root, "sessions", time.strftime("%Y%m%d-%H%M%S") + "-" + kind)
        os.makedirs(p, exist_ok=True)
        return p
