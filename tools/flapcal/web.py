"""Local web UI: live camera with cell overlay, calibration jobs, per-module editor."""

import os
import threading
import time
import traceback

import cv2
import numpy as np
from flask import Flask, Response, jsonify, render_template, request

from . import calibrate as cal
from . import flash as fw
from .calibrate import Ctx, Cancelled
from .camera import Geometry
from .reel import NUM_FLAPS, label, FLAP_CHARS
from .vision import VisionParams, is_blank, white_frac


DEFAULT_HEX = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                           "firmware", "bootloader", "build", "app.hex")


class JobRunner:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"name": None, "running": False, "progress": 0.0, "status": "", "log": [], "result": None}
        self._cancel = False

    def log(self, msg):
        with self.lock:
            self.state["log"] = (self.state["log"] + [time.strftime("%H:%M:%S ") + str(msg)])[-400:]

    def progress(self, f, status=""):
        with self.lock:
            self.state["progress"], self.state["status"] = round(f, 3), status

    def start(self, name, fn):
        with self.lock:
            if self.state["running"]:
                return False
            self.state.update(name=name, running=True, progress=0.0, status="starting", result=None)
            self._cancel = False

        def run():
            try:
                res = fn(self)
                with self.lock:
                    self.state["result"] = res
                self.log(f"{name}: done")
            except Cancelled:
                self.log(f"{name}: cancelled")
            except Exception as e:
                self.log(f"{name}: ERROR {e}")
                self.log(traceback.format_exc())
            finally:
                with self.lock:
                    self.state["running"] = False
                    self.state["status"] = "idle"

        threading.Thread(target=run, daemon=True).start()
        return True

    def cancel(self):
        self._cancel = True

    def cancelled(self):
        return self._cancel


def parse_ids(text, default):
    if isinstance(text, (list, tuple)):
        return [int(x) for x in text]
    if not text:
        return default
    out = []
    for part in str(text).replace(" ", "").split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def create_app(bus, cam, store):
    app = Flask(__name__)
    jobs = JobRunner()
    bus.log = None

    from .apps import APPS, AppRunner
    apps = AppRunner(bus, store, grid_rows=lambda: [r["ids"] for r in geom().rows],
                     job_running=lambda: jobs.state["running"], log=jobs.log)

    def ctx():
        return Ctx(bus, cam, store, log=jobs.log, progress=jobs.progress, cancelled=jobs.cancelled)

    def geom():
        return Geometry.from_dict(store.rig["geometry"])

    def vp():
        return VisionParams.from_dict(store.rig["vision"])

    # -- pages / streams --------------------------------------------------
    @app.route("/")
    def index():
        return render_template("index.html")

    def overlay(frame):
        g, v = geom(), vp()
        img = frame.copy()
        cells = g.cells(frame)
        for i, (poly, mid) in enumerate(zip(g.cell_polys(), g.ids)):
            blank = is_blank(cells[mid], v)
            col = (90, 90, 90) if blank else (60, 200, 60)
            cv2.polylines(img, [poly], True, col, 2)
            x, y = poly[0]
            cv2.putText(img, str(mid), (int(x), int(y) - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 200, 255), 2)
        for q in g.quads:
            cv2.polylines(img, [np.array(q, np.int32)], True, (0, 160, 255), 1)
        return img

    @app.route("/stream.mjpg")
    def stream():
        def gen():
            last = -1
            while True:
                frame, _, seq = cam.latest()
                if frame is None or seq == last:
                    time.sleep(0.03)
                    continue
                last = seq
                try:
                    img = overlay(frame)
                except Exception as e:  # a bad quad must not kill the stream
                    print(f"[stream] overlay failed: {e}", flush=True)
                    img = frame
                ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
                if ok:
                    yield b"--f\r\nContent-Type: image/jpeg\r\n\r\n" + jpg.tobytes() + b"\r\n"
                time.sleep(0.06)
        return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=f")

    @app.route("/frame.jpg")
    def frame_jpg():
        """Newest camera frame with the overlay; ?after=<seq> waits for a newer
        one (the page polls this instead of an MJPEG <img>, which browsers
        blank or drop unpredictably)."""
        after = int(request.args.get("after", -1))
        frame, _, seq = cam.next_frame(after, timeout=1.0) if after >= 0 else cam.latest()
        if frame is None:
            return Response(status=503)
        try:
            img = frame if request.args.get("raw") else overlay(frame)
        except Exception:
            img = frame
        h, w = img.shape[:2]
        if w > 1280 and not request.args.get("full"):   # display only: keep it light unless zoomed
            img = cv2.resize(img, (1280, int(h * 1280 / w)), interpolation=cv2.INTER_AREA)
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
        return Response(jpg.tobytes(), mimetype="image/jpeg",
                        headers={"Cache-Control": "no-store", "X-Seq": str(seq)})

    @app.route("/cell/<int:mid>.png")
    def cell_png(mid):
        frame, _, _ = cam.latest()
        cells = geom().cells(frame)
        if mid not in cells:
            return "", 404
        ok, png = cv2.imencode(".png", cv2.resize(cells[mid], None, fx=2, fy=2))
        return Response(png.tobytes(), mimetype="image/png")

    @app.route("/ref/<int:mid>/<int:idx>.png")
    def ref_png(mid, idx):
        p = store.ref_path(mid, idx)
        try:
            with open(p, "rb") as f:
                return Response(f.read(), mimetype="image/png")
        except FileNotFoundError:
            return "", 404

    # -- state ---------------------------------------------------------------
    @app.route("/api/state")
    def state():
        frame, _, _ = cam.latest()
        g, v = geom(), vp()
        live = {}
        if frame is not None:
            for mid, c in g.cells(frame).items():
                live[mid] = {"blank": is_blank(c, v), "white": round(white_frac(c, v), 4)}
        with jobs.lock:
            job = dict(jobs.state)
            job["log"] = job["log"][-120:]
        h, w = frame.shape[:2] if frame is not None else (0, 0)
        mods = {str(i): store.module(i) for i in g.ids}
        rig = dict(store.rig, geometry=g.to_dict())   # always in the rows shape
        return jsonify(rig=rig, ids=g.ids, modules=mods, job=job, live=live, frame_size=[w, h],
                       camera=getattr(cam, "status", "ok"),
                       labels=[label(i) for i in range(NUM_FLAPS)])

    @app.route("/api/rig", methods=["POST"])
    def set_rig():
        d = request.json or {}
        g = Geometry.from_dict(store.rig["geometry"])
        if "rows" in d:   # [{quad: [[x,y]×4], ids: "12-23" or [..]}], top row first
            rows = []
            for n, r in enumerate(d["rows"]):
                old = g.rows[n] if n < len(g.rows) else {"ids": []}
                quad = [[float(x), float(y)] for x, y in r["quad"]]
                if len(quad) != 4:
                    return jsonify(ok=False, error=f"row {n + 1}: need 4 corners"), 400
                ids = parse_ids(r["ids"], old["ids"]) if "ids" in r else old["ids"]
                rows.append({"quad": quad, "ids": ids})
            seen = [i for r in rows for i in r["ids"]]
            dup = sorted({i for i in seen if seen.count(i) > 1})
            if dup:
                return jsonify(ok=False, error=f"module id(s) in more than one place: {dup}"), 400
            rows.sort(key=lambda r: sum(p[1] for p in r["quad"]))   # reading order = top of the picture first
            g.rows = rows
        for k in ("inset_x", "inset_y"):
            if k in d:
                setattr(g, k, float(d[k]))
        store.rig["geometry"] = g.to_dict()
        for k in ("white_thresh", "blank_frac", "change_thresh", "settle_thresh"):
            if k in d:
                store.rig["vision"][k] = type(VisionParams.__dataclass_fields__[k].default)(d[k])
        for k in ("ms_per_step", "still_s"):
            if k in d:
                store.rig["timing"][k] = float(d[k])
        if "receive_only" in d:
            store.rig["receive_only"] = parse_ids(d["receive_only"], [])
            for i in g.ids:
                store.module(i)["can_reply"] = i not in store.rig["receive_only"]
            store.save_modules()
        store.save_rig()
        if "rows" in d or "inset_x" in d or "inset_y" in d:
            from .camera import fingerprint
            frame, _, _ = cam.latest()
            if frame is not None:
                store.save_align(fingerprint(frame, geom()))  # new alignment reference
        return jsonify(ok=True)

    # -- apps ------------------------------------------------------------------
    @app.route("/api/apps")
    def apps_state():
        out = {}
        for name, a in APPS.items():
            cfg = apps.config(name)
            lines, placed = apps.preview(name, cfg)
            out[name] = {"title": a["title"], "cfg": cfg, "lines": lines,
                         "cells": {str(k): v for k, v in placed.items()}}
        return jsonify(apps=out, status=apps.status, grid=[r["ids"] for r in geom().rows])

    def _app_cfg(name, d):
        """Current settings of app name with the fields in d applied (validated)."""
        cfg = apps.config(name)
        if "area" in d:
            a = {k: int(d["area"].get(k, cfg["area"][k])) for k in ("row", "col", "rows", "cols")}
            if a["row"] < 0 or a["col"] < 0 or not 1 <= a["rows"] <= 8 or not 1 <= a["cols"] <= 64:
                raise ValueError("area out of range")
            cfg["area"] = a
        if "lines" in d:
            cfg["lines"] = [str(x)[:64] for x in d["lines"]][:8]
        if d.get("align") in ("left", "center", "right"):
            cfg["align"] = d["align"]
        if d.get("lang") in ("en", "de"):
            cfg["lang"] = d["lang"]
        if "enabled" in d:
            cfg["enabled"] = bool(d["enabled"])
        return cfg

    @app.route("/api/apps/<name>/preview", methods=["POST"])
    def apps_preview(name):
        if name not in APPS:
            return jsonify(ok=False, error="unknown app"), 404
        try:
            cfg = _app_cfg(name, request.json or {})
        except (ValueError, TypeError, KeyError) as e:
            return jsonify(ok=False, error=str(e)), 400
        lines, placed = apps.preview(name, cfg)
        return jsonify(ok=True, lines=lines, cells={str(k): v for k, v in placed.items()})

    @app.route("/api/apps/<name>", methods=["POST"])
    def apps_set(name):
        if name not in APPS:
            return jsonify(ok=False, error="unknown app"), 404
        try:
            cfg = _app_cfg(name, request.json or {})
        except (ValueError, TypeError, KeyError) as e:
            return jsonify(ok=False, error=str(e)), 400
        with store.lock:
            if cfg["enabled"]:   # one app at a time for now
                for other in APPS:
                    if other != name and store.apps.get(other, {}).get("enabled"):
                        store.apps[other]["enabled"] = False
            store.apps[name] = cfg
            store.save_apps()
        apps.refresh()
        return jsonify(ok=True)

    # -- direct commands -------------------------------------------------------
    @app.route("/api/send", methods=["POST"])
    def send():
        cmd = (request.json or {}).get("cmd", "").strip()
        if not cmd.startswith("m"):
            return jsonify(ok=False, error="commands start with m"), 400
        bus.send(cmd)
        jobs.log(f"sent {cmd}")
        return jsonify(ok=True)

    @app.route("/api/text", methods=["POST"])
    def send_text():
        """Show a string across the display in reading order (top row left
        to right, then the next row); cut at the number of modules. Printed glyphs map back to firmware codes
        ('°' → '*', '"' → 'q'); unknown characters become blank."""
        d = request.json or {}
        text = str(d.get("text", "")).upper()
        ids = geom().ids
        if d.get("ids"):  # only these modules; the others are not touched
            only = parse_ids(d["ids"], [])
            ids = [m for m in ids if m in only] + [m for m in only if m not in ids]
        glyph_to_code = {"°": "*", '"': "q"}
        sent, unknown = [], []
        for n, mid in enumerate(ids):
            ch = text[n] if n < len(text) else " "
            code = glyph_to_code.get(ch, ch)
            if code not in FLAP_CHARS or code in "roygbpw":
                unknown.append(ch)
                code = " "
            bus.send(f"m{mid}-{code}")
            sent.append({"id": mid, "char": ch if code != " " else ""})
        jobs.log(f"text: {text[:len(ids)]!r}" + (f" (cut {len(text) - len(ids)} chars)" if len(text) > len(ids) else "")
                 + (f" — not on the reel, shown blank: {''.join(unknown)}" if unknown else ""))
        return jsonify(ok=True, sent=sent, cut=max(0, len(text) - len(ids)), unknown=unknown)

    def _read_hex(path):
        path = os.path.expanduser(path or DEFAULT_HEX)
        with open(path) as f:
            return f.read()

    @app.route("/api/firmware")
    def firmware_info():
        path = os.path.expanduser(request.args.get("path") or DEFAULT_HEX)
        try:
            img = fw.app_image(_read_hex(path))
        except (OSError, fw.HexError) as e:
            return jsonify(ok=False, path=path, error=str(e))
        return jsonify(ok=True, path=path, bytes=len(img), crc=f"0x{fw.crc16(img):04X}",
                       built=time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(path))),
                       est_s=round(fw.estimate_s(img, 2)))

    @app.route("/api/module/<int:mid>/snapshots")
    def module_snapshots(mid):
        return jsonify(ok=True, snapshots=store.snapshots(mid))

    @app.route("/api/module/<int:mid>/<action>", methods=["POST"])
    def module_action(mid, action):
        d = request.json or {}
        m = store.module(mid)
        if action == "goto":
            bus.goto(int(d["pos"]), mid)
        elif action == "show":
            bus.show_index(int(d["idx"]), mid)
        elif action == "home":
            bus.home(mid)
        elif action == "save":
            idx, pos = int(d["idx"]), int(d["pos"]) % m["total"]
            m["map"][str(idx)] = pos
            store.update_module(mid, f"manual map[{idx}]={pos}")
            bus.write_map(mid, idx, pos)
        elif action == "offset":
            store.update_module(mid, "manual offset", offset=int(d["offset"]) % m["total"])
            bus.set_offset(mid, m["offset"])
        elif action == "dump":
            dd = bus.dump(mid)
            if dd is None:
                return jsonify(ok=False, error="no reply")
            return jsonify(ok=True, dump=dd, diff=cal.diff_module(m, dd))
        elif action == "adopt":  # take the module's EEPROM as the stored truth
            dd = bus.dump(mid)
            if dd is None:
                return jsonify(ok=False, error="no reply")
            store.update_module(mid, "adopted EEPROM", offset=dd["offset"], total=dd["total"],
                                map={str(k): v for k, v in dd["map"].items()})
        elif action == "push":
            err = cal.push_module(ctx(), mid)
            return jsonify(ok=not err, error=err)
        else:
            return jsonify(ok=False, error="unknown action"), 400
        return jsonify(ok=True)

    # -- jobs ------------------------------------------------------------------
    @app.route("/api/job/<name>", methods=["POST"])
    def job(name):
        d = request.json or {}
        ids = parse_ids(d.get("ids"), geom().ids)
        c = ctx()
        c.active = set(ids)  # only watch these cells when waiting for flaps to settle
        fns = {
            "calibrate": lambda j: cal.job_calibrate(
                c, ids, step=int(d.get("step", 8)), sweeps=int(d.get("sweeps", 3)),
                jitter_homes=int(d.get("jitter_homes", 5)), verify_passes=int(d.get("verify_passes", 2)),
                measure_total=bool(d.get("measure_total"))),
            "verify": lambda j: cal.job_verify(c, ids, passes=int(d.get("verify_passes", 2))),
            "refine": lambda j: cal.job_fix(c, ids, rounds=2),
            "health": lambda j: cal.job_health(c, ids, homes=int(d.get("jitter_homes", 5)) or 4),
            "jitter": lambda j: cal.job_jitter(c, ids, homes=int(d.get("jitter_homes", 5)),
                                               apply=bool(d.get("apply"))),
            "dump_all": lambda j: cal.job_dump_all(c, ids),
            "push_all": lambda j: cal.job_push_all(c, ids),
            "backup_all": lambda j: cal.job_backup_all(c, ids),
            "versions": lambda j: fw.job_versions(c, ids),
            "flash": lambda j: fw.job_flash(
                c, ids, _read_hex(d.get("hex")), passes=int(d.get("passes", 2)),
                enter=bool(d.get("enter", True)), recover_s=float(d.get("recover_s") or 0),
                all_ids=geom().ids),
            "restore": lambda j: cal.job_restore(
                c, int(d["mid"]), source=d.get("source") or "stored",
                from_id=int(d["from_id"]) if str(d.get("from_id", "")).strip() else None),
            "identify": lambda j: job_identify(c, ids),
            "export": lambda j: {"path": store.export_frontend()},
        }
        if name not in fns:
            return jsonify(ok=False, error="unknown job"), 400
        if not jobs.start(name, fns[name]):
            return jsonify(ok=False, error="a job is already running"), 409
        return jsonify(ok=True)

    @app.route("/api/job_cancel", methods=["POST"])
    def job_cancel():
        jobs.cancel()
        return jsonify(ok=True)

    return app


def job_identify(ctx, ids):
    """Home all, then show 'C' on one module at a time and check that exactly
    the expected cell changed (robust to glare, unlike an absolute ink test)."""
    from .vision import signature, sig_dist
    vp = ctx.vp
    frame = ctx.home_all(ids)
    base = {i: signature(c, vp) for i, c in ctx.geom.cells(frame).items() if i in ids}
    bad = []
    for n, mid in enumerate(ids):
        ctx.check()
        ctx.bus.show_index(FLAP_CHARS.index("C"), mid)
        frame = ctx.settle(int(4 * ctx.store.module(mid)["total"] / NUM_FLAPS))
        cells = ctx.geom.cells(frame)
        changed = [i for i in ids if sig_dist(base[i], signature(cells[i], vp), vp) > max(0.2, vp.change_thresh)]
        new = [i for i in changed if i not in ids[:n]]
        ok = new == [mid]
        ctx.log(f"{'✓' if ok else '✗'} module {mid}: newly changed cell(s): {new}")
        if not ok:
            bad.append(mid)
        ctx.progress((n + 1) / len(ids), f"identify {mid}")
    ctx.home_all(ids)
    return {"mismatch": bad}
