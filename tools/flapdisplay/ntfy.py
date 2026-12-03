"""Push messages via ntfy (https://ntfy.sh or your own server).

Send from a phone (ntfy app), a script (`curl -d "DINNER IS READY"
ntfy.sh/<topic>`), Home Assistant, IFTTT … The Pi only polls out, so no
port forwarding is needed. New messages are pushed on top of everything
(engine overlay, word-wrapped and paged); in the playlist the app shows the
latest messages.

Anyone who knows a topic on ntfy.sh can read and write it: pick a long
random name, or use your own server with an access token.

The first poll after a start is a baseline: messages already there are
shown in the playlist but not pushed again.
"""

import json
import threading
import time
import urllib.parse
import urllib.request

from .weather import UA

_lock = threading.Lock()
_STATE = {}   # fetch key → {"since": id, "msgs": [...]}
_SEEN = {}    # (instance id, fetch key) → message ids already pushed (or baseline)
KEEP = 20


def fetch_key(cfg):
    return (str(cfg.get("server", "")).rstrip("/"), str(cfg.get("topic", "")).strip(), str(cfg.get("token", "")))


def fetch(cfg):
    server, topic, token = fetch_key(cfg)
    if not topic:
        return {"error": "no topic"}
    if not server.startswith(("https://", "http://")):
        return {"error": "server must start with https://"}
    key = (server, topic, token)
    with _lock:
        st = _STATE.setdefault(key, {"since": "12h", "msgs": []})
        since = st["since"]
    url = f"{server}/{urllib.parse.quote(topic)}/json?" + urllib.parse.urlencode({"poll": 1, "since": since})
    headers = dict(UA)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as r:
        body = r.read(1 << 20).decode("utf-8", "replace")
    new = []
    for line in body.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("event") == "message":
            new.append({"id": ev["id"], "time": ev.get("time", 0), "title": ev.get("title") or "",
                        "message": ev.get("message") or "", "priority": int(ev.get("priority") or 3)})
    with _lock:
        known = {m["id"] for m in st["msgs"]}
        st["msgs"] = (st["msgs"] + [m for m in new if m["id"] not in known])[-KEEP:]
        if st["msgs"]:
            st["since"] = st["msgs"][-1]["id"]
        return {"msgs": list(st["msgs"])}


def text_of(m, cfg):
    if m["title"] and cfg.get("title", "yes") == "yes":
        return m["title"] + "\n" + m["message"]
    return m["message"]


def watch(engine, inst, now):
    """Push messages that arrived since the last look."""
    cfg = inst["cfg"]
    if cfg.get("push", "yes") not in ("yes", "queue"):
        return
    data = engine.data.get(inst["type"], cfg)
    if not data or "msgs" not in data:
        return
    if cfg.get("push") == "queue":
        _to_queue(engine.queue, cfg, data)
        return
    ids = [m["id"] for m in data["msgs"]]
    key = (inst["id"], fetch_key(cfg))   # a new topic gets a new baseline
    seen = _SEEN.get(key)
    if seen is None:             # baseline: don't replay what was already there
        _SEEN[key] = set(ids)
        return
    for m in data["msgs"]:
        if m["id"] in seen:
            continue
        seen.add(m["id"])
        from .text import pages
        area = cfg["area"]
        page_s = float(cfg.get("page_s", 6))
        n = len(pages(text_of(m, cfg), int(area["rows"]), int(area["cols"])))
        secs = max(float(cfg.get("show_s", 60)), n * page_s) * (2 if m["priority"] >= 4 else 1)
        engine.push(text_of(m, cfg).split("\n"), seconds=secs, priority=10 + m["priority"], area=area,
                    align=cfg.get("align", "center"), wrap=True, page_s=page_s)
        engine.log(f"ntfy: {m['message'][:60]!r}")


def _to_queue(q, cfg, data):
    """Queue messages newer than the newest one already taken from this topic.
    The mark is stored with the queue, so after a restart (or a night with the
    Pi off) messages still in ntfy's 12 h cache are picked up, not replayed."""
    server, topic, _ = fetch_key(cfg)
    src = f"ntfy:{topic}"
    mark = q.mark(src)
    if mark is None:   # first time on this topic: what's there is history
        q.set_mark(src, max([m["time"] for m in data["msgs"]] or [0]))
        return
    newest = mark
    for m in data["msgs"]:
        if m["time"] > mark:
            q.add(m["message"], m["title"] if cfg.get("title", "yes") == "yes" else "", source=src,
                  source_id=m["id"], now=m["time"])
            newest = max(newest, m["time"])
    if newest > mark:
        q.set_mark(src, newest)


def render(cfg, now, data=None):
    from .apps import _cycle
    from .text import pages
    rows, cols = int(cfg["area"]["rows"]), int(cfg["area"]["cols"])
    if not str(cfg.get("topic", "")).strip():
        return ["SET TOPIC"]
    if data is None:
        return ["LOADING"]
    if "error" in data:
        return ["NO MESSAGES"]
    msgs = data["msgs"][-max(1, int(cfg.get("last", 1))):]
    if not msgs:
        return [cfg.get("empty") or ""]
    flat = [p for m in reversed(msgs) for p in pages(text_of(m, cfg), rows, cols)]
    return _cycle(flat, cfg.get("page_s", 6), now)


TYPE = {
    "title": "Push messages (ntfy)",
    "defaults": {"area": {"row": 0, "col": 0, "rows": 2, "cols": 12}, "align": "center",
                 "server": "https://ntfy.sh", "topic": "", "token": "", "push": "queue", "show_s": 60,
                 "page_s": 6, "last": 1, "title": "yes", "empty": "", "poll_s": 10},
    "schema": [
        {"key": "topic", "label": "Topic", "type": "text", "wide": True,
         "hint": "Pick a long random name (e.g. flap-7k2m9xq4): on ntfy.sh anyone who knows it can send. "
                 "Send: curl -d 'HELLO' ntfy.sh/<topic>, or subscribe in the ntfy phone app and publish from there."},
        {"key": "push", "label": "New messages", "type": "select",
         "options": [["queue", "Add to the message queue (Queue tab)"], ["yes", "Interrupt the display at once"],
                     ["no", "Only show in the playlist"]],
         "hint": "Queue: messages take turns, wait through quiet hours, and can need your approval (Queue tab)."},
        {"key": "show_s", "label": "Show for seconds", "type": "number", "min": 5,
         "hint": "At least long enough for every page once. Priority 4-5 (high/urgent) stays twice as long."},
        {"key": "page_s", "label": "Seconds per page", "type": "number", "min": 2},
        {"key": "last", "label": "Messages in the playlist", "type": "number", "min": 1,
         "hint": "When in the playlist: the latest N messages, newest first."},
        {"key": "title", "label": "Title", "type": "select", "options": [["yes", "Show"], ["no", "Hide"]]},
        {"key": "empty", "label": "No messages yet", "type": "text"},
        {"key": "poll_s", "label": "Check every seconds", "type": "number", "min": 5},
        {"key": "server", "label": "Server", "type": "text", "wide": True},
        {"key": "token", "label": "Access token", "type": "text", "wide": True, "secret": True,
         "hint": "Only for a protected topic on your own server (tk_…)."},
    ],
    "render": render,
    "fetch": fetch,
    "fetch_key": fetch_key,
    "fetch_every_s": lambda cfg, data, now: max(5.0, float(cfg.get("poll_s", 10))),
    "watch": watch,
}
