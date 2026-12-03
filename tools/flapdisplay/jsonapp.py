"""Generic JSON: fetch any JSON URL, pick values out of it by path, and
fill them into pages. Covers counters, prices, Home Assistant sensors …

    Fields:   BTC = bitcoin.eur | ,.0f
              SUBS = items.0.statistics.subscriberCount
    Pages:    BTC {BTC} EUR

A path is keys and list indexes separated by dots. After `|` an optional
Python format spec (,.0f  .1f  >5). A path that isn't there shows `?`.
"""

import json
import urllib.request

from .weather import UA

MAX_BYTES = 1 << 20


def parse_fields(text):
    out = []
    for line in str(text or "").splitlines():
        if "=" not in line:
            continue
        name, rest = line.split("=", 1)
        path, _, fmt = rest.partition("|")
        if name.strip():
            out.append((name.strip().upper(), path.strip(), fmt.strip()))
    return out


def parse_headers(text):
    out = {}
    for line in str(text or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def lookup(data, path):
    cur = data
    for part in [p for p in path.split(".") if p != ""]:
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        else:
            return None
    return cur


def fmt_value(v, spec):
    if v is None:
        return "?"
    if spec:
        try:
            if isinstance(v, str):
                v = float(v)
            return format(v, spec)
        except (ValueError, TypeError):
            pass
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v)


def fetch_key(cfg):
    return (cfg.get("url"), cfg.get("headers"))


def fetch(cfg):
    url = str(cfg.get("url", "")).strip()
    if not url:
        return {"error": "no url"}
    if not url.startswith(("https://", "http://")):
        return {"error": "url must start with http:// or https://"}
    req = urllib.request.Request(url, headers=dict(UA, Accept="application/json", **parse_headers(cfg.get("headers"))))
    with urllib.request.urlopen(req, timeout=15) as r:
        body = r.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        return {"error": "answer larger than 1 MB"}
    return {"json": json.loads(body.decode("utf-8", "replace"))}


def render(cfg, now, data=None):
    from .apps import _cycle
    rows = int(cfg["area"]["rows"])
    if not str(cfg.get("url", "")).strip():
        return ["SET URL"]
    if data is None:
        return ["LOADING"]
    if "error" in data:
        return [cfg.get("error_text") or "NO DATA"]
    vals = {name: fmt_value(lookup(data["json"], path), spec) for name, path, spec in parse_fields(cfg.get("fields"))}
    keys = sorted(vals, key=len, reverse=True)
    pg = [p for p in (cfg.get("pages") or []) if any(s.strip() for s in p)] or [[""]]
    page = _cycle(pg, cfg.get("seconds", 10), now)
    out = []
    for r in range(rows):
        s = page[r] if r < len(page) else ""
        for k in keys:
            s = s.replace("{" + k + "}", vals[k])
        out.append(s)
    return out


TYPE = {
    "title": "Any JSON (URL + fields)",
    "defaults": {"area": {"row": 0, "col": 0, "rows": 2, "cols": 12}, "align": "center",
                 "url": "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin,ethereum&vs_currencies=eur",
                 "headers": "", "fields": "BTC = bitcoin.eur | ,.0f\nETH = ethereum.eur | ,.0f",
                 "pages": [["BTC {BTC}", "ETH {ETH}"]], "every_s": 300, "seconds": 10, "error_text": "NO DATA"},
    "schema": [
        {"key": "url", "label": "URL", "type": "text", "wide": True,
         "hint": "Any http(s) address that answers with JSON (the example: crypto prices from CoinGecko)."},
        {"key": "fields", "label": "Fields", "type": "textarea",
         "hint": "One per line: NAME = path | format. Path: keys and list indexes with dots (items.0.price). "
                 "Format (optional): ,.0f thousands · .1f one decimal. Missing → ?"},
        {"key": "pages", "label": "Pages", "type": "pages",
         "hint": "Shown in turn; {NAME} is replaced by the field."},
        {"key": "seconds", "label": "Seconds per page", "type": "number", "min": 2},
        {"key": "every_s", "label": "Fetch every seconds", "type": "number", "min": 30},
        {"key": "headers", "label": "Headers", "type": "textarea", "secret": True,
         "hint": "Optional, one per line: Authorization: Bearer … (Home Assistant), X-Api-Key: …. "
                 "Kept hidden once saved; type new ones to replace them."},
        {"key": "error_text", "label": "When it fails", "type": "text"},
    ],
    "render": render,
    "fetch": fetch,
    "fetch_key": fetch_key,
    "fetch_every_s": lambda cfg, data, now: max(30.0, float(cfg.get("every_s", 300))),
}
