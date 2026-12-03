"""display.json: layout, app instances, playlist and settings.

    {
      "layout":   {"rows": [[12, ..., 23], [0, ..., 11]]},      # module ids, top row first
      "instances": [{"id": "clock", "type": "clock", "name": "...", "cfg": {...}}],
      "playlist": {"enabled": true,
                   "entries": [{"id": "e1", "apps": ["clock"], "seconds": 60,
                                "days": [0..6], "from": "", "to": ""}]},
      "settings": {...see DEFAULT_SETTINGS...}
    }

The layout belongs to the display, not to the camera rig: the Pi has no
rig, and a module can be missing from the rig while the display keeps its
slot. flapcal seeds it once from the rig rows.
"""

import copy
import json
import os
import threading
import uuid

from . import apps

DEFAULT_SETTINGS = {
    "transition": "wave",      # all | wave (left to right) | random
    "wave_ms": 80,             # delay between columns (wave) or modules (random)
    "max_moving": 0,           # modules started at once (0 = no limit) — protects the 12 V supply
    "ms_per_step": 1.05,       # for move-time estimates
    "repair_s": 60,            # resend everything this often (repairs flaps moved by others)
    "quiet": {"enabled": False, "from": "23:00", "to": "07:00", "mode": "freeze"},   # freeze | blank
    "rehome": {"enabled": False, "at": "04:00"},
    # room presence (mmWave sensor): stop changing when nobody has been there for away_min
    "presence": {"enabled": False, "source": "gpio", "pin": 17, "away_min": 5, "mode": "freeze"},  # gpio | http
    "token": "",               # if set, POST /api/display/show needs it (header X-Token or field token)
    # message queue (msgqueue.py): auto = play in turn, manual = wait for approval
    "queue": {"mode": "auto", "min_s": 30, "max_s": 120, "page_s": 6},
}


def new_id(prefix):
    return f"{prefix}{uuid.uuid4().hex[:6]}"


class ConfigStore:
    def __init__(self, root, seed_rows=None):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self.path = os.path.join(root, "display.json")
        self.lock = threading.RLock()
        self.data = self._load(seed_rows)

    def _load(self, seed_rows):
        d = {}
        if os.path.exists(self.path):
            with open(self.path) as f:
                d = json.load(f)
        fresh = not d
        d.setdefault("layout", {"rows": [list(r) for r in (seed_rows or [list(range(12))])]})
        d.setdefault("instances", [])
        d.setdefault("playlist", {"enabled": False, "entries": []})
        s = d.setdefault("settings", {})
        for k, v in DEFAULT_SETTINGS.items():
            if isinstance(v, dict):
                s[k] = dict(v, **s.get(k, {}))
            else:
                s.setdefault(k, v)
        for inst in d["instances"]:
            if inst.get("type") in apps.TYPES:
                inst["cfg"] = dict(apps.defaults(inst["type"]), **inst.get("cfg", {}))
        if fresh:
            self._migrate_apps_json(d)
            self.data = d
            self.save()
        return d

    def _migrate_apps_json(self, d):
        """The first Apps tab kept {"clock": cfg} in apps.json; carry it over."""
        old = os.path.join(self.root, "apps.json")
        clock = None
        if os.path.exists(old):
            try:
                with open(old) as f:
                    clock = json.load(f).get("clock")
            except (OSError, ValueError):
                clock = None
        cfg = apps.defaults("clock")
        if clock:
            cfg.update({k: v for k, v in clock.items() if k != "enabled"})
        d["instances"].append({"id": "clock", "type": "clock", "name": "Time + date", "cfg": cfg})
        d["playlist"]["entries"].append({"id": "e1", "apps": ["clock"], "seconds": 60,
                                         "days": list(range(7)), "from": "", "to": ""})
        d["playlist"]["enabled"] = bool(clock and clock.get("enabled"))

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f, indent=2, sort_keys=True)
            os.replace(tmp, self.path)

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.data)

    # convenience
    @property
    def rows(self):
        return self.data["layout"]["rows"]

    @property
    def settings(self):
        return self.data["settings"]

    def instance(self, iid):
        for inst in self.data["instances"]:
            if inst["id"] == iid:
                return inst
        return None
