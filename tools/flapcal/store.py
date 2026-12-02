"""Calibration storage. The host JSON is the source of truth: EEPROM is wiped
by reflashing and can be corrupted by 12 V sags, so it gets re-pushed from here."""

import glob
import json
import os
import re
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
        self.apps = self._load("apps.json", {})   # app name -> settings (see apps.py)
        for mid in list(self.modules):   # seed the timeline once, from what is stored now
            if not self.snapshots(mid, sessions=False):
                self.snapshot(mid, "initial (modules.json)")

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

    def save_apps(self):
        with self.lock:
            self._save("apps.json", self.apps)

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
            # callers often edit m["map"] in place before calling, so compare
            # against the newest snapshot instead of "before/after" here
            self.snapshot(mid, note, verified="last_verified" in fields)
            return m

    # -- snapshots: every distinct calibration a module ever had -----------
    # modules.json only keeps the newest map; history[] has no maps. Restoring
    # yesterday's calibration (module 2, 2026-11-28) needed a session's
    # before.json. Snapshots make every earlier state restorable.
    def _snap_dir(self, mid):
        return os.path.join(self.root, "snapshots", str(mid))

    @staticmethod
    def _cfg(m):
        return {"offset": int(m["offset"]), "total": int(m["total"]),
                "map": {str(k): int(v) for k, v in sorted(m.get("map", {}).items(), key=lambda kv: int(kv[0]))}}

    def snapshot(self, mid, note, verified=False):
        """Save the module's current config if it differs from the newest
        snapshot; a verify of an unchanged config marks that snapshot
        verified instead. Returns the snapshot id or None."""
        with self.lock:
            cfg = self._cfg(self.module(mid))
            snaps = self.snapshots(mid, sessions=False)
            if snaps:
                last = self.load_snapshot(mid, snaps[0]["id"])
                if last and self._cfg(last) == cfg:
                    if verified and not last.get("verified"):
                        last["verified"] = True
                        last["note"] += " · verified"
                        self._write_snap(mid, snaps[0]["id"], last)
                    return None
            base = time.strftime("%Y%m%d-%H%M%S") + "-" + (re.sub(r"[^a-z0-9]+", "-", note.lower()).strip("-")[:40] or "change")
            sid, n = base, 1
            while os.path.exists(os.path.join(self._snap_dir(mid), sid + ".json")):
                n += 1
                sid = f"{base}-{n}"
            self._write_snap(mid, sid, {"t": _now(), "ts": time.time(), "note": note, "verified": bool(verified), **cfg})
            return sid

    def _write_snap(self, mid, sid, data):
        d = self._snap_dir(mid)
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, sid + ".json.tmp")
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, os.path.join(d, sid + ".json"))

    def snapshots(self, mid, sessions=True):
        """Newest first: [{id, t, note, verified, offset, total, n_map, kind}].
        With sessions=True, also the before.json of calibration sessions
        (state before each calibration run)."""
        out = []
        for p in glob.glob(os.path.join(self._snap_dir(mid), "*.json")):
            try:
                with open(p) as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            out.append({"id": os.path.basename(p)[:-5], "t": d.get("t", ""), "note": d.get("note", ""),
                        "verified": bool(d.get("verified")), "offset": d.get("offset"), "total": d.get("total"),
                        "n_map": len(d.get("map", {})), "kind": "snapshot", "ts": d.get("ts") or os.path.getmtime(p)})
        if sessions:
            for p in glob.glob(os.path.join(self.root, "sessions", "*", "before.json")):
                try:
                    with open(p) as f:
                        d = json.load(f).get(str(mid))
                except (OSError, ValueError):
                    continue
                if not d:
                    continue
                sess = os.path.basename(os.path.dirname(p))
                t = f"{sess[0:4]}-{sess[4:6]}-{sess[6:8]}T{sess[9:11]}:{sess[11:13]}:{sess[13:15]}"
                out.append({"id": "session:" + sess, "t": t, "note": f"before calibration run {sess}",
                            "verified": False, "offset": d.get("offset"), "total": d.get("total"),
                            "n_map": len(d.get("map", {})), "kind": "session",
                            "ts": time.mktime(time.strptime(sess[:15], "%Y%m%d-%H%M%S"))})
        out.sort(key=lambda x: x["ts"], reverse=True)
        return out

    def load_snapshot(self, mid, sid):
        """Config dict {offset,total,map,...} of a snapshot or session id, or None."""
        if sid.startswith("session:"):
            sess = os.path.basename(sid.split(":", 1)[1])
            p = os.path.join(self.root, "sessions", sess, "before.json")
            try:
                with open(p) as f:
                    return json.load(f).get(str(mid))
            except (OSError, ValueError):
                return None
        p = os.path.join(self._snap_dir(mid), os.path.basename(sid) + ".json")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return json.load(f)

    def save_backup(self, data):
        d = os.path.join(self.root, "backups")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, time.strftime("%Y%m%d-%H%M%S") + ".json")
        with open(p, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        return p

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
