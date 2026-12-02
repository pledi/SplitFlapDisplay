"""Display apps: things that keep the display showing something useful.

An app renders a block of text lines for an area of the display grid. The
grid is the rig's rows (top row first) × the position in that row, so it
follows the Rig tab. The runner thread sends the result to the modules and
pauses while a calibration job owns the bus.

Settings live in calibration/apps.json, one entry per app.
"""

import threading
import time

from .reel import FLAP_CHARS

GLYPH_TO_CODE = {"°": "*", '"': "q"}


def to_code(ch):
    """Printed character → firmware code; anything not on the reel is blank."""
    ch = ch.upper()
    code = GLYPH_TO_CODE.get(ch, ch)
    if code not in FLAP_CHARS or code in "roygbpw":
        return " "
    return code


# ---------------------------------------------------------------------------
# Current time + date
# ---------------------------------------------------------------------------

WEEKDAYS = {
    "en": ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"],
    "de": ["MONTAG", "DIENSTAG", "MITTWOCH", "DONNERSTAG", "FREITAG", "SAMSTAG", "SONNTAG"],
}
MONTHS = {
    "en": ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY",
           "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"],
    "de": ["JANUAR", "FEBRUAR", "MÄRZ", "APRIL", "MAI", "JUNI", "JULI",
           "AUGUST", "SEPTEMBER", "OKTOBER", "NOVEMBER", "DEZEMBER"],
}
# German month names on a reel without umlauts
_DE_SHORT_MONTH = {"MÄRZ": "MRZ"}

# longest first, so "YYYY" wins over "YY" and "dddd" over "ddd"
TOKENS = ["YYYY", "YY", "MMMM", "MMM", "MM", "M", "dddd", "ddd", "dd", "DD", "D",
          "HH", "H", "hh", "h", "mm", "ss", "A"]


def format_time(fmt, t, lang="en"):
    """Render a format string. Tokens (moment.js style):
    YYYY YY · MMMM (month name) MMM (short) MM M · DD D · dddd (weekday)
    ddd (short) dd (2 letters) · HH H (24 h) · hh h (12 h) · mm · ss · A (AM/PM).
    Text in [brackets] is printed as is."""
    lang = lang if lang in WEEKDAYS else "en"
    wd, mon = WEEKDAYS[lang][t.tm_wday], MONTHS[lang][t.tm_mon - 1]
    h12 = t.tm_hour % 12 or 12
    vals = {
        "YYYY": f"{t.tm_year:04d}", "YY": f"{t.tm_year % 100:02d}",
        "MMMM": mon.replace("Ä", "AE"), "MMM": _DE_SHORT_MONTH.get(mon, mon[:3]),
        "MM": f"{t.tm_mon:02d}", "M": str(t.tm_mon),
        "dddd": wd, "ddd": wd[:3], "dd": wd[:2],
        "DD": f"{t.tm_mday:02d}", "D": str(t.tm_mday),
        "HH": f"{t.tm_hour:02d}", "H": str(t.tm_hour),
        "hh": f"{h12:02d}", "h": str(h12),
        "mm": f"{t.tm_min:02d}", "ss": f"{t.tm_sec:02d}",
        "A": "AM" if t.tm_hour < 12 else "PM",
    }
    out, i = [], 0
    while i < len(fmt):
        if fmt[i] == "[":
            j = fmt.find("]", i)
            if j > 0:
                out.append(fmt[i + 1:j])
                i = j + 1
                continue
        for tok in TOKENS:
            if fmt.startswith(tok, i):
                out.append(vals[tok])
                i += len(tok)
                break
        else:
            out.append(fmt[i])
            i += 1
    return "".join(out).upper()


CLOCK_DEFAULTS = {
    "enabled": False,
    "area": {"row": 0, "col": 0, "rows": 2, "cols": 12},   # in the display grid, top-left = 0,0
    "lines": ["HH:mm", "DD.MM.YYYY"],                       # one format per area row, top first
    "align": "center",                                      # left | center | right
    "lang": "en",
}


def clock_lines(cfg, t=None):
    t = t or time.localtime()
    area = cfg["area"]
    lines = list(cfg.get("lines") or [])
    out = []
    for r in range(int(area["rows"])):
        fmt = lines[r] if r < len(lines) else ""
        out.append(format_time(fmt, t, cfg.get("lang", "en")) if fmt else "")
    return out


def needs_seconds(cfg):
    return any("ss" in (f or "") for f in cfg.get("lines") or [])


APPS = {
    "clock": {"title": "Current time + date", "defaults": CLOCK_DEFAULTS, "render": clock_lines},
}


# ---------------------------------------------------------------------------
# layout: text lines → module ids
# ---------------------------------------------------------------------------

def align_line(text, width, how):
    text = text[:width]
    pad = width - len(text)
    if how == "right":
        return " " * pad + text
    if how == "center":
        return " " * (pad // 2) + text + " " * (pad - pad // 2)
    return text + " " * pad


def place(lines, area, align, grid_rows):
    """{module id: firmware code} for the area. grid_rows: list of id lists,
    top row first (the rig's rows). Grid cells without a module are skipped."""
    out = {}
    r0, c0, cols = int(area["row"]), int(area["col"]), int(area["cols"])
    for r, text in enumerate(lines):
        gr = r0 + r
        if not 0 <= gr < len(grid_rows):
            continue
        row = grid_rows[gr]
        for c, ch in enumerate(align_line(text, cols, align)):
            gc = c0 + c
            if 0 <= gc < len(row):
                out[row[gc]] = to_code(ch)
    return out


# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------

class AppRunner:
    """Runs the enabled app in a thread. Sends the whole area when the text
    changes and once a minute anyway (a module already showing the right
    flap ignores the command, so the refresh only repairs modules that
    something else moved)."""

    REFRESH_S = 60.0

    def __init__(self, bus, store, grid_rows, job_running, log=None):
        self.bus, self.store = bus, store
        self.grid_rows = grid_rows          # callable → [[ids], ...]
        self.job_running = job_running      # callable → bool
        self.log = log or (lambda m: None)
        self.lock = threading.Lock()
        self.status = "stopped"
        self.last = None                    # (lines, placement) last sent
        self.last_sent = 0.0
        self._force = True
        threading.Thread(target=self._loop, daemon=True).start()

    def config(self, name):
        with self.store.lock:
            apps = self.store.apps
            cfg = dict(APPS[name]["defaults"])
            cfg.update(apps.get(name, {}))
            cfg["area"] = dict(APPS[name]["defaults"]["area"], **cfg.get("area", {}))
            return cfg

    def active(self):
        for name in APPS:
            if self.config(name).get("enabled"):
                return name
        return None

    def refresh(self):
        """Resend on the next tick (settings changed, or the display was moved)."""
        self._force = True

    def preview(self, name, cfg=None):
        cfg = cfg or self.config(name)
        lines = APPS[name]["render"](cfg)
        return lines, place(lines, cfg["area"], cfg.get("align", "center"), self.grid_rows())

    def _loop(self):
        was_busy = False
        while True:
            time.sleep(0.25)
            try:
                name = self.active()
                if not name:
                    self.status, self.last = "stopped", None
                    continue
                if self.job_running():
                    self.status, was_busy = "paused (calibration job running)", True
                    continue
                if was_busy:
                    was_busy, self._force = False, True
                lines, placed = self.preview(name)
                now = time.time()
                if not (self._force or self.last is None or lines != self.last[0]
                        or now - self.last_sent >= self.REFRESH_S):
                    continue
                for mid, code in placed.items():
                    self.bus.send(f"m{mid}-{code}")
                if self._force or self.last is None or lines != self.last[0]:
                    self.log(f"app {name}: " + " | ".join(lines))
                self.last, self.last_sent, self._force = (lines, placed), now, False
                self.status = f"running {APPS[name]['title']}"
            except Exception as e:  # never let the thread die
                self.status = f"error: {e}"
                time.sleep(2.0)
