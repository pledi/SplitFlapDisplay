"""Decides what the display shows, a few times per second.

- Playlist: entries (one or more app instances shown together) rotate,
  each for its `seconds`, when its schedule (days, from–to) matches.
- Overlays: text pushed over the API (doorbell, phone shortcut, script)
  or by a watching app (ntfy) sits on top of everything until it expires;
  higher priority wins. Long text is word-wrapped and paged.
- Message queue (msgqueue.py): friends' messages take turns above the
  playlist, below overlays; time only counts while one is really shown.
- Live takeover: an app whose type has `takeover` (football ticker during a
  match) replaces the playlist while it says so. A manual "Show now" wins.
- Watchers: types with `watch` are called about once a second for every
  instance, shown or not, so they can poll and push (ntfy, kickoff).
- Quiet hours freeze or blank the display; a nightly re-home fixes drift.
- Paused while flapcal runs a calibration job on the same bus.

Cells not covered by anything show blank.
"""

import os
import threading
import time
import traceback

from . import apps
from .driver import Driver
from .msgqueue import MessageQueue
from .presence import Presence
from .text import area_cells, full_area, pages, place

RESUME_HOLD_S = 6.0    # after a calibration job, before showing again
MIN_YEAR = 2025          # a Pi without RTC starts in 1970 until NTP syncs
# systemd-timesyncd creates this once NTP has set the clock. Before that a Pi
# runs on the time saved at the last shutdown, which looks plausible but may
# be hours or days old. Where the folder doesn't exist (Mac) it isn't checked.
TIMESYNC_DIR = "/run/systemd/timesync"
_clock_synced = False


def clock_synced():
    global _clock_synced
    if not _clock_synced:
        _clock_synced = (not os.path.isdir(TIMESYNC_DIR)
                         or os.path.exists(os.path.join(TIMESYNC_DIR, "synchronized")))
    return _clock_synced


def _minutes(hhmm):
    try:
        h, m = str(hhmm).split(":")
        return int(h) * 60 + int(m)
    except ValueError:
        return None


def in_window(t, start, end):
    """Is struct_time t within start–end ("HH:MM"; may wrap midnight)?
    Empty start/end = whole day."""
    a, b = _minutes(start), _minutes(end)
    if a is None or b is None or a == b:
        return True
    now = t.tm_hour * 60 + t.tm_min
    return a <= now < b if a < b else now >= a or now < b


class DataCache:
    """Background fetches for apps that need network data (weather). render
    never waits on the network: it gets the last result (or None while the
    first fetch runs). Failed fetches are retried after 2 minutes."""

    RETRY_S = 120

    def __init__(self, log=None):
        self.log = log or (lambda m: None)
        self.lock = threading.Lock()
        self.entries = {}      # key → {data, at, fetching, done: Event}

    def get(self, type_, cfg, wait=0.0):
        t = apps.TYPES[type_]
        if "fetch" not in t:
            return None
        key = (type_, repr(t["fetch_key"](cfg)))
        now = time.time()
        with self.lock:
            e = self.entries.get(key)
            if e is None:
                e = self.entries[key] = {"data": None, "at": 0.0, "fetching": False, "done": threading.Event()}
            every = t.get("fetch_every_s", 900)
            if (e["data"] or {}).get("error"):
                ttl = self.RETRY_S
            elif callable(every):
                ttl = float(every(cfg, e["data"], now))
            else:
                ttl = float(every)
            if not e["fetching"] and (e["data"] is None or now - e["at"] >= ttl):
                e["fetching"] = True
                e["done"].clear()
                threading.Thread(target=self._fetch, args=(e, t, dict(cfg)), daemon=True).start()
        if wait and e["data"] is None:
            e["done"].wait(wait)
        return e["data"]

    def _fetch(self, e, t, cfg):
        try:
            data = t["fetch"](cfg)
        except Exception as ex:   # network down, bad answer
            data = {"error": str(ex)}
            self.log(f"display: fetch failed: {ex}")
        with self.lock:
            e["data"], e["at"], e["fetching"] = data, time.time(), False
        e["done"].set()


class Engine:
    def __init__(self, bus, config, paused=lambda: False, log=None, clock=time.time):
        self.bus, self.config = bus, config
        self.paused = paused
        self.log = log or (lambda m: None)
        self.clock = clock
        self.driver = Driver(bus, lambda: self.config.settings, self.log)
        self.presence = Presence(lambda: self.config.settings, self.clock, self.log)
        self.data = DataCache(self.log)
        self.queue = MessageQueue(config.root, lambda: self.config.settings.get("queue"))
        self._last_compose = None
        self._app_errors = set()
        self.lock = threading.RLock()
        self.overlays = []          # {id, lines, area, align, until, priority, created}
        self.status = "starting"
        self.current = None         # playlist entry id on screen
        self._entry_since = 0.0
        self._last_frame = None
        self._last_send = 0.0
        self._hold_until = 0.0      # after a re-home or a calibration job
        self._hold_why = ""
        self._was_paused = False
        self._rehomed_on = None
        self._auto_home_sent = False
        self._last_watch = 0.0
        self._wake = threading.Event()
        self._stop = False
        self.frame = {}             # module id → code, what we want shown (for the UI)
        threading.Thread(target=self._loop, daemon=True).start()

    # -- API ---------------------------------------------------------------
    def refresh(self):
        """Something changed (settings, playlist, layout): recompute now."""
        self._last_frame = None
        self._wake.set()

    def push(self, lines, seconds=30, priority=10, area=None, align="center", wrap=False, page_s=6.0):
        """Show lines on top of everything for `seconds`. wrap: word-wrap
        to the area and page through it every page_s."""
        with self.lock:
            oid = f"o{int(self.clock() * 1000) % 10**9}{len(self.overlays)}"
            self.overlays.append({"id": oid, "lines": [str(x) for x in lines], "area": area, "align": align,
                                  "until": self.clock() + float(seconds), "priority": int(priority),
                                  "created": self.clock(), "wrap": bool(wrap), "page_s": max(2.0, float(page_s))})
        self.refresh()
        return oid

    def clear_overlays(self, oid=None):
        with self.lock:
            self.overlays = [o for o in self.overlays if oid and o["id"] != oid]
        self.refresh()

    def render_instance(self, inst, now=None, wait=0.0):
        """(lines, {module id: code}) for one app instance. wait: seconds to
        wait for a first network fetch (previews)."""
        now = self.clock() if now is None else now
        cfg = inst["cfg"]
        try:
            lines = apps.render(inst["type"], cfg, now, self.data.get(inst["type"], cfg, wait))
        except Exception as e:   # one broken app must not stop the display
            msg = f"app {inst.get('name') or inst['type']}: {type(e).__name__}: {e}"
            if msg not in self._app_errors:
                self._app_errors.add(msg)
                self.log(msg)
            lines = ["APP ERROR"]
        return lines, place(lines, cfg["area"], cfg.get("align", "center"), self.config.rows)

    # -- watchers and live takeover ---------------------------------------
    def _instances_with(self, hook):
        with self.config.lock:
            insts = list(self.config.data["instances"])
        return [i for i in insts if hook in apps.TYPES.get(i["type"], {})]

    def run_watchers(self, now):
        for inst in self._instances_with("watch"):
            try:
                apps.TYPES[inst["type"]]["watch"](self, inst, now)
            except Exception as e:   # one broken watcher must not stop the others
                msg = f"watch {inst.get('name') or inst['type']}: {type(e).__name__}: {e}"
                if msg not in self._app_errors:
                    self._app_errors.add(msg)
                    self.log(msg)

    def takeover(self, now=None):
        """The app instance that wants the display right now (live match), or None."""
        now = self.clock() if now is None else now
        for inst in self._instances_with("takeover"):
            try:
                data = self.data.get(inst["type"], inst["cfg"])
                if apps.TYPES[inst["type"]]["takeover"](inst["cfg"], now, data):
                    return inst
            except Exception as e:
                msg = f"takeover {inst.get('name') or inst['type']}: {type(e).__name__}: {e}"
                if msg not in self._app_errors:
                    self._app_errors.add(msg)
                    self.log(msg)
        return None

    def stop(self):
        self._stop = True
        self._wake.set()

    # -- composition -------------------------------------------------------
    def active_entries(self, t):
        pl = self.config.data["playlist"]
        return [e for e in pl.get("entries", [])
                if t.tm_wday in e.get("days", range(7)) and in_window(t, e.get("from", ""), e.get("to", ""))
                and e.get("apps")]

    def _pick_entry(self, now, t):
        """The playlist entry to show: stay on the current one for its
        seconds, then the next active one in list order."""
        active = {e["id"]: e for e in self.active_entries(t)}
        if not active:
            self.current = None
            return None
        cur = active.get(self.current)
        if cur and now - self._entry_since < max(1.0, float(cur.get("seconds", 60))):
            return cur
        order = [e["id"] for e in self.config.data["playlist"]["entries"]]
        start = order.index(self.current) + 1 if self.current in order else 0
        nxt = next(active[order[(start + i) % len(order)]] for i in range(len(order))
                   if order[(start + i) % len(order)] in active)
        self.current, self._entry_since = nxt["id"], now
        return nxt

    def pinned(self, now=None):
        """The app instance shown instead of the playlist ("Show now"), or None.
        Stored as playlist.pinned = {"id", "until" (epoch, 0 = until cleared)}."""
        now = self.clock() if now is None else now
        pin = self.config.data["playlist"].get("pinned")
        if not pin:
            return None
        inst = self.config.instance(pin.get("id"))
        if not inst or inst["type"] not in apps.TYPES or (pin.get("until") and now >= pin["until"]):
            with self.config.lock:
                self.config.data["playlist"].pop("pinned", None)
            self.config.save()
            self.current, self._entry_since = None, 0.0   # playlist starts over
            return None
        return inst

    def pin(self, iid, minutes=0):
        with self.config.lock:
            self.config.data["playlist"]["pinned"] = {
                "id": iid, "until": self.clock() + 60 * float(minutes) if minutes else 0}
        self.config.save()
        self.refresh()

    def unpin(self):
        with self.config.lock:
            self.config.data["playlist"].pop("pinned", None)
        self.config.save()
        self.current = None
        self.refresh()

    def compose(self, now):
        """{module id: code} for the whole layout, and a description."""
        t = time.localtime(now)
        rows = self.config.rows
        frame = {mid: " " for row in rows for mid in row}
        what = []
        pl = self.config.data["playlist"]
        pinned = self.pinned(now)
        live = None if pinned else self.takeover(now)
        if live:
            frame.update(self.render_instance(live, now)[1])
            what.append(f"{live.get('name') or live['type']} (live)")
        elif pinned:
            frame.update(self.render_instance(pinned, now)[1])
            until = pl["pinned"].get("until")
            left = f", {max(1, int((until - now + 59) // 60))} min left" if until else ""
            what.append(f"{pinned.get('name') or pinned['type']} (shown now{left})")
        elif pl.get("enabled"):
            entry = self._pick_entry(now, t)
            if entry:
                for iid in entry["apps"]:
                    inst = self.config.instance(iid)
                    if inst and inst["type"] in apps.TYPES:
                        frame.update(self.render_instance(inst, now)[1])
                        what.append(inst.get("name") or inst["type"])
            else:
                what.append("nothing scheduled")
        # queued messages: above the playlist, below pushed overlays
        dt = 0.0 if self._last_compose is None else min(1.0, max(0.0, now - self._last_compose))
        self._last_compose = now
        full = full_area(rows)
        qlines = self.queue.step(now, dt, int(full["rows"]), int(full["cols"]))
        if qlines:
            frame.update(place(qlines, full, "center", rows))
            what.append("queued message")
        with self.lock:
            self.overlays = [o for o in self.overlays if o["until"] > now]
            ovs = sorted(self.overlays, key=lambda o: (o["priority"], o["created"]))
        for o in ovs:
            area = o["area"] or full_area(rows)
            lines = o["lines"]
            if o.get("wrap"):
                pg = pages("\n".join(lines), int(area["rows"]), int(area["cols"]))
                lines = pg[int((now - o["created"]) // o["page_s"]) % len(pg)]
            frame.update(place(lines, area, o["align"], rows))
            what.append(f"message ({int(o['until'] - now)} s)")
        return frame, what

    def cells(self, frame):
        """frame → [(id, code, column)] in reading order, for the driver."""
        out = []
        for r, row in enumerate(self.config.rows):
            for c, mid in enumerate(row):
                if mid in frame:
                    out.append((mid, frame[mid], c))
        return out

    def is_on(self):
        with self.lock:
            has_overlay = any(o["until"] > self.clock() for o in self.overlays)
        return self.config.data["playlist"].get("enabled") or has_overlay or self.pinned() is not None

    # -- loop --------------------------------------------------------------
    def _loop(self):
        while not self._stop:
            self._wake.wait(0.25)
            self._wake.clear()
            try:
                self.tick()
            except Exception as e:   # never let the thread die
                self.status = f"error: {e}"
                self.log(f"display: {e}\n{traceback.format_exc()}")
                time.sleep(2.0)

    def tick(self):
        now = self.clock()
        t = time.localtime(now)
        s = self.config.settings
        if now - self._last_watch >= 1.0 or now < self._last_watch:
            self._last_watch = now
            self.run_watchers(now)
        if not self.is_on():
            self.status, self._last_frame, self.frame = "stopped", None, {}
            return
        if self.paused():
            self.status, self._was_paused = "paused (calibration job running)", True
            return
        if self._was_paused:                 # the job moved and homed modules
            self._was_paused = False
            self.driver.invalidate()
            self._last_frame = None
            # its last home may still be running; a move sent into a running
            # home leaves the module on the wrong flap
            self._hold_until, self._hold_why = now + RESUME_HOLD_S, "waiting for modules to settle"
        if t.tm_year < MIN_YEAR or not clock_synced():
            self.status = "waiting for the clock to be set (NTP)"
            return
        if now < self._hold_until:
            self.status = self._hold_why
            return
        if not self._auto_home_sent:
            self._auto_home_sent = True
            self.driver.ensure_auto_home()
            self.log("display: auto-home on boot enabled on all modules (m*a1)")
        rh = s.get("rehome", {})
        today = time.strftime("%Y-%m-%d", t)
        if rh.get("enabled") and _minutes(rh.get("at")) == t.tm_hour * 60 + t.tm_min and self._rehomed_on != today:
            self._rehomed_on = today
            self.log("display: nightly re-home")
            self._hold_until, self._hold_why = now + self.driver.rehome(), "re-homing"
            self._last_frame = None
            self.status = "re-homing"
            return
        q = s.get("quiet", {})
        quiet = q.get("enabled") and in_window(t, q.get("from"), q.get("to"))
        if quiet and q.get("mode", "freeze") == "freeze":
            self.status = "quiet hours (frozen)"
            return
        empty = not quiet and not self.presence.present()
        if empty and self.presence.cfg().get("mode", "freeze") == "freeze":
            self.status = "room empty (frozen)"
            return
        if quiet or empty:
            frame = {mid: " " for row in self.config.rows for mid in row}
            what = ["quiet hours (blank)" if quiet else "room empty (blank)"]
        else:
            frame, what = self.compose(now)
        self.frame = frame
        self.status = "showing " + ", ".join(what) if what else "showing"
        repair = now - self._last_send >= float(s.get("repair_s", 60))
        if frame == self._last_frame and not repair:
            return
        if frame != self._last_frame:
            self.log("display: " + " | ".join("".join(frame[m] for m in row) for row in self.config.rows))
        self.driver.show(self.cells(frame), cancelled=self.paused)
        self._last_frame, self._last_send = frame, now
