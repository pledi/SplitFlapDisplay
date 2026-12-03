"""App types. An app is a pure function: (settings, time) → text lines for
its area. No I/O here, so apps behave the same on the Mac and the Pi and
are easy to test. Each type also describes its settings (SCHEMA), from
which the web page builds the form.

Every instance additionally has the common settings `area` (row, col,
rows, cols in the display grid) and `align`.

Schema field types: text, textarea, number, select, lines (one text field
per area row, with presets), datetime.
"""

import time
from datetime import datetime

from .text import format_time, pages


def _common(rows=2, cols=12):
    return {"area": {"row": 0, "col": 0, "rows": rows, "cols": cols}, "align": "center"}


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


def render_clock(cfg, now):
    t = time.localtime(now)
    lines = list(cfg.get("lines") or [])
    return [format_time(lines[r], t, cfg.get("lang", "en")) if r < len(lines) and lines[r] else ""
            for r in range(int(cfg["area"]["rows"]))]


# ---------------------------------------------------------------------------
# message board
# ---------------------------------------------------------------------------

def message_pages(cfg):
    area = cfg["area"]
    out = []
    for msg in str(cfg.get("messages", "")).replace("\r", "").split("\n\n"):
        if msg.strip():
            out += pages(msg.strip("\n"), int(area["rows"]), int(area["cols"]), cfg.get("wrap", "yes") == "yes")
    return out or [[""]]


def render_message(cfg, now):
    pg = message_pages(cfg)
    secs = max(2.0, float(cfg.get("seconds", 10)))
    return pg[int(now // secs) % len(pg)]


# ---------------------------------------------------------------------------
# countdown / count-up
# ---------------------------------------------------------------------------

def _parse_dt(s):
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except ValueError:
        return None


def render_countdown(cfg, now):
    target = _parse_dt(cfg.get("target", ""))
    rows = int(cfg["area"]["rows"])
    if target is None:
        return ["SET A DATE"][:rows]
    secs = target - now if cfg.get("mode", "until") == "until" else now - target
    lines = cfg.get("lines") or []
    if secs < 0:
        lines = cfg.get("done") or []
        secs = 0
    total_m = int(secs // 60)
    vals = {"D": total_m // 1440, "H": total_m // 60, "h": (total_m // 60) % 24,
            "M": total_m, "m": total_m % 60, "W": total_m // 10080}
    out = []
    for r in range(rows):
        s = lines[r] if r < len(lines) else ""
        for k, v in vals.items():
            s = s.replace("{" + k + "}", str(v))
        out.append(s)
    return out


TYPES = {
    "clock": {
        "title": "Time + date",
        "defaults": dict(_common(), lines=["HH:mm", "DD.MM.YYYY"], lang="en"),
        "schema": [
            {"key": "lines", "label": "Format per row", "type": "lines", "presets": CLOCK_PRESETS,
             "hint": "Tokens: HH H hour (24 h) · hh h (12 h) · mm · ss · A AM/PM · DD D day · MM M month · "
                     "MMM month short · MMMM month · YYYY YY · ddd weekday short · dddd weekday · WW week. "
                     "Plain words in [brackets]."},
            {"key": "lang", "label": "Language", "type": "select",
             "options": [["en", "English"], ["de", "Deutsch"]]},
        ],
        "render": render_clock,
        "tick_s": 1.0,
    },
    "message": {
        "title": "Messages",
        "defaults": dict(_common(), messages="HELLO\nWORLD\n\nSPLIT FLAP\nDISPLAY", seconds=15, wrap="yes",
                         align="center"),
        "schema": [
            {"key": "messages", "label": "Messages", "type": "textarea",
             "hint": "One message per paragraph (empty line between). A new line inside a message starts the next row. "
                     "Long messages are word-wrapped and shown page by page."},
            {"key": "seconds", "label": "Seconds per page", "type": "number", "min": 2},
            {"key": "wrap", "label": "Word wrap", "type": "select", "options": [["yes", "Yes"], ["no", "No, cut"]]},
        ],
        "render": render_message,
        "tick_s": 1.0,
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
                     "Note: counting down turns a digit backwards, which is almost a full turn of the reel."},
            {"key": "done", "label": "Text when reached", "type": "lines", "presets": []},
        ],
        "render": render_countdown,
        "tick_s": 1.0,
    },
}


def defaults(type_):
    import copy
    return copy.deepcopy(TYPES[type_]["defaults"])


def render(type_, cfg, now):
    return TYPES[type_]["render"](cfg, now)
