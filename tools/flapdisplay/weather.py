"""Weather from Open-Meteo (free, no API key) and place search.

The fetch runs in the background (engine.DataCache, every 15 min); the
render only formats the cached data, like every other app.
"""

import json
import time
import urllib.parse
import urllib.request

UA = {"User-Agent": "flapdisplay/1.0 (split-flap display)"}


def get_json(url, params, timeout=10):
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def geocode(name, lang="en", count=6):
    """Place search → [{name, label, lat, lon, tz}]."""
    d = get_json("https://geocoding-api.open-meteo.com/v1/search",
                 {"name": name, "count": count, "language": lang, "format": "json"})
    out = []
    for r in d.get("results") or []:
        label = ", ".join(x for x in (r.get("name"), r.get("admin1"), r.get("country")) if x)
        out.append({"name": r.get("name"), "label": label, "lat": round(r["latitude"], 4),
                    "lon": round(r["longitude"], 4), "tz": r.get("timezone")})
    return out


# WMO weather codes → short words (≤ 12 characters, reel characters only)
COND = {
    "en": {0: "CLEAR", 1: "MOSTLY CLEAR", 2: "PART CLOUDY", 3: "OVERCAST", 45: "FOG", 48: "FOG",
           51: "DRIZZLE", 53: "DRIZZLE", 55: "DRIZZLE", 56: "ICY DRIZZLE", 57: "ICY DRIZZLE",
           61: "LIGHT RAIN", 63: "RAIN", 65: "HEAVY RAIN", 66: "ICY RAIN", 67: "ICY RAIN",
           71: "LIGHT SNOW", 73: "SNOW", 75: "HEAVY SNOW", 77: "SNOW GRAINS",
           80: "SHOWERS", 81: "SHOWERS", 82: "HEAVY SHOWER", 85: "SNOW SHOWER", 86: "SNOW SHOWER",
           95: "THUNDERSTORM", 96: "STORM + HAIL", 99: "STORM + HAIL"},
    "de": {0: "KLAR", 1: "HEITER", 2: "WOLKIG", 3: "BEDECKT", 45: "NEBEL", 48: "NEBEL",
           51: "NIESEL", 53: "NIESEL", 55: "NIESEL", 56: "EISNIESEL", 57: "EISNIESEL",
           61: "LEICHTREGEN", 63: "REGEN", 65: "STARKREGEN", 66: "EISREGEN", 67: "EISREGEN",
           71: "WENIG SCHNEE", 73: "SCHNEE", 75: "STARKSCHNEE", 77: "GRIESEL",
           80: "SCHAUER", 81: "SCHAUER", 82: "STARKSCHAUER", 85: "SCHNEESCHAUR", 86: "SCHNEESCHAUR",
           95: "GEWITTER", 96: "HAGEL", 99: "HAGEL"},
}
DAYS = {"en": ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"],
        "de": ["MO", "DI", "MI", "DO", "FR", "SA", "SO"]}


def fetch_key(cfg):
    return (cfg.get("lat"), cfg.get("lon"), cfg.get("units", "c"))


def fetch(cfg):
    if cfg.get("lat") in (None, "") or cfg.get("lon") in (None, ""):
        return {"error": "no location"}
    imperial = cfg.get("units") == "f"
    return get_json("https://api.open-meteo.com/v1/forecast", {
        "latitude": cfg["lat"], "longitude": cfg["lon"], "timezone": "auto", "forecast_days": 4,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "temperature_unit": "fahrenheit" if imperial else "celsius",
        "wind_speed_unit": "mph" if imperial else "kmh",
    })


def values(cfg, data):
    lang = cfg.get("lang", "en")
    cond = COND.get(lang, COND["en"])
    r = lambda x: "-" if x is None else str(int(round(x)))   # noqa: E731
    cur, day = data.get("current", {}), data.get("daily", {})
    v = {"TEMP": r(cur.get("temperature_2m")), "FEELS": r(cur.get("apparent_temperature")),
         "HUM": r(cur.get("relative_humidity_2m")), "WIND": r(cur.get("wind_speed_10m")),
         "COND": cond.get(cur.get("weather_code"), "?"), "WU": "MPH" if cfg.get("units") == "f" else "KMH"}
    for i, date in enumerate(day.get("time", [])):
        sfx = "" if i == 0 else str(i)
        wd = time.strptime(date, "%Y-%m-%d").tm_wday
        v["HI" + sfx] = r(day["temperature_2m_max"][i])
        v["LO" + sfx] = r(day["temperature_2m_min"][i])
        v["RAIN" + sfx] = r((day.get("precipitation_probability_max") or [None] * 9)[i])
        v["DAY" + sfx] = DAYS.get(lang, DAYS["en"])[wd]
        if i:
            v["COND" + sfx] = cond.get(day["weather_code"][i], "?")
    return v


def render(cfg, now, data=None):
    from .apps import _cycle, fill
    rows = int(cfg["area"]["rows"])
    if cfg.get("lat") in (None, ""):
        return ["SET LOCATION"]
    if data is None:
        return ["LOADING"]
    if "error" in data:
        return ["NO WEATHER", "DATA"][:rows]
    vals = values(cfg, data)
    pg = [p for p in (cfg.get("pages") or []) if any(s.strip() for s in p)] or [[""]]
    page = _cycle(pg, cfg.get("seconds", 10), now)
    # longest token names first, so {COND1} isn't eaten by {COND}
    keys = sorted(vals, key=len, reverse=True)
    out = []
    for r_ in range(rows):
        s = page[r_] if r_ < len(page) else ""
        for k in keys:
            s = s.replace("{" + k + "}", vals[k])
        out.append(s)
    return out


TYPE = {
    "title": "Weather",
    "defaults": {"area": {"row": 0, "col": 0, "rows": 2, "cols": 12}, "align": "center",
                 "location": "", "lat": "", "lon": "", "units": "c", "lang": "en", "seconds": 10,
                 # worst cases still fit 12 columns: "-12° -15/-10", "TUE -16/-10°", "THUNDERSTORM"
                 "pages": [["{COND}", "{TEMP}° {LO}/{HI}"], ["{DAY1} {LO1}/{HI1}°", "{COND1}"],
                           ["RAIN {RAIN}%", "WIND {WIND} {WU}"]]},
    "schema": [
        {"key": "location", "label": "Location", "type": "location",
         "hint": "Search for a place; the coordinates are stored with the app. Data: Open-Meteo, every 15 minutes."},
        {"key": "pages", "label": "Pages", "type": "pages",
         "hint": "Shown in turn. Now: {TEMP} {FEELS} feels like · {COND} · {HUM} humidity % · {WIND}. "
                 "Today: {HI} {LO} {RAIN} rain chance %. Tomorrow and later: add 1, 2 or 3 — {COND1} {HI1} {LO1} "
                 "{RAIN1} {DAY1} (weekday). Conditions can be 12 characters long: give them a row of their own."},
        {"key": "units", "label": "Units", "type": "select", "options": [["c", "°C, km/h"], ["f", "°F, mph"]]},
        {"key": "seconds", "label": "Seconds per page", "type": "number", "min": 2},
        {"key": "lang", "label": "Language", "type": "select", "options": [["en", "English"], ["de", "Deutsch"]]},
    ],
    "render": render,
    "fetch": fetch,
    "fetch_key": fetch_key,
    "fetch_every_s": 900,
}
