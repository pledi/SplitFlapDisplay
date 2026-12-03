"""Web API + page for the display. Mounted by flapcal on the Mac (same bus,
Apps tab) and served on its own on the Pi (python -m tools.flapdisplay).

    GET  /display                          the page
    GET  /api/display/state                everything the page needs
    POST /api/display/playlist             {enabled?, entries?}
    POST /api/display/settings             {...}
    POST /api/display/layout               {rows: ["12-23", "0-11"]}
    POST /api/display/layout/from_rig      (flapcal only) copy the rig rows
    POST /api/display/instances            {type, name?} → new instance
    POST /api/display/instances/<id>       {name?, cfg?}
    DELETE /api/display/instances/<id>
    POST /api/display/preview              {type, cfg} → lines + cells
    POST /api/display/show                 {text | lines, seconds?, priority?, area?, align?, wrap?, page_s?, token?}
    DELETE /api/display/show[/<id>]        clear pushed messages
    GET  /api/display/queue                queued + pending messages, history, queue settings
    POST /api/display/queue                {text, title?, from?, token?} → into the queue
    POST /api/display/queue/settings       {mode: auto|manual, min_s, max_s, page_s}
    POST /api/display/queue/<id>           {action: approve|show|again|reject|skip|delete}
    POST /api/display/queue/approve_all
    DELETE /api/display/queue/history
"""

import copy
import re
import os

from flask import Blueprint, jsonify, render_template, request

from . import apps
from .config import new_id
from .text import glyph

HERE = os.path.dirname(os.path.abspath(__file__))
HIDDEN = "(hidden)"   # what the page gets for a saved secret field (token, headers)


def parse_ids(text):
    if isinstance(text, (list, tuple)):
        return [int(x) for x in text]
    out = []
    for part in str(text or "").replace(" ", "").split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def _area(d, fallback):
    a = {k: int(d.get(k, fallback[k])) for k in ("row", "col", "rows", "cols")}
    if a["row"] < 0 or a["col"] < 0 or not 1 <= a["rows"] <= 8 or not 1 <= a["cols"] <= 64:
        raise ValueError("area out of range")
    return a


def clean_cfg(type_, cfg, old=None):
    """Validate an instance's settings against its type."""
    out = copy.deepcopy(old or apps.defaults(type_))
    cfg = cfg or {}
    if "area" in cfg:
        out["area"] = _area(cfg["area"], out["area"])
    if cfg.get("align") in ("left", "center", "right"):
        out["align"] = cfg["align"]
    for f in apps.TYPES[type_]["schema"]:
        k = f["key"]
        if k not in cfg or (f.get("secret") and cfg[k] == HIDDEN):
            continue
        v = cfg[k]
        if f["type"] == "lines":
            out[k] = [str(x)[:64] for x in (v or [])][:8]
        elif f["type"] == "pages":
            if isinstance(v, str):   # the page sends one text: pages split by an empty line
                v = [p.split("\n") for p in re.split(r"\n[ \t]*\n\s*", v.replace("\r", "").strip("\n")) if p.strip()]
            out[k] = [[str(x)[:64] for x in p][:8] for p in (v or [])][:20]
        elif f["type"] == "location":
            out["location"] = str(cfg.get("location", out.get("location", "")))[:80]
            for c in ("lat", "lon"):
                if c in cfg:
                    out[c] = "" if cfg[c] in ("", None) else round(float(cfg[c]), 4)
        elif f["type"] == "number":
            out[k] = max(float(f.get("min", -1e9)), float(v))
        elif f["type"] == "select":
            if v in [o[0] for o in f["options"]]:
                out[k] = v
        else:
            out[k] = str(v)[:2000]
    return out


def create_blueprint(engine, rig_rows=None):
    bp = Blueprint("display", __name__, template_folder=os.path.join(HERE, "templates"))
    cfgs = engine.config

    def save():
        cfgs.save()
        engine.refresh()

    @bp.route("/display")
    def page():
        return render_template("display.html", embed=bool(request.args.get("embed")), has_rig=rig_rows is not None)

    @bp.route("/api/display/state")
    def state():
        d = cfgs.snapshot()
        d["settings"]["token"] = "set" if d["settings"].get("token") else ""
        for inst in d["instances"]:   # API keys and tokens stay on the Pi
            for f in apps.TYPES.get(inst["type"], {}).get("schema", []):
                if f.get("secret") and inst["cfg"].get(f["key"]):
                    inst["cfg"][f["key"]] = HIDDEN
        with engine.lock:
            overlays = [dict(o, seconds_left=max(0, int(o["until"] - engine.clock()))) for o in engine.overlays]
        pin = engine.pinned()
        qs = engine.queue.snapshot()
        return jsonify(queue={"pending": sum(i["status"] == "pending" for i in qs["active"]),
                              "waiting": sum(i["status"] == "queued" for i in qs["active"])},
                       config=d, status=engine.status, current=engine.current, on=bool(engine.is_on()),
                       pinned=pin["id"] if pin else None, presence=engine.presence.state(),
                       frame={str(k): glyph(v) for k, v in engine.frame.items()}, overlays=overlays,
                       types={k: {"title": v["title"], "schema": v["schema"], "defaults": v["defaults"],
                                  "actions": v.get("actions", [])}
                              for k, v in apps.TYPES.items()})

    @bp.route("/api/display/playlist", methods=["POST"])
    def playlist():
        d = request.json or {}
        pl = cfgs.data["playlist"]
        with cfgs.lock:
            if "enabled" in d:
                pl["enabled"] = bool(d["enabled"])
                if not pl["enabled"]:
                    pl.pop("pinned", None)    # Stop means everything off
            if "entries" in d:
                known = {i["id"] for i in cfgs.data["instances"]}
                entries = []
                for e in d["entries"]:
                    entries.append({
                        "id": str(e.get("id") or new_id("e")),
                        "apps": [a for a in e.get("apps", []) if a in known],
                        "seconds": max(1, int(float(e.get("seconds", 60)))),
                        "days": sorted({int(x) for x in e.get("days", range(7)) if 0 <= int(x) <= 6}),
                        "from": str(e.get("from", ""))[:5], "to": str(e.get("to", ""))[:5],
                    })
                pl["entries"] = entries
        save()
        return jsonify(ok=True)

    @bp.route("/api/display/settings", methods=["POST"])
    def settings():
        d = request.json or {}
        s = cfgs.data["settings"]
        try:
            with cfgs.lock:
                if d.get("transition") in ("all", "wave", "random"):
                    s["transition"] = d["transition"]
                for k, lo, hi in (("wave_ms", 0, 2000), ("max_moving", 0, 64), ("repair_s", 10, 3600),
                                  ("ms_per_step", 0.5, 5)):
                    if k in d:
                        s[k] = min(hi, max(lo, float(d[k])))
                s["max_moving"] = int(s["max_moving"])
                new = {}
                for k in ("quiet", "rehome", "presence"):
                    if isinstance(d.get(k), dict):
                        new[k] = dict(s[k], **{kk: vv for kk, vv in d[k].items() if kk in s[k]})
                if "presence" in new:
                    p = new["presence"]
                    p["pin"] = min(27, max(0, int(p["pin"])))
                    p["away_min"] = min(1440, max(0.5, float(p["away_min"])))
                    p["enabled"] = bool(p["enabled"])
                    if p["source"] not in ("gpio", "http") or p["mode"] not in ("freeze", "blank"):
                        raise ValueError("presence: unknown source or mode")
                s.update(new)
                if "token" in d and d["token"] != "set":
                    s["token"] = str(d["token"])[:64]
        except (TypeError, ValueError) as e:
            return jsonify(ok=False, error=str(e)), 400
        save()
        return jsonify(ok=True)

    @bp.route("/api/display/layout", methods=["POST"])
    def layout():
        try:
            rows = [parse_ids(r) for r in (request.json or {}).get("rows", [])]
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
        rows = [r for r in rows if r]
        seen = [i for r in rows for i in r]
        dup = sorted({i for i in seen if seen.count(i) > 1})
        if not rows or dup:
            return jsonify(ok=False, error=f"module id(s) in more than one place: {dup}" if dup else "no rows"), 400
        with cfgs.lock:
            cfgs.data["layout"]["rows"] = rows
        engine.driver.invalidate()
        save()
        return jsonify(ok=True)

    @bp.route("/api/display/layout/from_rig", methods=["POST"])
    def layout_from_rig():
        if rig_rows is None:
            return jsonify(ok=False, error="no camera rig here"), 400
        with cfgs.lock:
            cfgs.data["layout"]["rows"] = [list(r) for r in rig_rows()]
        engine.driver.invalidate()
        save()
        return jsonify(ok=True)

    @bp.route("/api/display/instances", methods=["POST"])
    def add_instance():
        d = request.json or {}
        t = d.get("type")
        if t not in apps.TYPES:
            return jsonify(ok=False, error="unknown app type"), 400
        inst = {"id": new_id(t[:3]), "type": t, "name": str(d.get("name") or apps.TYPES[t]["title"])[:40],
                "cfg": apps.defaults(t)}
        with cfgs.lock:
            cfgs.data["instances"].append(inst)
        save()
        return jsonify(ok=True, id=inst["id"])

    @bp.route("/api/display/instances/<iid>", methods=["POST", "DELETE"])
    def edit_instance(iid):
        inst = cfgs.instance(iid)
        if not inst:
            return jsonify(ok=False, error="no such app"), 404
        if request.method == "DELETE":
            with cfgs.lock:
                cfgs.data["instances"] = [i for i in cfgs.data["instances"] if i["id"] != iid]
                for e in cfgs.data["playlist"]["entries"]:
                    e["apps"] = [a for a in e["apps"] if a != iid]
            save()
            return jsonify(ok=True)
        d = request.json or {}
        try:
            cfg = clean_cfg(inst["type"], d.get("cfg"), inst["cfg"])
        except (TypeError, ValueError, KeyError) as e:
            return jsonify(ok=False, error=str(e)), 400
        with cfgs.lock:
            inst["cfg"] = cfg
            if d.get("name"):
                inst["name"] = str(d["name"])[:40]
        save()
        return jsonify(ok=True)

    @bp.route("/api/display/instances/<iid>/action", methods=["POST"])
    def instance_action(iid):
        inst = cfgs.instance(iid)
        if not inst or "act" not in apps.TYPES.get(inst["type"], {}):
            return jsonify(ok=False, error="no such action"), 404
        key = (request.json or {}).get("action")
        if key not in [a[0] for a in apps.TYPES[inst["type"]].get("actions", [])]:
            return jsonify(ok=False, error="unknown action"), 400
        with cfgs.lock:
            inst["cfg"] = apps.TYPES[inst["type"]]["act"](inst["cfg"], key, engine.clock())
        save()
        return jsonify(ok=True)

    @bp.route("/api/display/geocode")
    def geocode():
        from .weather import geocode as find
        q = request.args.get("q", "").strip()
        if len(q) < 2:
            return jsonify(ok=True, results=[])
        try:
            return jsonify(ok=True, results=find(q, request.args.get("lang", "en")))
        except Exception as e:   # offline, service down
            return jsonify(ok=False, error=f"place search failed: {e}"), 502

    @bp.route("/api/display/preview", methods=["POST"])
    def preview():
        d = request.json or {}
        if d.get("type") not in apps.TYPES:
            return jsonify(ok=False, error="unknown app type"), 400
        try:
            inst = cfgs.instance(d.get("id")) if d.get("id") else None   # keeps state such as a running timer
            cfg = clean_cfg(d["type"], d.get("cfg"), inst["cfg"] if inst and inst["type"] == d["type"] else None)
        except (TypeError, ValueError, KeyError) as e:
            return jsonify(ok=False, error=str(e)), 400
        lines, cells = engine.render_instance({"type": d["type"], "cfg": cfg}, wait=6.0)
        return jsonify(ok=True, lines=lines, cells={str(k): glyph(v) for k, v in cells.items()})

    @bp.route("/api/display/now", methods=["POST", "DELETE"])
    def show_now():
        """Show one app now instead of the playlist: {"app": id or name,
        "minutes": 0 (= until switched back)}. DELETE: back to the playlist."""
        if request.method == "DELETE":
            engine.unpin()
            return jsonify(ok=True)
        d = request.json or request.form.to_dict() or {}
        key = str(d.get("app", "")).strip()
        inst = cfgs.instance(key) or next((i for i in cfgs.data["instances"]
                                           if i.get("name", "").lower() == key.lower()), None)
        if not inst:
            return jsonify(ok=False, error=f"no app '{key}'"), 404
        try:
            minutes = max(0.0, float(d.get("minutes") or 0))
        except ValueError:
            return jsonify(ok=False, error="minutes must be a number"), 400
        engine.pin(inst["id"], minutes)
        return jsonify(ok=True, id=inst["id"])

    @bp.route("/api/display/presence", methods=["POST"])
    def presence():
        """{"present": true|false} from a sensor elsewhere (Home Assistant, ESPHome …)."""
        d = request.json or request.form.to_dict() or {}
        token = cfgs.settings.get("token")
        if token and request.headers.get("X-Token") != token and d.get("token") != token:
            return jsonify(ok=False, error="wrong or missing token"), 403
        v = d.get("present")
        if isinstance(v, str):
            v = v.strip().lower() in ("1", "true", "on", "yes", "home", "detected")
        engine.presence.report(bool(v))
        engine.refresh()
        return jsonify(ok=True, present=engine.presence.present())

    def token_ok(d):
        token = cfgs.settings.get("token")
        return not token or request.headers.get("X-Token") == token or d.get("token") == token

    def enqueue(d, text):
        if not str(text).strip():
            return jsonify(ok=False, error="empty message"), 400
        who = str(d.get("from") or d.get("title") or "").strip()
        iid = engine.queue.add(text, title=who, source=str(d.get("source") or "api")[:40])
        engine.refresh()
        return jsonify(ok=True, id=iid, queued=True, mode=engine.queue.cfg()["mode"])

    @bp.route("/api/display/queue", methods=["GET", "POST"])
    def queue():
        if request.method == "GET":
            return jsonify(ok=True, **engine.queue.snapshot())
        d = request.json or request.form.to_dict() or {}
        if not token_ok(d):
            return jsonify(ok=False, error="wrong or missing token"), 403
        return enqueue(d, str(d.get("text", "")).replace("|", "\n"))

    @bp.route("/api/display/queue/settings", methods=["POST"])
    def queue_settings():
        d = request.json or {}
        try:
            q = dict(cfgs.settings.get("queue") or {})
            if "mode" in d:
                if d["mode"] not in ("auto", "manual"):
                    raise ValueError("mode is auto or manual")
                q["mode"] = d["mode"]
            for k, lo, hi in (("min_s", 2, 3600), ("max_s", 2, 86400), ("page_s", 2, 60)):
                if k in d:
                    q[k] = min(hi, max(lo, float(d[k])))
        except (TypeError, ValueError) as e:
            return jsonify(ok=False, error=str(e)), 400
        with cfgs.lock:
            cfgs.settings["queue"] = q
        save()
        return jsonify(ok=True)

    @bp.route("/api/display/queue/approve_all", methods=["POST"])
    def queue_approve_all():
        engine.queue.approve_all()
        engine.refresh()
        return jsonify(ok=True)

    @bp.route("/api/display/queue/history", methods=["DELETE"])
    def queue_clear_history():
        engine.queue.clear_history()
        return jsonify(ok=True)

    @bp.route("/api/display/queue/<iid>", methods=["POST"])
    def queue_action(iid):
        try:
            engine.queue.act(iid, (request.json or {}).get("action"))
        except KeyError as e:
            return jsonify(ok=False, error=str(e)), 404
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
        engine.refresh()
        return jsonify(ok=True)

    @bp.route("/api/display/show", methods=["POST"])
    def show():
        d = request.json or request.form.to_dict() or {}
        if not token_ok(d):
            return jsonify(ok=False, error="wrong or missing token"), 403
        if str(d.get("queue", "")).lower() in ("1", "true", "yes", "on"):
            text = "\n".join(map(str, d["lines"])) if d.get("lines") else str(d.get("text", "")).replace("|", "\n")
            return enqueue(d, text)
        lines = d.get("lines")
        if lines is None:
            lines = str(d.get("text", "")).replace("|", "\n").split("\n")
        try:
            area = _area(d["area"], {"row": 0, "col": 0, "rows": 1, "cols": 1}) if d.get("area") else None
            oid = engine.push(lines, seconds=min(86400, float(d.get("seconds", 30))),
                              priority=int(d.get("priority", 10)), area=area,
                              align=d.get("align") if d.get("align") in ("left", "center", "right") else "center",
                              wrap=str(d.get("wrap", "")).lower() in ("1", "true", "yes", "on"),
                              page_s=float(d.get("page_s", 6)))
        except (TypeError, ValueError) as e:
            return jsonify(ok=False, error=str(e)), 400
        return jsonify(ok=True, id=oid)

    @bp.route("/api/display/show", methods=["DELETE"])
    @bp.route("/api/display/show/<oid>", methods=["DELETE"])
    def clear(oid=None):
        engine.clear_overlays(oid)
        return jsonify(ok=True)

    return bp
