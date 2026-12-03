"""Public transport departures from an EFA server (VRR and most German
regional networks run one; no API key).

The fetch (every minute) keeps the departure times; the render counts the
minutes down from them, so the display moves between fetches.
"""

import time
from datetime import datetime

from .weather import get_json

_STOP_IDS = {}   # (server, name) → stop id


def _ts(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()


def find_stop(server, name):
    """Stop name (or a global id like de:05513:4662) → (id, name)."""
    name = name.strip()
    if name.startswith("de:"):
        return name, name
    key = (server, name.lower())
    if key not in _STOP_IDS:
        d = get_json(server + "/XML_STOPFINDER_REQUEST",
                     {"outputFormat": "rapidJSON", "type_sf": "any", "name_sf": name})
        stops = [loc for loc in d.get("locations") or [] if loc.get("type") == "stop"]
        if not stops:
            raise ValueError(f"no stop '{name}'")
        best = max(stops, key=lambda loc: (loc.get("isBest", False), loc.get("matchQuality", 0)))
        _STOP_IDS[key] = (best["id"], best.get("name", name))
    return _STOP_IDS[key]


def fetch_key(cfg):
    return (cfg.get("server"), cfg.get("stop"))


def fetch(cfg):
    server = str(cfg.get("server") or "https://efa.vrr.de/vrr").rstrip("/")
    if not str(cfg.get("stop", "")).strip():
        return {"error": "no stop"}
    sid, sname = find_stop(server, cfg["stop"])
    d = get_json(server + "/XML_DM_REQUEST", {
        "outputFormat": "rapidJSON", "type_dm": "stop", "name_dm": sid, "mode": "direct",
        "useRealtime": 1, "limit": 100})
    deps = []
    for e in d.get("stopEvents") or []:
        t = e.get("transportation", {})
        when = e.get("departureTimeEstimated") or e.get("departureTimePlanned")
        if not when:
            continue
        deps.append({"line": str(t.get("disassembledName") or t.get("number") or "?"),
                     "dest": (t.get("destination") or {}).get("name", ""),
                     "at": _ts(when), "cancelled": bool(e.get("isCancelled")),
                     "live": e.get("departureTimeEstimated") is not None})
    return {"stop": sname, "deps": deps}


def parse_renames(text):
    """'Bochum Langendreer S = BOCHUM' per line → [(from, to)], longest first."""
    out = []
    for line in str(text or "").splitlines():
        if "=" in line:
            a, b = line.split("=", 1)
            if a.strip():
                out.append((a.strip().lower(), b.strip()))
    return sorted(out, key=lambda x: -len(x[0]))


def short_dest(dest, renames, strip):
    low = dest.lower()
    for a, b in renames:
        if a == low or (a in low and len(a) > 3):
            return b
    for p in strip:
        if p and low.startswith(p.lower() + " "):
            return dest[len(p) + 1:]
    return dest


def _row(left, right, cols):
    """left text, right text flush right; left is cut to make room."""
    from .text import normalize
    left, right = normalize(left), normalize(right)
    room = cols - len(right) - (1 if right else 0)
    left = left[:max(0, room)].rstrip()
    return left + " " * (cols - len(left) - len(right)) + right


def _mins(at, now):
    m = int((at - now) // 60)
    if m >= 60:
        return time.strftime("%H:%M", time.localtime(at))
    return str(max(0, m))


def render(cfg, now, data=None):
    rows, cols = int(cfg["area"]["rows"]), int(cfg["area"]["cols"])
    if not str(cfg.get("stop", "")).strip():
        return ["SET STOP"]
    if data is None:
        return ["LOADING"]
    if "error" in data:
        return ["NO DEPARTURE", "DATA"][:rows]
    want = [x.strip().upper() for x in str(cfg.get("lines", "")).replace(";", ",").split(",") if x.strip()]
    walk = float(cfg.get("walk", 0) or 0) * 60
    renames = parse_renames(cfg.get("renames"))
    strip = [x.strip() for x in str(cfg.get("strip", "")).split(",")]
    deps = sorted((d for d in data["deps"]
                   if not d["cancelled"] and d["at"] - now >= walk and (not want or d["line"].upper() in want)),
                  key=lambda d: d["at"])
    show_dest = cfg.get("dest", "yes") == "yes"

    if cfg.get("layout") == "perline":
        groups = {}
        for d in deps:
            groups.setdefault(d["line"], []).append(d)
        order = sorted(groups, key=lambda k: ((want.index(k.upper()) if k.upper() in want else 99), groups[k][0]["at"]))
        out = []
        for line in order:
            g = groups[line]
            times = [_mins(d["at"], now) for d in g[:int(cfg.get("count", 2))]]
            left = f"{line} {short_dest(g[0]['dest'], renames, strip)}" if show_dest else line
            out.append(_row(left, " ".join(times), cols))
        if len(out) > rows:   # more lines than rows: page through them
            from .apps import _cycle
            out = _cycle([out[i:i + rows] for i in range(0, len(out), rows)], cfg.get("seconds", 8), now)
    else:
        out = []
        for d in deps[:rows]:
            left = f"{d['line']} {short_dest(d['dest'], renames, strip)}" if show_dest else d["line"]
            out.append(_row(left, _mins(d["at"], now), cols))
    return out or [cfg.get("empty") or "NO DEPARTURES"]


TYPE = {
    "title": "Departures (bus + tram)",
    "defaults": {"area": {"row": 0, "col": 0, "rows": 2, "cols": 12}, "align": "left",
                 "server": "https://efa.vrr.de/vrr", "stop": "Gelsenkirchen Buer Rathaus", "lines": "302, 380",
                 "layout": "next", "count": 2, "seconds": 8, "dest": "yes", "walk": 0,
                 "strip": "Gelsenkirchen, GE, Bochum, BO",
                 "renames": "Bochum Langendreer S = LANGENDREER\nBO-Laer O-Werk = LAER\nGelsenkirchen Hbf = HBF",
                 "empty": "NO DEPARTURES"},
    "schema": [
        {"key": "stop", "label": "Stop", "type": "text", "wide": True,
         "hint": "Stop name as in the VRR app (e.g. Gelsenkirchen Buer Rathaus), or its id (de:05513:4662)."},
        {"key": "lines", "label": "Lines", "type": "text",
         "hint": "Comma-separated (302, 380); empty = all lines."},
        {"key": "layout", "label": "Layout", "type": "select",
         "options": [["next", "Next departures, one per row"],
                     ["perline", "One row per line, next times"]]},
        {"key": "count", "label": "Times per row", "type": "number", "min": 1,
         "hint": "For one row per line: how many departures (in minutes) after the name."},
        {"key": "seconds", "label": "Seconds per page", "type": "number", "min": 2,
         "hint": "One row per line, with more lines than rows: they are shown page by page."},
        {"key": "dest", "label": "Destination", "type": "select", "options": [["yes", "Show"], ["no", "Hide"]]},
        {"key": "walk", "label": "Walk minutes", "type": "number", "min": 0,
         "hint": "Departures sooner than this are left out (you can't catch them)."},
        {"key": "renames", "label": "Short names", "type": "textarea",
         "hint": "One per line: destination = what to show (Bochum Langendreer S = LANGENDREER)."},
        {"key": "strip", "label": "Drop prefixes", "type": "text", "wide": True,
         "hint": "Comma-separated city prefixes taken off destinations (Gelsenkirchen Hbf → HBF)."},
        {"key": "empty", "label": "Nothing to show", "type": "text"},
        {"key": "server", "label": "EFA server", "type": "text", "wide": True,
         "hint": "VRR: https://efa.vrr.de/vrr — other networks with an EFA server work the same way."},
    ],
    "render": render,
    "fetch": fetch,
    "fetch_key": fetch_key,
    "fetch_every_s": 60,
}
