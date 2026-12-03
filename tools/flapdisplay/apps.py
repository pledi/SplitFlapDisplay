"""App types. An app is a pure function: (settings, time, data) → text
lines for its area. No I/O in render, so apps behave the same on the Mac
and the Pi and are easy to test. Apps that need data from the network
declare a `fetch` (see weather.py); the engine runs it in the background
and passes the result in as `data`.

Each type describes its settings (schema), from which the web page builds
the form. Every instance additionally has the common settings `area`
(row, col, rows, cols in the display grid) and `align`.

Schema field types: text, textarea, number, select, datetime, lines (one
text field per area row, with presets), location (place search → lat/lon).

Optional per type:
    actions  [[key, label], ...]  buttons on the page (timer start/pause/reset)
    act      (cfg, key, now) → new cfg
    fetch    (cfg) → data, run in the background every fetch_every_s
             (seconds, or (cfg, data, now) → seconds)
    fetch_key (cfg) → hashable: same key = same data
    watch    (engine, inst, now), called about once a second for every
             instance, shown or not (ntfy pushes new messages from here)
    takeover (cfg, now, data) → True while the app should replace the
             playlist (football during a match)
"""

import math
import random
import time
from datetime import datetime

from .astro import MOON_NAMES, moon, sun_times
from .reel import appearance
from .text import format_time, normalize, pages


def _common(rows=2, cols=12, align="center"):
    return {"area": {"row": 0, "col": 0, "rows": rows, "cols": cols}, "align": align}


def _rows(cfg):
    return int(cfg["area"]["rows"])


def _cols(cfg):
    return int(cfg["area"]["cols"])


def fill(template, vals):
    """Replace {TOKEN}s in template."""
    for k, v in vals.items():
        template = template.replace("{" + k + "}", str(v))
    return template


def _templ_lines(cfg, key, vals):
    lines = cfg.get(key) or []
    return [fill(lines[r], vals) if r < len(lines) else "" for r in range(_rows(cfg))]


def _cycle(items, seconds, now):
    """Pick from items, moving on every `seconds`."""
    return items[int(now // max(2.0, float(seconds))) % len(items)]


LANG = {"key": "lang", "label": "Language", "type": "select", "options": [["en", "English"], ["de", "Deutsch"]]}
LOCATION = {"key": "location", "label": "Location", "type": "location",
            "hint": "Search for a place; the coordinates are stored with the app."}

# ---------------------------------------------------------------------------
# clock
# ---------------------------------------------------------------------------

CLOCK_PRESETS = [
    ["HH:mm", "13:45"], ["H:mm", "9:05"], ["h:mm A", "1:45 PM"],
    ["HH:mm:ss", "13:45:12 (moves every second)"],
    ["DD.MM.YYYY", "03.12.2026"], ["DD.MM.YY", "03.12.26"], ["ddd DD.MM.", "THU 03.12."],
    ["ddd D MMM", "THU 3 DEC"], ["D MMM YYYY", "3 DEC 2026"], ["YYYY-MM-DD", "2026-12-03"],
    ["MM/DD/YYYY", "12/03/2026"], ["dddd", "THURSDAY"], ["[KW] WW", "KW 49"],
]
CLOCK_HINT = ("Tokens: HH H hour (24 h) · hh h (12 h) · mm · ss · A AM/PM · DD D day · MM M month · "
              "MMM month short · MMMM month · YYYY YY · ddd weekday short · dddd weekday · WW week. "
              "Plain words in [brackets].")


def render_clock(cfg, now, data=None):
    t = time.localtime(now)
    lines = list(cfg.get("lines") or [])
    return [format_time(lines[r], t, cfg.get("lang", "en")) if r < len(lines) and lines[r] else ""
            for r in range(_rows(cfg))]


# ---------------------------------------------------------------------------
# world clock
# ---------------------------------------------------------------------------

def parse_zones(text):
    """'NEW YORK America/New_York' per line → [(label, zone)]."""
    out = []
    for line in str(text or "").splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        zone = parts[-1]
        label = " ".join(parts[:-1]) or zone.split("/")[-1].replace("_", " ")
        out.append((label, zone))
    return out


def render_worldclock(cfg, now, data=None):
    from zoneinfo import ZoneInfo
    zones = parse_zones(cfg.get("zones"))
    if not zones:
        return ["ADD CITIES"]
    rows, cols = _rows(cfg), _cols(cfg)
    lines = []
    for label, zone in zones:
        try:
            dt = datetime.fromtimestamp(now, ZoneInfo(zone))
            t = format_time(cfg.get("format", "HH:mm"), dt.timetuple(), cfg.get("lang", "en"))
        except Exception:
            t = "?"
        label = normalize(label)[:max(0, cols - len(t) - 1)]
        lines.append(label + " " * (cols - len(label) - len(t)) + t)   # label left, time right
    pg = [lines[i:i + rows] for i in range(0, len(lines), rows)]
    return _cycle(pg, cfg.get("seconds", 10), now)


# ---------------------------------------------------------------------------
# messages
# ---------------------------------------------------------------------------

def message_pages(cfg):
    out = []
    msgs = [m for m in str(cfg.get("messages", "")).replace("\r", "").split("\n\n") if m.strip()]
    for msg in msgs:
        out.append(pages(msg.strip("\n"), _rows(cfg), _cols(cfg), cfg.get("wrap", "yes") == "yes"))
    return out or [[[""]]]


def render_message(cfg, now, data=None):
    msgs = message_pages(cfg)
    secs = max(2.0, float(cfg.get("seconds", 10)))
    flat = [(m, p) for m, pg in enumerate(msgs) for p in pg]
    step = int(now // secs)
    if cfg.get("order") == "shuffle" and len(msgs) > 1:
        # a new random order of the messages every round; pages stay together
        rnd = random.Random(step // len(flat))
        order = list(range(len(msgs)))
        rnd.shuffle(order)
        flat = [(m, p) for m in order for p in msgs[m]]
    return flat[step % len(flat)][1]


# ---------------------------------------------------------------------------
# countdown / count-up
# ---------------------------------------------------------------------------

def _parse_dt(s):
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except ValueError:
        return None


def render_countdown(cfg, now, data=None):
    target = _parse_dt(cfg.get("target", ""))
    if target is None:
        return ["SET A DATE"]
    secs = target - now if cfg.get("mode", "until") == "until" else now - target
    key = "lines"
    if secs < 0:
        key, secs = "done", 0
    total_m = int(secs // 60)
    vals = {"D": total_m // 1440, "H": total_m // 60, "h": (total_m // 60) % 24,
            "M": total_m, "m": total_m % 60, "W": total_m // 10080}
    return _templ_lines(cfg, key, vals)


# ---------------------------------------------------------------------------
# timer / pomodoro
# ---------------------------------------------------------------------------

def _elapsed(cfg, now):
    run = float(cfg.get("started") or 0)
    return float(cfg.get("elapsed") or 0) + (now - run if run else 0)


def render_timer(cfg, now, data=None):
    el = _elapsed(cfg, now)
    running = bool(cfg.get("started"))
    work, brk = max(1.0, float(cfg.get("minutes", 25))) * 60, max(0.0, float(cfg.get("break", 5))) * 60
    if cfg.get("mode", "timer") == "pomodoro" and brk:
        cyc = work + brk
        n, pos = int(el // cyc) + 1, el % cyc
        phase, left = (cfg.get("work_label", "FOCUS"), work - pos) if pos < work else \
            (cfg.get("break_label", "BREAK"), cyc - pos)
        key = "lines" if (running or el) else "idle"
    else:
        n, phase, left = 1, cfg.get("work_label", "FOCUS"), work - el
        key = "idle" if not (running or el) else ("done" if left <= 0 else "lines")
    left = max(0.0, left)
    vals = {"M": int(math.ceil(left / 60)), "T": f"{int(left // 60):02d}:{int(left % 60):02d}",
            "PHASE": phase, "N": n, "TOTAL": int(work // 60)}
    if key == "lines" and not running:
        vals["PHASE"] = "PAUSED"
    return _templ_lines(cfg, key, vals)


def act_timer(cfg, key, now):
    cfg = dict(cfg)
    if key == "start" and not cfg.get("started"):
        cfg["started"] = now
    elif key == "pause" and cfg.get("started"):
        cfg["elapsed"], cfg["started"] = _elapsed(cfg, now), 0
    elif key == "reset":
        cfg["elapsed"], cfg["started"] = 0, 0
    return cfg


# ---------------------------------------------------------------------------
# almanac: sun, moon, calendar facts
# ---------------------------------------------------------------------------

def almanac_values(cfg, now):
    import datetime as dt
    t = time.localtime(now)
    d = dt.date(t.tm_year, t.tm_mon, t.tm_mday)
    year_days = 366 if (t.tm_year % 4 == 0 and (t.tm_year % 100 or t.tm_year % 400 == 0)) else 365
    _, illum, idx = moon(now)
    lang = cfg.get("lang", "en")
    vals = {"DOY": t.tm_yday, "WEEK": d.isocalendar()[1], "LEFT": year_days - t.tm_yday,
            "YEAR%": int(100 * (t.tm_yday - 1 + (t.tm_hour * 60 + t.tm_min) / 1440) / year_days),
            "MOON": MOON_NAMES.get(lang, MOON_NAMES["en"])[idx], "MOON%": int(round(illum * 100))}
    lat, lon = cfg.get("lat"), cfg.get("lon")
    if lat not in (None, "") and lon not in (None, ""):
        rise, sset = sun_times(float(lat), float(lon), d)
        hm = lambda e: time.strftime("%H:%M", time.localtime(e)) if e else "--:--"   # noqa: E731
        vals.update(RISE=hm(rise), SET=hm(sset))
        if rise and sset:
            m = int((sset - rise) // 60)
            vals["DAYLEN"] = f"{m // 60}:{m % 60:02d}"
        else:
            vals["DAYLEN"] = "--:--"
    else:
        vals.update(RISE="SET LOCATION", SET="", DAYLEN="")
    return vals


def render_almanac(cfg, now, data=None):
    vals = almanac_values(cfg, now)
    rows = _rows(cfg)
    pg = [p for p in (cfg.get("pages") or []) if any(s.strip() for s in p)] or [[""]]
    # pages: list of row templates, shown in turn
    page = _cycle(pg, cfg.get("seconds", 10), now)
    return [fill(page[r], vals) if r < len(page) else "" for r in range(rows)]


# ---------------------------------------------------------------------------
# flap test / showcase
# ---------------------------------------------------------------------------

def render_flaptest(cfg, now, data=None):
    reel = [g or " " for g in appearance()]
    rows, cols = _rows(cfg), _cols(cfg)
    step = int(now // max(1.0, float(cfg.get("seconds", 2))))
    mode = cfg.get("mode", "cycle")
    if mode == "random":
        rnd = random.Random(step)
        pick = [g for g in reel if g != " "]
        return ["".join(rnd.choice(pick) for _ in range(cols)) for _ in range(rows)]
    if mode == "spread":
        return ["".join(reel[(r * cols + c + step) % len(reel)] for c in range(cols)) for r in range(rows)]
    ch = reel[step % len(reel)]
    return [ch * cols for _ in range(rows)]


# ---------------------------------------------------------------------------

TYPES = {
    "clock": {
        "title": "Time + date",
        "defaults": dict(_common(), lines=["HH:mm", "DD.MM.YYYY"], lang="en"),
        "schema": [
            {"key": "lines", "label": "Format per row", "type": "lines", "presets": CLOCK_PRESETS, "hint": CLOCK_HINT},
            LANG,
        ],
        "render": render_clock,
    },
    "worldclock": {
        "title": "World clock",
        "defaults": dict(_common(align="left"), zones="NEW YORK America/New_York\nTOKYO Asia/Tokyo\n"
                         "LONDON Europe/London\nSYDNEY Australia/Sydney", format="HH:mm", seconds=10, lang="en"),
        "schema": [
            {"key": "zones", "label": "Cities", "type": "textarea",
             "hint": "One per line: name, then the time zone (e.g. LOS ANGELES America/Los_Angeles). "
                     "Name on the left, time on the right; more cities than rows are shown page by page."},
            {"key": "format", "label": "Time format", "type": "text"},
            {"key": "seconds", "label": "Seconds per page", "type": "number", "min": 2},
            LANG,
        ],
        "render": render_worldclock,
    },
    "message": {
        "title": "Messages",
        "defaults": dict(_common(), messages="HELLO\nWORLD\n\nSPLIT FLAP\nDISPLAY", seconds=15, wrap="yes",
                         order="list"),
        "schema": [
            {"key": "messages", "label": "Messages", "type": "textarea",
             "hint": "One message per paragraph (empty line between). A new line inside a message starts the next row. "
                     "Long messages are word-wrapped and shown page by page."},
            {"key": "seconds", "label": "Seconds per page", "type": "number", "min": 2},
            {"key": "order", "label": "Order", "type": "select", "options": [["list", "As listed"], ["shuffle", "Shuffled"]]},
            {"key": "wrap", "label": "Word wrap", "type": "select", "options": [["yes", "Yes"], ["no", "No, cut"]]},
        ],
        "render": render_message,
    },
    "countdown": {
        "title": "Countdown",
        "defaults": dict(_common(), target="2026-12-24T18:00", mode="until",
                         lines=["XMAS IN", "{D} DAYS {h} H"], done=["MERRY", "CHRISTMAS"]),
        "schema": [
            {"key": "target", "label": "Date and time", "type": "datetime"},
            {"key": "mode", "label": "Count", "type": "select",
             "options": [["until", "down until the date"], ["since", "up since the date"]]},
            {"key": "lines", "label": "Text per row", "type": "lines",
             "presets": [["{D} DAYS", "12 DAYS"], ["{D} DAYS {h} H", "12 DAYS 5 H"], ["{H}:{m}", "293:15"],
                         ["{W} WEEKS", "2 WEEKS"]],
             "hint": "{D} days · {H} hours · {h} hours of the day · {M} minutes · {m} minutes of the hour · {W} weeks. "
                     "Counting down turns a digit backwards, which is almost a full turn of the reel."},
            {"key": "done", "label": "Text when reached", "type": "lines", "presets": []},
        ],
        "render": render_countdown,
    },
    "timer": {
        "title": "Timer / Pomodoro",
        "defaults": dict(_common(), mode="pomodoro", minutes=25, **{"break": 5}, work_label="FOCUS",
                         break_label="BREAK", lines=["{PHASE}", "{M} MIN"], idle=["READY", "{TOTAL} MIN"],
                         done=["TIME", "IS UP"], started=0, elapsed=0),
        "schema": [
            {"key": "mode", "label": "Mode", "type": "select",
             "options": [["pomodoro", "Pomodoro (work, break, repeat)"], ["timer", "Timer (once)"]]},
            {"key": "minutes", "label": "Work / timer minutes", "type": "number", "min": 1},
            {"key": "break", "label": "Break minutes", "type": "number", "min": 0},
            {"key": "work_label", "label": "Work label", "type": "text"},
            {"key": "break_label", "label": "Break label", "type": "text"},
            {"key": "lines", "label": "While running", "type": "lines",
             "presets": [["{PHASE}", "FOCUS"], ["{M} MIN", "24 MIN"], ["{T}", "24:13 (moves every second)"],
                         ["ROUND {N}", "ROUND 2"]],
             "hint": "{PHASE} work/break label (PAUSED when paused) · {M} minutes left · {T} mm:ss left · "
                     "{N} round · {TOTAL} work minutes."},
            {"key": "idle", "label": "Before start", "type": "lines", "presets": []},
            {"key": "done", "label": "When the timer ends", "type": "lines", "presets": []},
        ],
        "actions": [["start", "Start"], ["pause", "Pause"], ["reset", "Reset"]],
        "act": act_timer,
        "render": render_timer,
    },
    "almanac": {
        "title": "Sun, moon + calendar",
        "defaults": dict(_common(), location="", lat="", lon="", seconds=10, lang="en",
                         pages=[["SUNRISE {RISE}", "SUNSET {SET}"], ["{MOON}", "{MOON%}% LIT"],
                                ["WEEK {WEEK}", "DAY {DOY}"]]),
        "schema": [
            LOCATION,
            {"key": "pages", "label": "Pages", "type": "pages",
             "hint": "Shown in turn. Tokens: {RISE} {SET} sunrise/sunset · {DAYLEN} day length · {MOON} moon phase · "
                     "{MOON%} lit · {WEEK} week · {DOY} day of year · {LEFT} days left · {YEAR%} of the year gone."},
            {"key": "seconds", "label": "Seconds per page", "type": "number", "min": 2},
            LANG,
        ],
        "render": render_almanac,
    },
    "flaptest": {
        "title": "Flap test / showcase",
        "defaults": dict(_common(), mode="cycle", seconds=2),
        "schema": [
            {"key": "mode", "label": "Pattern", "type": "select",
             "options": [["cycle", "All show the same flap, one step at a time (jam test)"],
                         ["spread", "Every module a different flap, stepping"],
                         ["random", "Random characters"]]},
            {"key": "seconds", "label": "Seconds per step", "type": "number", "min": 1},
        ],
        "render": render_flaptest,
    },
}

# network apps, in their own modules (they import the helpers above)
from .departures import TYPE as _DEPARTURES  # noqa: E402
from .football import TYPE as _FOOTBALL  # noqa: E402
from .jsonapp import TYPE as _JSON  # noqa: E402
from .ntfy import TYPE as _NTFY  # noqa: E402
from .weather import TYPE as _WEATHER  # noqa: E402

TYPES["weather"] = _WEATHER
TYPES["departures"] = _DEPARTURES
TYPES["football"] = _FOOTBALL
TYPES["ntfy"] = _NTFY
TYPES["json"] = _JSON


def defaults(type_):
    import copy
    return copy.deepcopy(TYPES[type_]["defaults"])


def render(type_, cfg, now, data=None):
    return TYPES[type_]["render"](cfg, now, data)
