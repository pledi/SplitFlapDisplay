"""Football live ticker for one team, from OpenLigaDB (free, no key).

Between matches it shows the next match and the last result. During a
match it takes the display over (engine "takeover"): the live score, and
for a while a goal, halftime or full-time screen. Or, in "key moments"
mode, only those screens.

OpenLigaDB is filled in by its community, usually within a minute.
Kickoff comes from the schedule; halftime from the "Halbzeit" result (with
the clock as fallback); full time from matchIsFinished. Goals, halftime
and full time are noticed by comparing one fetch with the next, so the
first fetch after a restart is only a baseline: nothing is announced.
"""

import threading
import time
from datetime import datetime

from .text import normalize
from .weather import get_json

API = "https://api.openligadb.de"

# OpenLigaDB has no 3-letter codes (tla is empty); the usual ones
SHORT = {
    "schalke": "S04", "dortmund": "BVB", "bayern": "FCB", "leverkusen": "B04", "gladbach": "BMG",
    "mönchengladbach": "BMG", "stuttgart": "VFB", "frankfurt": "SGE", "bremen": "SVW", "wolfsburg": "WOB",
    "freiburg": "SCF", "hoffenheim": "TSG", "mainz": "M05", "augsburg": "FCA", "union": "FCU",
    "hertha": "BSC", "köln": "KOE", "hamburg": "HSV", "hsv": "HSV", "pauli": "STP", "leipzig": "RBL",
    "heidenheim": "FCH", "bochum": "BOC", "paderborn": "SCP", "darmstadt": "D98", "düsseldorf": "F95",
    "hannover": "H96", "kaiserslautern": "FCK", "nürnberg": "FCN", "karlsruhe": "KSC",
    "elversberg": "SVE", "magdeburg": "FCM", "kiel": "KSV", "fürth": "SGF", "braunschweig": "EBS",
    "münster": "SCM", "bielefeld": "DSC", "dresden": "SGD", "regensburg": "SSV", "ulm": "ULM",
    "berlin": "BSC", "rostock": "FCH", "duisburg": "MSV", "essen": "RWE", "aachen": "AAC",
}

WORDS = {
    "en": {"goal": "GOAL {T}!", "goal_them": "GOAL {T}", "ht": "HALF TIME", "ft": "FULL TIME",
           "ko": "KICK OFF", "final": "FINAL", "next": "NEXT", "today": "TODAY"},
    "de": {"goal": "TOR {T}!", "goal_them": "TOR {T}", "ht": "HALBZEIT", "ft": "ABPFIFF",
           "ko": "ANPFIFF", "final": "ENDSTAND", "next": "NAECHSTES", "today": "HEUTE"},
}
DAYS = {"en": ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"],
        "de": ["MO", "DI", "MI", "DO", "FR", "SA", "SO"]}

MAX_MATCH_S = 3 * 3600   # a match never marked finished stops counting as live after this
END_GUESS_S = 115 * 60   # full time, when it happened before we were watching
_lock = threading.Lock()
_TEAM_IDS = {}            # name → team id
_PREV = {}                # fetch key → {match id: (s1, s2, ht, finished)}
_EVENTS = {}              # fetch key → [event]
_FT_AT = {}               # match id → when full time was first seen


def _season(now):
    t = time.localtime(now)
    return t.tm_year if t.tm_mon >= 7 else t.tm_year - 1


def find_team(name, now):
    name = str(name).strip()
    if name.isdigit():
        return int(name)
    key = name.lower()
    if key not in _TEAM_IDS:
        for league in ("bl1", "bl2", "bl3"):
            teams = get_json(f"{API}/getavailableteams/{league}/{_season(now)}", {})
            hit = next((t for t in teams if key in t["teamName"].lower() or key == (t.get("shortName") or "").lower()),
                       None)
            if hit:
                _TEAM_IDS[key] = hit["teamId"]
                break
        else:
            raise ValueError(f"no team '{name}' in the 1st-3rd league")
    return _TEAM_IDS[key]


def _ts(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()


def _score(m):
    """Latest known score: the goal list or the results, whichever has more goals."""
    best = (0, 0)
    for r in m.get("matchResults") or []:
        best = max(best, (r.get("pointsTeam1") or 0, r.get("pointsTeam2") or 0), key=sum)
    goals = m.get("goals") or []
    if goals:
        g = goals[-1]
        best = max(best, (g.get("scoreTeam1") or 0, g.get("scoreTeam2") or 0), key=sum)
    return best


def _simplify(m):
    s1, s2 = _score(m)
    g = (m.get("goals") or [None])[-1] or {}
    return {"id": m["matchID"], "league": m.get("leagueShortcut", ""), "kickoff": _ts(m["matchDateTimeUTC"]),
            "t1": m["team1"]["teamName"], "t2": m["team2"]["teamName"],
            "id1": m["team1"]["teamId"], "id2": m["team2"]["teamId"], "s1": s1, "s2": s2,
            "ht": any(r.get("resultTypeID") == 1 for r in m.get("matchResults") or []),
            "finished": bool(m.get("matchIsFinished")),
            "scorer": g.get("goalGetterName") or "", "minute": g.get("matchMinute"),
            "scoring_id": g.get("scoringTeamId")}


def fetch_key(cfg):
    return (str(cfg.get("team", "")).strip().lower(), str(cfg.get("exclude", "")))


def fetch(cfg):
    if not str(cfg.get("team", "")).strip():
        return {"error": "no team"}
    now = time.time()
    tid = find_team(cfg["team"], now)
    raw = get_json(f"{API}/getmatchesbyteamid/{tid}/3/5", {})
    excl = [w.strip().lower() for w in str(cfg.get("exclude", "")).split(",") if w.strip()]
    matches = sorted((_simplify(m) for m in raw
                      if not any(w in (m.get("leagueShortcut", "") + " " + m.get("leagueName", "")).lower()
                                 for w in excl)), key=lambda m: m["kickoff"])
    key = fetch_key(cfg)
    with _lock:
        prev = _PREV.get(key)
        events = [e for e in _EVENTS.get(key, []) if now - e["at"] < MAX_MATCH_S]
        for m in matches:
            p = prev.get(m["id"]) if prev is not None else None
            if p is None:
                if m["finished"]:
                    _FT_AT.setdefault(m["id"], None)   # finished before we watched
                continue
            ev = dict(match=m["id"], at=now, s1=m["s1"], s2=m["s2"])
            if (m["s1"], m["s2"]) != p[:2] and sum((m["s1"], m["s2"])) > sum(p[:2]):
                side = 1 if m["s1"] > p[0] else 2
                events.append(dict(ev, kind="goal", side=side, scorer=m["scorer"], minute=m["minute"]))
            if m["ht"] and not p[2]:
                events.append(dict(ev, kind="ht"))
            if m["finished"] and not p[3]:
                _FT_AT[m["id"]] = now
                events.append(dict(ev, kind="ft"))
        _PREV[key] = {m["id"]: (m["s1"], m["s2"], m["ht"], m["finished"]) for m in matches}
        _EVENTS[key] = events
        ft_at = {m["id"]: _FT_AT.get(m["id"]) for m in matches}
    return {"team_id": tid, "matches": matches, "events": events, "ft_at": ft_at}


def fetch_every(cfg, data, now):
    """30 s from shortly before kickoff until the match is over, else up to 30 min."""
    if not data or "matches" not in data:
        return 60
    nxt = 1800
    for m in data["matches"]:
        ko = m["kickoff"]
        if ko - 900 <= now < ko + MAX_MATCH_S and not (m["finished"] and now > _end(m, data) + 300):
            return 30
        if ko - 900 > now:
            nxt = min(nxt, ko - 900 - now)
    return max(30, nxt)


def _end(m, data):
    at = (data.get("ft_at") or {}).get(m["id"]) or (data.get("ft_at") or {}).get(str(m["id"]))
    return at or m["kickoff"] + END_GUESS_S


def current_match(cfg, now, data):
    """The match in its live window (before kickoff … full time + linger), or None."""
    if not data or "matches" not in data:
        return None
    pre, after = 60 * float(cfg.get("pre_min", 0)), 60 * float(cfg.get("after_min", 15))
    for m in data["matches"]:
        ko = m["kickoff"]
        if not ko - pre <= now < ko + MAX_MATCH_S:
            continue
        if m["finished"] and now >= _end(m, data) + after:
            continue
        return m
    return None


def _recent_event(cfg, now, data, m, secs):
    evs = [e for e in data.get("events", []) if e["match"] == m["id"] and 0 <= now - e["at"] < secs]
    return evs[-1] if evs else None


def takeover(cfg, now, data):
    mode = cfg.get("takeover", "match")
    if mode == "off":
        return False
    m = current_match(cfg, now, data)
    if not m:
        return False
    if mode == "match":
        return True
    secs = 60 * float(cfg.get("moment_min", 2))   # key moments only
    return 0 <= now - m["kickoff"] < secs or _recent_event(cfg, now, data, m, secs) is not None


# -- rendering ---------------------------------------------------------------

def parse_short(text):
    out = {}
    for line in str(text or "").splitlines():
        if "=" in line:
            a, b = line.split("=", 1)
            if a.strip():
                out[a.strip().lower()] = b.strip()
    return out


def short(name, cfg):
    low = name.lower()
    for table in (parse_short(cfg.get("short")), SHORT):
        for k, v in table.items():
            if k in low:
                return normalize(v)
    return normalize(name)[:3]


def score_line(m, cfg):
    return f"{short(m['t1'], cfg)} {m['s1']}:{m['s2']} {short(m['t2'], cfg)}"


def phase(m, now, data, w):
    if m["finished"]:
        return w["final"]
    el = (now - m["kickoff"]) / 60
    if el < 0:
        return time.strftime("%H:%M", time.localtime(m["kickoff"]))
    if el < 45:
        return f"{int(el) + 1}'"
    if (m["ht"] and el < 60) or (not m["ht"] and 48 <= el < 62):
        return w["ht"]
    if el < 62:
        return "45+'"
    second = int(el - 17) + 1
    return "90+'" if second > 90 else f"{second}'"


def _when(ts, now, lang, w):
    t = time.localtime(ts)
    hm = time.strftime("%H:%M", t)
    if time.strftime("%Y%m%d", t) == time.strftime("%Y%m%d", time.localtime(now)):
        return f"{w['today']} {hm}"
    if ts - now < 6 * 86400:
        return f"{DAYS[lang][t.tm_wday]} {hm}"
    return time.strftime("%d.%m. ", t) + hm


def render(cfg, now, data=None):
    rows, cols = int(cfg["area"]["rows"]), int(cfg["area"]["cols"])
    lang = cfg.get("lang", "en") if cfg.get("lang") in WORDS else "en"
    w = WORDS[lang]
    if not str(cfg.get("team", "")).strip():
        return ["SET TEAM"]
    if data is None:
        return ["LOADING"]
    if "error" in data:
        return ["NO FOOTBALL", "DATA"][:rows]
    m = current_match(cfg, now, data)
    if m:
        secs = float(cfg.get("event_s", 45))
        if cfg.get("takeover") == "moments":
            secs = 60 * float(cfg.get("moment_min", 2))
        ev = _recent_event(cfg, now, data, m, secs)
        if ev and ev["kind"] == "goal":
            side_id = m["id1"] if ev["side"] == 1 else m["id2"]
            team = short(m["t1"] if ev["side"] == 1 else m["t2"], cfg)
            head = (w["goal"] if side_id == data.get("team_id") else w["goal_them"]).replace("{T}", team)
            who = normalize(ev.get("scorer") or "").split()
            info = f"{ev['s1']}:{ev['s2']} {who[-1] if who else ''}".strip()
            lines = [head, info]
        elif ev and ev["kind"] in ("ht", "ft"):
            lines = [w[ev["kind"]], score_line(m, cfg)]
        elif 0 <= now - m["kickoff"] < max(60.0, secs if cfg.get("takeover") == "moments" else 60.0):
            lines = [w["ko"], f"{short(m['t1'], cfg)} - {short(m['t2'], cfg)}"]
        else:
            lines = [score_line(m, cfg), phase(m, now, data, w)]
        return lines[:rows]

    # between matches: next match and last result, page by page
    pages = []
    nxt = next((x for x in data["matches"] if x["kickoff"] > now), None)
    last = next((x for x in reversed(data["matches"]) if x["finished"]), None)
    if nxt:
        pages.append([f"{short(nxt['t1'], cfg)} - {short(nxt['t2'], cfg)}", _when(nxt["kickoff"], now, lang, w)])
    if last:
        pages.append([score_line(last, cfg), w["final"]])
    if not pages:
        return ["NO MATCHES"]
    from .apps import _cycle
    return _cycle(pages, cfg.get("seconds", 10), now)[:rows]


TYPE = {
    "title": "Football live ticker",
    "defaults": {"area": {"row": 0, "col": 0, "rows": 2, "cols": 12}, "align": "center",
                 "team": "Schalke", "takeover": "match", "pre_min": 0, "after_min": 15, "moment_min": 2,
                 "event_s": 45, "seconds": 10, "lang": "de", "exclude": "frauen, u17, u19, u23",
                 "short": ""},
    "schema": [
        {"key": "team", "label": "Team", "type": "text",
         "hint": "Part of the name (Schalke, Dortmund) or an OpenLigaDB team id. Data: OpenLigaDB, every 30 s during a match."},
        {"key": "takeover", "label": "During a match", "type": "select",
         "options": [["match", "Take over the display for the whole match (live score)"],
                     ["moments", "Interrupt only for kickoff, goals, halftime, full time"],
                     ["off", "Don't interrupt; only when in the playlist"]]},
        {"key": "pre_min", "label": "Minutes before kickoff", "type": "number", "min": 0,
         "hint": "Whole match: start this long before kickoff."},
        {"key": "after_min", "label": "Minutes after full time", "type": "number", "min": 0,
         "hint": "Whole match: keep the final score up this long."},
        {"key": "moment_min", "label": "Minutes per key moment", "type": "number", "min": 0.5},
        {"key": "event_s", "label": "Goal screen seconds", "type": "number", "min": 5,
         "hint": "Whole match: how long a goal, halftime or full time is shown before the score comes back."},
        {"key": "seconds", "label": "Seconds per page", "type": "number", "min": 2,
         "hint": "Between matches: next match and last result, in turn."},
        {"key": "short", "label": "Short names", "type": "textarea",
         "hint": "One per line: part of a team name = code (Gladbach = BMG). Most German clubs are built in."},
        {"key": "exclude", "label": "Leave out", "type": "text", "wide": True,
         "hint": "Comma-separated words; matches whose league contains one are ignored (the women's team shares the club id)."},
        {"key": "lang", "label": "Language", "type": "select", "options": [["de", "Deutsch"], ["en", "English"]]},
    ],
    "render": render,
    "fetch": fetch,
    "fetch_key": fetch_key,
    "fetch_every_s": fetch_every,
    "takeover": takeover,
}
