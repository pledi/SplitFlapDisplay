"""Sunrise/sunset and moon phase, computed offline (no network needed).

Sun: NOAA's simplified solar position equations, accurate to about a
minute for normal latitudes. Moon: days since a known new moon divided by
the mean synodic month, good to a few hours, which is plenty for a name.
"""

import math
import time
from datetime import datetime, timedelta, timezone

SYNODIC = 29.530588853
NEW_MOON_2000 = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc).timestamp()


def sun_times(lat, lon, day=None):
    """(sunrise, sunset) as epoch seconds for the local date `day`
    (datetime.date, default today), or (None, None) on polar day/night."""
    import datetime as dt
    day = day or dt.date.today()
    n = day.timetuple().tm_yday
    gamma = 2 * math.pi / 365 * (n - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma) - 0.006758 * math.cos(2 * gamma)
            + 0.000907 * math.sin(2 * gamma) - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    zenith = math.radians(90.833)
    la = math.radians(lat)
    cos_ha = math.cos(zenith) / (math.cos(la) * math.cos(decl)) - math.tan(la) * math.tan(decl)
    if not -1 <= cos_ha <= 1:
        return None, None
    ha = math.degrees(math.acos(cos_ha))
    midnight_utc = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    rise = midnight_utc + timedelta(minutes=720 - 4 * (lon + ha) - eqtime)
    sset = midnight_utc + timedelta(minutes=720 - 4 * (lon - ha) - eqtime)
    return rise.timestamp(), sset.timestamp()


def moon(now=None):
    """(age in days, illuminated fraction 0..1, phase index 0..7)."""
    now = time.time() if now is None else now
    age = ((now - NEW_MOON_2000) / 86400.0) % SYNODIC
    illum = (1 - math.cos(2 * math.pi * age / SYNODIC)) / 2
    idx = int((age / SYNODIC) * 8 + 0.5) % 8
    return age, illum, idx


MOON_NAMES = {
    "en": ["NEW MOON", "WAXING CRES", "FIRST QTR", "WAXING GIBB", "FULL MOON", "WANING GIBB", "LAST QTR",
           "WANING CRES"],
    "de": ["NEUMOND", "ZUNEHMEND", "1. VIERTEL", "ZUNEHMEND", "VOLLMOND", "ABNEHMEND", "3. VIERTEL", "ABNEHMEND"],
}
