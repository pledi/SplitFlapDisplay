"""Text helpers shared by all apps: reel character mapping, time formats,
alignment, word wrap and placing lines on the display grid."""

import unicodedata

from .reel import FLAP_CHARS

GLYPH_TO_CODE = {"°": "*", '"': "q"}
CODE_TO_GLYPH = {v: k for k, v in GLYPH_TO_CODE.items()}
# letters the reel doesn't have, spelled out before falling back to blank
TRANSLIT = {"Ä": "AE", "Ö": "OE", "Ü": "UE", "ß": "SS", "€": "EUR", "–": "-", "—": "-",
            "’": "'", "‘": "'", "“": '"', "”": '"', "…": "..."}


def normalize(text):
    """Uppercase, umlauts spelled out, accents dropped (É → E)."""
    out = []
    for ch in str(text).upper():
        if ch in TRANSLIT:
            out.append(TRANSLIT[ch])
            continue
        base = unicodedata.normalize("NFKD", ch)[0]
        out.append(base if base in FLAP_CHARS or base in GLYPH_TO_CODE else ch)
    return "".join(out)


def to_code(ch):
    """One printed character → firmware code; not on the reel → blank."""
    code = GLYPH_TO_CODE.get(ch, ch)
    if code not in FLAP_CHARS or code in "roygbpw":
        return " "
    return code


def glyph(code):
    """Firmware code → what is printed (for previews)."""
    return CODE_TO_GLYPH.get(code, code)


# ---------------------------------------------------------------------------
# time formats (moment.js-style tokens)
# ---------------------------------------------------------------------------

WEEKDAYS = {
    "en": ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"],
    "de": ["MONTAG", "DIENSTAG", "MITTWOCH", "DONNERSTAG", "FREITAG", "SAMSTAG", "SONNTAG"],
}
MONTHS = {
    "en": ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY",
           "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"],
    "de": ["JANUAR", "FEBRUAR", "MAERZ", "APRIL", "MAI", "JUNI", "JULI",
           "AUGUST", "SEPTEMBER", "OKTOBER", "NOVEMBER", "DEZEMBER"],
}
SHORT_MONTH = {"MAERZ": "MRZ"}

# longest first, so "YYYY" wins over "YY" and "dddd" over "ddd"
TOKENS = ["YYYY", "YY", "MMMM", "MMM", "MM", "M", "dddd", "ddd", "dd", "DD", "D",
          "HH", "H", "hh", "h", "mm", "ss", "A", "WW"]


def format_time(fmt, t, lang="en"):
    """Render a format string for time.struct_time t. Tokens:
    YYYY YY · MMMM (month name) MMM (short) MM M · DD D · dddd (weekday)
    ddd (short) dd (2 letters) · HH H (24 h) · hh h (12 h) · mm · ss ·
    A (AM/PM) · WW (ISO week). Text in [brackets] is printed as is."""
    import datetime
    lang = lang if lang in WEEKDAYS else "en"
    wd, mon = WEEKDAYS[lang][t.tm_wday], MONTHS[lang][t.tm_mon - 1]
    h12 = t.tm_hour % 12 or 12
    week = datetime.date(t.tm_year, t.tm_mon, t.tm_mday).isocalendar()[1]
    vals = {
        "YYYY": f"{t.tm_year:04d}", "YY": f"{t.tm_year % 100:02d}",
        "MMMM": mon, "MMM": SHORT_MONTH.get(mon, mon[:3]),
        "MM": f"{t.tm_mon:02d}", "M": str(t.tm_mon),
        "dddd": wd, "ddd": wd[:3], "dd": wd[:2],
        "DD": f"{t.tm_mday:02d}", "D": str(t.tm_mday),
        "HH": f"{t.tm_hour:02d}", "H": str(t.tm_hour),
        "hh": f"{h12:02d}", "h": str(h12),
        "mm": f"{t.tm_min:02d}", "ss": f"{t.tm_sec:02d}",
        "A": "AM" if t.tm_hour < 12 else "PM", "WW": f"{week:02d}",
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
    return normalize("".join(out))


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------

def align_line(text, width, how):
    text = text[:width]
    pad = width - len(text)
    if how == "right":
        return " " * pad + text
    if how == "center":
        return " " * (pad // 2) + text + " " * (pad - pad // 2)
    return text + " " * pad


def wrap(text, cols):
    """Word-wrap one line to cols; words longer than cols are split."""
    words, lines, cur = normalize(text).split(), [], ""
    for w in words:
        while len(w) > cols:
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(w[:cols])
            w = w[cols:]
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= cols:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    if cur or not lines:
        lines.append(cur)
    return lines


def pages(text, rows, cols, wrap_words=True):
    """Split a message (newlines = row breaks) into pages of `rows` lines."""
    lines = []
    for raw in str(text).split("\n"):
        lines += wrap(raw, cols) if wrap_words else [normalize(raw)]
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return [[""] * rows]
    return [lines[i:i + rows] for i in range(0, len(lines), rows)]


def area_cells(area, grid_rows):
    """[(row, col, module id)] for the grid cells inside area (top-left row/col,
    rows × cols). Cells without a module are left out."""
    out = []
    for r in range(int(area["rows"])):
        gr = int(area["row"]) + r
        if not 0 <= gr < len(grid_rows):
            continue
        for c in range(int(area["cols"])):
            gc = int(area["col"]) + c
            if 0 <= gc < len(grid_rows[gr]):
                out.append((r, c, grid_rows[gr][gc]))
    return out


def place(lines, area, align, grid_rows):
    """{module id: firmware code} for every module in the area (blank where
    the text doesn't reach). grid_rows: list of id lists, top row first."""
    cols = int(area["cols"])
    rendered = [align_line(normalize(lines[r]) if r < len(lines) else "", cols, align)
                for r in range(int(area["rows"]))]
    return {mid: to_code(rendered[r][c]) for r, c, mid in area_cells(area, grid_rows)}


def full_area(grid_rows):
    return {"row": 0, "col": 0, "rows": len(grid_rows), "cols": max((len(r) for r in grid_rows), default=0)}
