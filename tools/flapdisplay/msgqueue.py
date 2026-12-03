"""Message queue: messages from friends (ntfy, the API) wait their turn
instead of jumping onto the display, and nothing is lost overnight.

Each message is shown for at least `min_s` (and long enough for every
page once). When the next one is waiting it follows after that; with
nothing waiting a message stays up to `max_s`, then the display goes back
to the playlist. Time only counts while the message is really on the
flaps: during quiet hours, an empty room, a stopped display or a
calibration job the queue just waits.

Modes: auto (new messages are queued) or manual (new messages wait for
approval on the Queue tab; you approve them, or show one right away).

Statuses: pending (manual, not approved) → queued → showing → shown;
rejected. The last HISTORY finished messages are kept. Stored in
messages.json next to display.json, so a restart keeps the queue.
"""

import json
import os
import threading
import time
import uuid

from .text import pages

HISTORY = 100
ACTIVE = ("pending", "queued", "showing")
DEFAULTS = {"mode": "auto", "min_s": 30, "max_s": 120, "page_s": 6}


class MessageQueue:
    def __init__(self, root, settings):
        self.path = os.path.join(root, "messages.json")
        self.settings = settings          # () → the "queue" settings dict
        self.lock = threading.RLock()
        self.items, self.marks = [], {}
        if os.path.exists(self.path):
            try:
                with open(self.path) as f:
                    d = json.load(f)
                self.items, self.marks = d.get("items", []), d.get("marks", {})
            except (OSError, ValueError):
                pass
        self._dirty_at = 0.0

    def cfg(self):
        return dict(DEFAULTS, **(self.settings() or {}))

    def save(self):
        with self.lock:
            done = [i for i in self.items if i["status"] not in ACTIVE]
            keep = {i["id"] for i in done[-HISTORY:]}
            self.items = [i for i in self.items if i["status"] in ACTIVE or i["id"] in keep]
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"items": self.items, "marks": self.marks}, f, indent=1)
            os.replace(tmp, self.path)

    # -- incoming ------------------------------------------------------------
    def add(self, text, title="", source="api", source_id=None, now=None):
        now = time.time() if now is None else now
        with self.lock:
            if source_id and any(i.get("source_id") == source_id and i["source"] == source for i in self.items):
                return None
            item = {"id": uuid.uuid4().hex[:8], "text": str(text)[:1000], "title": str(title)[:100],
                    "source": source, "source_id": source_id, "received": now,
                    "status": "pending" if self.cfg()["mode"] == "manual" else "queued",
                    "queued_at": now, "shown_s": 0.0, "shown_at": None}
            self.items.append(item)
            self.save()
        return item["id"]

    def mark(self, source):
        """Newest message time already seen from a source (ntfy topic), or None."""
        return self.marks.get(source)

    def set_mark(self, source, t):
        with self.lock:
            self.marks[source] = max(float(t), float(self.marks.get(source) or 0))
            self.save()

    # -- owner actions (Queue tab) -------------------------------------------
    def act(self, iid, action, now=None):
        now = time.time() if now is None else now
        with self.lock:
            it = next((i for i in self.items if i["id"] == iid), None)
            if not it:
                raise KeyError("no such message")
            if action == "approve" and it["status"] == "pending":
                it["status"], it["queued_at"] = "queued", now
            elif action == "show":          # next on the display, now
                for cur in self.items:
                    if cur["status"] == "showing":
                        cur["status"] = "shown"
                self.items.remove(it)
                self.items.append(it)
                it.update(status="queued", queued_at=-now, shown_s=0.0)   # negative: ahead of the line
            elif action == "again":         # from the history: back in the line
                it.update(status="queued", queued_at=now, shown_s=0.0)
            elif action == "reject":
                it["status"] = "rejected"
            elif action == "skip" and it["status"] == "showing":
                it["status"] = "shown"
            elif action == "delete":
                self.items.remove(it)
            else:
                raise ValueError(f"can't {action} a {it['status']} message")
            self.save()

    def approve_all(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            for i in self.items:
                if i["status"] == "pending":
                    i["status"], i["queued_at"] = "queued", now
            self.save()

    def clear_history(self):
        with self.lock:
            self.items = [i for i in self.items if i["status"] in ACTIVE]
            self.save()

    # -- playback ------------------------------------------------------------
    def _next(self):
        q = [i for i in self.items if i["status"] == "queued"]
        return min(q, key=lambda i: i["queued_at"]) if q else None

    def lines_of(self, it):
        return (it["title"] + "\n" + it["text"]) if it.get("title") else it["text"]

    def step(self, now, dt, rows, cols):
        """Advance by dt seconds of display time; the lines to show, or None."""
        c = self.cfg()
        page_s = max(2.0, float(c["page_s"]))
        with self.lock:
            cur = next((i for i in self.items if i["status"] == "showing"), None)
            changed = False
            if cur:
                cur["shown_s"] += dt
                n = len(pages(self.lines_of(cur), rows, cols))
                least = max(float(c["min_s"]), n * page_s)
                if (self._next() and cur["shown_s"] >= least) or cur["shown_s"] >= max(float(c["max_s"]), least):
                    cur["status"] = "shown"
                    cur, changed = None, True
            if not cur:
                cur = self._next()
                if cur:
                    cur.update(status="showing", shown_s=0.0, shown_at=now)
                    changed = True
            if changed or now - self._dirty_at > 30:   # shown_s survives a restart roughly
                self._dirty_at = now
                self.save()
            if not cur:
                return None
            pg = pages(self.lines_of(cur), rows, cols)
            return pg[int(cur["shown_s"] // page_s) % len(pg)]

    def snapshot(self):
        with self.lock:
            active = [dict(i) for i in self.items if i["status"] in ACTIVE]
            active.sort(key=lambda i: (i["status"] != "showing", i["status"] == "pending", i["queued_at"]))
            hist = sorted((dict(i) for i in self.items if i["status"] not in ACTIVE),
                          key=lambda i: i["received"] if i.get("shown_at") is None else i["shown_at"], reverse=True)
        return {"active": active, "history": hist, "settings": self.cfg()}
