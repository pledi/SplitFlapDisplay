"""Camera-driven calibration and tests for a row of modules.

Pipeline (docs/calibration-suite-design.md section 5):
  preflight dump → home → sweep one revolution with 'g' in small steps →
  split each module's trace into flap windows → identify indices by the
  blank-run pattern → new home offset + map (window midpoints) → push →
  homing-jitter probe refines the offset → verify by camera.
"""

import csv
import json
import os
import statistics
import time

import cv2
import numpy as np

from .bus import BusError
from .camera import wait_settled
from .reel import NUM_FLAPS, blank_flags, label
from .vision import signature, sig_dist, match_dist, is_blank, binarize, is_dim_ink


class Cancelled(Exception):
    pass


class JamError(ValueError):
    """The reel stopped flipping during a sweep. `shown` is the flap index
    that stayed visible, `stuck` the one that failed to drop after it."""

    def __init__(self, msg, shown, stuck, flaps, step, sample):
        super().__init__(msg)
        self.shown, self.stuck, self.flaps, self.step, self.sample = shown, stuck, flaps, step, sample

    @property
    def hard(self):
        return self.flaps >= 8


def _jam_text(shown, stuck, flaps, step, reel, sure=True):
    if not sure:
        return (f"flap jam: the reel stopped for {flaps:.0f} flaps from step {step:.0f}, around "
                f"'{label(shown, reel)}' (glyph not recognised — see the jam_*.png crop); "
                "free the flap after the one showing and re-run")
    return (f"flap jam: '{label(shown, reel)}' stayed visible for {flaps:.0f} flaps (from step {step:.0f}) — "
            f"the '{label(stuck, reel)}' flap (index {stuck}) didn't drop: free it and re-run")


class Ctx:
    """Everything a job needs. log/progress are callables supplied by the runner."""

    def __init__(self, bus, cam, store, log=print, progress=lambda f, msg="": None, cancelled=lambda: False):
        self.bus, self.cam, self.store = bus, cam, store
        self.log, self.progress, self.cancelled = log, progress, cancelled
        self.active = None  # module ids the current job watches (others are ignored)

    @property
    def base_geom(self):
        from .camera import Geometry
        return Geometry.from_dict(self.store.rig["geometry"])

    @property
    def geom(self):
        """Rig geometry, moved by the camera drift measured since the rig was
        saved (see track), so the cell boxes stay on the windows."""
        from .camera import shifted
        g = self.base_geom
        dx, dy = getattr(self, "drift", (0.0, 0.0))
        return shifted(g, dx, dy) if (dx or dy) else g

    @property
    def vp(self):
        from .vision import VisionParams
        return VisionParams.from_dict(self.store.rig["vision"])

    def mvp(self, mid):
        """Vision params with this module's own thresholds (set by calibrate)."""
        from .vision import VisionParams
        d = self.store.rig["vision"].copy()
        m = self.store.module(mid)
        for k in ("white_thresh", "change_thresh"):
            if k in m.get("vision", {}):
                d[k] = m["vision"][k]
        return VisionParams.from_dict(d)

    @property
    def timing(self):
        return self.store.rig["timing"]

    def check(self):
        if self.cancelled():
            raise Cancelled()

    def move_time(self, steps):
        return steps * self.timing["ms_per_step"] / 1000.0 * 1.25 + 0.02

    def settle(self, steps, timeout=3.0):
        self.check()
        frame = wait_settled(self.cam, self.geom, self.vp, self.move_time(steps),
                             self.timing.get("still_s", 0.15), timeout, self.cancelled, self.active)
        if time.time() - getattr(self, "_tracked", 0) > 2.0:
            self.track(frame)
        return frame

    def track(self, frame=None, max_px=60.0):
        """Measure how far the picture moved since the rig was saved (the
        housings, with the windows masked) and follow it. A laptop lid
        sinking on its hinge drifts ~20 px in minutes, which is enough to
        make every glyph comparison fail. Stops the job if it moved a lot."""
        from .camera import fingerprint, alignment_vector
        self._tracked = time.time()
        if frame is None:
            frame, _, _ = self.cam.latest()
        if frame is None:
            return
        cur = fingerprint(frame, self.base_geom)
        ref = self.store.load_align()
        if ref is None or ref.shape != cur.shape:
            self.store.save_align(cur)
            return
        v = alignment_vector(ref, cur)
        if v is None:
            return
        d = float(np.hypot(*v))
        if d > max_px:
            raise RuntimeError(f"camera or row moved by ~{d:.0f} px since the rig was saved — "
                               "realign the corners on the Rig tab, Save rig, and re-run")
        old = getattr(self, "drift", (0.0, 0.0))
        if np.hypot(v[0] - old[0], v[1] - old[1]) >= 2.0:
            self.log(f"  camera drift {v[0]:+.0f}/{v[1]:+.0f} px since the rig was saved — cell boxes follow it")
        self.drift = v

    def check_alignment(self, max_px=60.0):
        self.track(max_px=max_px)

    def home_all(self, ids):
        if self.active is None:
            self.active = set(ids)
        rig_ids = set(self.store.rig["geometry"]["ids"])
        if set(ids) >= rig_ids:
            self.bus.home("*")
        else:
            # some modules are excluded (e.g. a broken hall sensor): home only
            # the job's modules so the others don't spin hunting the magnet
            for i in ids:
                self.bus.home(i)
        total = max(self.store.module(i)["total"] for i in ids)
        worst = 2 * total + 500
        return self.settle(worst, timeout=5.0)


# ---------------------------------------------------------------------------
# sweep + window analysis
# ---------------------------------------------------------------------------

def sweep(ctx, ids, step=8, frac=(0.0, 1.0)):
    """Home, then step every module forward through one revolution.
    Returns {mid: [(pos, sig, blank, crop), ...]}."""
    ctx.check_alignment()
    ctx.log("Homing all modules…")
    ctx.home_all(ids)
    totals = [ctx.store.module(i)["total"] for i in ids]
    pmax = min(totals)
    traces = {i: [] for i in ids}
    positions = list(range(0, pmax, step))
    vp, geom = ctx.vp, ctx.geom
    ctx.log(f"Sweeping {len(positions)} positions (step {step})…")
    for n, p in enumerate(positions):
        if p > 0:
            ctx.bus.goto(p, "*")
        frame = ctx.settle(step if p else 0, timeout=1.2)
        cells = geom.cells(frame)
        for i in ids:
            c = cells[i]
            traces[i].append((p, signature(c, vp), is_blank(c, vp), c.copy()))
        ctx.progress(frac[0] + (frac[1] - frac[0]) * (n + 1) / len(positions), f"sweep {p}")
    return traces


def module_vision(crops, vp):
    """Per-module vision params from the module's own sweep: Otsu threshold
    between dark flap and white ink (handles exposure/glare differences)."""
    from .vision import VisionParams
    pix = np.concatenate([c[::2, ::2].ravel() for c in crops]).reshape(-1, 1)
    t, _ = cv2.threshold(pix, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    d = vp.to_dict()
    d["white_thresh"] = int(min(230, max(80, t)))
    return VisionParams.from_dict(d)


def _cyc_dist_samples(n, k):
    return k % n


def analyze(trace, total, reel, vp, ref_crops=None):
    """Turn one module's sweep trace into per-index windows.

    Robust to glare and camera noise:
      * binarisation threshold from this module's own sweep (Otsu);
      * the blank run (8 flaps on standard-v1) is the ~8-flap stretch with
        the least ink, so no absolute "blank" level is needed;
      * a flap change must hold for two samples, and the reference image
        follows slow drift inside a flap.
    Returns dict(windows, ref_sample, notes, white_thresh) or raises ValueError."""
    n = len(trace)
    pos = [t[0] for t in trace]
    crops = [t[3] for t in trace]
    step = pos[1] - pos[0]
    flap_w = total / NUM_FLAPS
    spf = flap_w / step                                  # samples per flap
    mvp = module_vision(crops, vp)
    sigs = [signature(c, mvp) for c in crops]
    ink = np.array([float(binarize(c, mvp).mean()) for c in crops])
    notes = []

    expected = blank_flags(reel)
    # longest blank run on the reel (cyclic) and the glyph count around it
    runs, k = [], 0
    while k < NUM_FLAPS:
        if expected[k] and not expected[k - 1]:
            j = k
            while expected[j % NUM_FLAPS] and j - k < NUM_FLAPS:
                j += 1
            runs.append((k, j - k))
        k += 1
    if not runs:
        raise ValueError("reel table has no blank run to anchor on")
    run_start_idx, run_len = max(runs, key=lambda r: r[1])
    first_after = (run_start_idx + run_len) % NUM_FLAPS   # first glyph after the run (index 1)

    # 1. find the blank run: L-sample cyclic window with the least ink
    L = max(2, int(round(run_len * spf)))
    ink2 = np.concatenate([ink, ink])
    sums = np.convolve(ink2, np.ones(L), "valid")[:n]
    r0 = int(np.argmin(sums))
    rot = (r0 + L // 2) % n                               # start inside the run

    order = [(rot + k) % n for k in range(n)]
    rpos = [pos[i] + (total if i < rot else 0) for i in order]
    rs = [sigs[i] for i in order]

    # 2. flap changes = peaks in the sample-to-sample distance. The values
    # are bimodal (camera noise vs a real flap drop), so split them with
    # Otsu and keep at most one change per half flap (non-max suppression).
    cons = np.array([0.0] + [sig_dist(rs[k - 1], rs[k], mvp) for k in range(1, n)])
    c8 = np.clip(cons * 255, 0, 255).astype(np.uint8).reshape(-1, 1)
    t_otsu, _ = cv2.threshold(c8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    th_otsu = float(min(0.5, max(vp.change_thresh, t_otsu / 255.0)))
    run_ink = float(np.median([ink[(r0 + j) % n] for j in range(L)]))
    n_glyph = NUM_FLAPS - run_len

    def segment(th, half):
        cand = [k for k in range(1, n) if cons[k] > th]
        keep = []
        for k in sorted(cand, key=lambda k: -cons[k]):
            if all(abs(k - j) > half for j in keep):
                keep.append(k)
        keep.sort()
        # 3. segments between the kept changes
        segs, prev = [], 0
        for k in keep:
            segs.append(list(range(prev, k)))
            prev = k
        segs.append(list(range(prev, n)))
        bounds = [(rpos[s[0] - 1] + rpos[s[0]]) / 2 for s in segs[1:]]
        seg_ink = [float(np.median([ink[order[k]] for k in s])) for s in segs]
        # 4. blank run = leading and trailing low-ink segments
        glyph_ink = sorted(seg_ink)[len(seg_ink) // 4] if len(seg_ink) > 4 else max(seg_ink)
        blank_level = run_ink + 0.35 * max(0.0, glyph_ink - run_ink)
        lo = 0
        while lo + 1 < len(segs) and seg_ink[lo + 1] <= blank_level and \
                (rpos[segs[lo + 1][-1]] - rpos[0]) < run_len * flap_w:
            lo += 1
        hi = len(segs) - 1
        while hi - 1 > lo and seg_ink[hi - 1] <= blank_level and \
                (rpos[-1] - rpos[segs[hi - 1][0]]) < run_len * flap_w:
            hi -= 1
        if lo + 1 > hi - 1:
            return None
        # 5. glyph windows between the blank runs
        g = [[bounds[si - 1], bounds[si], segs[si]] for si in range(lo + 1, hi)]
        return th, bounds[lo], bounds[hi - 1], g

    # Normal: Otsu threshold, at most one change per half flap. Only when
    # that can't find a plausible number of changes (some flaps drop in two
    # halves, or two flaps fall close together) fall back to a lower
    # threshold and closer spacing. The fallback finds more false changes,
    # so it must not replace a normal result that already works — on a
    # good-but-uneven reel (module 2) that shifted letters by up to 6 flaps.
    half_n = max(1, int(spf * 0.5))
    half_f = max(1, int(spf * 0.3))
    tries = []
    for th, half in [(th_otsu, half_n),
                     ((th_otsu + vp.change_thresh) / 2, half_n), (vp.change_thresh, half_n),
                     (vp.change_thresh, half_f), (0.9 * vp.change_thresh, half_f)]:
        r = segment(th, half)
        if r is None:
            continue
        tries.append((r, half))
        if abs(len(r[3]) - n_glyph) <= 6:
            break
    if not tries:
        raise ValueError("could not find glyph flaps after the blank run")
    (th, E, S2, g), half = min(tries, key=lambda t: abs(len(t[0][3]) - n_glyph) > 6)  # first plausible, else first
    if (th, half) != (th_otsu, half_n):
        notes.append(f"fallback: change threshold {th_otsu:.2f} → {th:.2f}"
                     + (", closer change spacing" if half != half_n else "") + " to find all flap changes")
    # A glyph image held for many flaps = the reel stopped flipping (jam).
    # Which flap it shows comes from its step position after the blank run
    # (counting windows would shift by every missed change before it); the
    # flap that failed to drop is the one after that.
    widths = [(b2 - a) / flap_w for a, b2, _ in g]
    jw = max(range(len(g)), key=lambda j: widths[j])
    idx_at = lambda a: (first_after + int(round((a - E) / flap_w))) % NUM_FLAPS
    shown = idx_at(g[jw][0])
    jam_k = g[jw][2][len(g[jw][2]) // 2]          # a sample in the middle of the jam
    sure = False
    if ref_crops and widths[jw] > 2.5:
        # a long jam can fool the blank-run anchor (a stuck run of low-ink
        # glyphs looks blank), so name the stuck glyph by its looks instead.
        # ref_crops: {idx: [crop, ...]} — every module uses the same font, so
        # references from any verified module work
        d = {k: min(match_dist(rs[jam_k], signature(c, mvp), mvp) for c in cs)
             for k, cs in ref_crops.items() if not expected[k] and cs}
        if d and min(d.values()) < 0.4:
            shown, sure = min(d, key=d.get), True
    stuck = (shown + 1) % NUM_FLAPS
    jam_args = (shown, stuck, widths[jw], g[jw][0] % total, order[jam_k])
    jam_txt = _jam_text(shown, stuck, widths[jw], g[jw][0] % total, reel, sure)
    if widths[jw] > 4.5:
        raise JamError(jam_txt, *jam_args)
    # reconcile the glyph windows to the expected count by image evidence,
    # not width: sticky flaps make one window long and the next ones short
    win = [[a, b2, smp] for a, b2, smp in g]
    if abs(len(win) - n_glyph) > 6:
        msg = (f"found {len(win)} glyph changes between the blank runs, expected {n_glyph} "
               f"(change threshold {th:.2f}, ink threshold {mvp.white_thresh}). ")
        if widths[jw] > 2.5:
            raise JamError(msg + "Likely " + jam_txt, *jam_args)
        raise ValueError(msg + "Either a flap jam (reel stopped flipping — check the camera view) "
                         "or the cell box doesn't cover exactly one window.")
    # sticky flaps: windows clearly wider than two flaps (one missed change
    # between similar glyphs already gives ~2)
    sticky = [(idx_at(g[j][0]), round(w, 1)) for j, w in enumerate(widths) if w > 2.6]
    mid_sig = lambda w: rs[w[2][len(w[2]) // 2]]
    while len(win) > n_glyph:   # merge the most similar neighbours
        j = min(range(len(win) - 1), key=lambda j: sig_dist(mid_sig(win[j]), mid_sig(win[j + 1]), mvp))
        win[j] = [win[j][0], win[j + 1][1], win[j][2] + win[j + 1][2]]
        win.pop(j + 1)
        notes.append("merged two similar-looking windows (flicker or bounce?)")
    while len(win) < n_glyph:   # split the widest (a missed change between similar glyphs)
        j = max(range(len(win)), key=lambda j: win[j][1] - win[j][0])
        a, b2, smp = win[j]
        m = (a + b2) / 2
        win[j:j + 1] = [[a, m, smp[:max(1, len(smp) // 2)]], [m, b2, smp[len(smp) // 2:] or smp]]
        notes.append(f"split a {b2 - a:.0f}-step window in two (similar glyphs?)")
    flaps = [(a, b2) for a, b2, _ in win]

    windows = {}
    for j, (a, b2) in enumerate(flaps):
        windows[(first_after + j) % NUM_FLAPS] = [a, b2]
    run_w = (E + total - S2) / run_len
    if not 0.6 * flap_w < run_w < 1.5 * flap_w:
        notes.append(f"blank run width {run_w * run_len:.0f} steps looks odd")
    for j in range(run_len):
        idx = (run_start_idx + j) % NUM_FLAPS
        a = S2 + j * run_w
        windows[idx] = [a, a + run_w]

    # reference sample per index: nearest sample to the window centre
    ref_sample = {}
    for idx, (a, b2) in windows.items():
        c = (a + b2) / 2
        best = min(range(n), key=lambda k: abs(((pos[k] - c + total / 2) % total) - total / 2))
        ref_sample[idx] = best
    return {"windows": windows, "ref_sample": ref_sample, "notes": notes,
            "white_thresh": mvp.white_thresh, "change_thresh": round(th, 3),
            "changes": len(g), "expected_changes": n_glyph, "sticky": sticky}


def _sweeps_agree(wa, wb, total, tol_frac=0.15):
    """Two sweeps' windows agree when every index's centre is within
    tol_frac of a flap (hall jitter included)."""
    tol = tol_frac * total / NUM_FLAPS
    for idx in wa:
        if idx not in wb:
            return False
        ca, cb = sum(wa[idx]) / 2, sum(wb[idx]) / 2
        d = (ca - cb + total / 2) % total - total / 2
        if abs(d) > tol:
            return False
    return True


def average_windows(window_sets, total):
    """Average per-index windows from several sweeps (aligned to the first)."""
    ref = window_sets[0]
    out = {}
    for idx in ref:
        c0 = (ref[idx][0] + ref[idx][1]) / 2
        starts, ends = [], []
        for ws in window_sets:
            a, b = ws[idx]
            shift = round((c0 - (a + b) / 2) / total) * total
            starts.append(a + shift)
            ends.append(b + shift)
        out[idx] = [statistics.mean(starts), statistics.mean(ends)]
    return out


def solve(windows, offset, total):
    """New home offset putting index 0's window centre at step 0, plus the
    map (every index's window centre relative to the new zero)."""
    a, b = windows[0]
    mid0 = (a + b) / 2
    new_offset = int(round(offset + mid0)) % total
    pos, shifted = {}, {}
    for idx, (s, e) in windows.items():
        c = 0.0 if idx == 0 else ((s + e) / 2 - mid0) % total
        half = (e - s) / 2
        pos[idx] = int(round(c)) % total
        shifted[idx] = [round(c - half, 1), round(c + half, 1)]
    return new_offset, pos, shifted


# ---------------------------------------------------------------------------
# bus helpers
# ---------------------------------------------------------------------------

def push_module(ctx, mid, verify=True, retries=1):
    """Write offset, total and full map from the store to the module;
    read back and retry once if it doesn't match."""
    for attempt in range(retries + 1):
        err = _push_once(ctx, mid, verify)
        if not err:
            return None
        if attempt < retries:
            ctx.log(f"  module {mid}: readback mismatch ({err}), pushing again")
    return err


def _push_once(ctx, mid, verify=True):
    m = ctx.store.module(mid)
    b = ctx.bus
    b.set_offset(mid, m["offset"])
    b.set_total(mid, m["total"])
    b.erase_map(mid)
    time.sleep(0.6)  # erase writes 128 EEPROM bytes (~3.4 ms each); serial buffer is small
    for idx, p in sorted(((int(k), v) for k, v in m["map"].items())):
        b.write_map(mid, idx, p)
    if not verify or not m["can_reply"]:
        return None
    time.sleep(0.1)
    d = b.dump(mid)
    if d is None:
        return "no reply to dump"
    return diff_module(m, d) or None


def diff_module(m, dump):
    """Human-readable differences between the stored config and a dump."""
    out = []
    if dump["offset"] != m["offset"]:
        out.append(f"offset {dump['offset']} ≠ {m['offset']}")
    if dump["total"] != m["total"]:
        out.append(f"total {dump['total']} ≠ {m['total']}")
    want = {int(k): v for k, v in m["map"].items()}
    for idx in sorted(set(want) | set(dump["map"])):
        if want.get(idx) != dump["map"].get(idx):
            out.append(f"map[{idx}] {dump['map'].get(idx)} ≠ {want.get(idx)}")
    return out


# ---------------------------------------------------------------------------
# jobs
# ---------------------------------------------------------------------------

def job_dump_all(ctx, ids):
    res = {}
    for n, mid in enumerate(ids):
        ctx.check()
        m = ctx.store.module(mid)
        if not m["can_reply"]:
            res[mid] = {"status": "receive-only"}
            continue
        d = ctx.bus.dump(mid)
        if d is None:
            res[mid] = {"status": "no reply"}
        else:
            res[mid] = {"status": "ok", "dump": d, "diff": diff_module(m, d)}
        ctx.progress((n + 1) / len(ids), f"dump {mid}")
    return res


def job_push_all(ctx, ids):
    res = {}
    for n, mid in enumerate(ids):
        ctx.check()
        res[mid] = push_module(ctx, mid) or "ok"
        ctx.log(f"module {mid}: {res[mid]}")
        ctx.progress((n + 1) / len(ids), f"push {mid}")
    return res


def job_backup_all(ctx, ids):
    """Before a jig visit or anything risky: one file with the stored
    calibration and, for modules that reply, the live EEPROM. Also pins the
    current stored state as a snapshot."""
    data = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "modules": {}}
    for n, mid in enumerate(ids):
        ctx.check()
        m = ctx.store.module(mid)
        e = {"stored": ctx.store._cfg(m), "can_reply": m["can_reply"]}
        if m["can_reply"]:
            d = ctx.bus.dump(mid)
            e["eeprom"] = d and {"offset": d["offset"], "total": d["total"],
                                 "map": {str(k): v for k, v in d["map"].items()}}
            e["diff"] = diff_module(m, d) if d else ["no reply"]
            ctx.log(f"module {mid}: " + ("EEPROM matches stored" if d and not e["diff"]
                                         else "no reply" if not d else f"EEPROM differs ({len(e['diff'])}): "
                                         + "; ".join(e["diff"][:4])))
        else:
            ctx.log(f"module {mid}: receive-only, stored calibration backed up")
        ctx.store.snapshot(mid, "backup")
        data["modules"][str(mid)] = e
        ctx.progress((n + 1) / len(ids), f"backup {mid}")
    p = ctx.store.save_backup(data)
    ctx.log(f"backup written: {p}")
    return {"path": p}


def job_restore(ctx, mid, source="stored", from_id=None):
    """Write a known-good calibration back into a module's EEPROM.

    source: "stored" (modules.json as it is), a snapshot id, or
    "session:<name>" (state before that calibration run). A non-stored
    source becomes the stored calibration first.
    from_id: the ID the module answers on right now, if not mid — e.g.
    freshly flashed with another HARDCODED_ID. It is renamed with 'i' first.
    """
    store = ctx.store
    m = store.module(mid)
    if source and source != "stored":
        cfg = store.load_snapshot(mid, source)
        if not cfg:
            raise ValueError(f"no snapshot {source} for module {mid}")
        m["map"] = {str(k): int(v) for k, v in cfg["map"].items()}
        store.update_module(mid, f"restored from {source}", offset=int(cfg["offset"]), total=int(cfg["total"]))
        ctx.log(f"module {mid}: stored calibration set from {source} "
                f"(offset {cfg['offset']}, {len(cfg['map'])} positions)")
    if from_id is not None and int(from_id) != int(mid):
        ctx.log(f"module answering on ID {from_id}: renaming to {mid}")
        ctx.bus.send(f"m{int(from_id)}i{int(mid)}")
        time.sleep(0.3)
    ctx.check()
    err = push_module(ctx, mid)
    if err:
        ctx.log(f"✗ module {mid}: restore failed — {err}")
        return {"ok": False, "error": err}
    if m["can_reply"]:
        ctx.log(f"✓ module {mid}: restored, EEPROM read back and matches")
    else:
        ctx.log(f"✓ module {mid}: restore sent (receive-only, can't read back) — run Verify to check with the camera")
    ctx.bus.home(mid)
    return {"ok": True, "verified_readback": m["can_reply"]}


def measure_steps_per_rev(ctx, mid, tries=3, max_spread=8):
    """Run the firmware's hall-to-hall count ('c') a few times; return the
    median when the readings agree, else None (keeps the stored total)."""
    got = []
    for _ in range(tries):
        ctx.check()
        t = ctx.bus.measure_total(mid)
        if t and 3900 <= t <= 4300:
            got.append(t)
        if len(got) == 2 and abs(got[0] - got[1]) <= 2:
            break
    if not got:
        ctx.log(f"  module {mid}: steps/rev measurement got no reply — keeping {ctx.store.module(mid)['total']}")
        return None
    got.sort()
    spread = got[-1] - got[0]
    if spread > max_spread:
        ctx.log(f"  module {mid}: steps/rev readings {got} disagree by {spread} — magnet not seen cleanly; "
                f"keeping {ctx.store.module(mid)['total']}")
        return None
    t = got[len(got) // 2]
    old = ctx.store.module(mid)["total"]
    ctx.log(f"  module {mid}: measured {t} steps/rev (readings {got}; was {old})")
    return t


def job_calibrate(ctx, ids, step=8, sweeps=3, jitter_homes=5, verify_passes=2, measure_total=False,
                  refine_rounds=3):
    store = ctx.store
    session = store.new_session("calibrate")
    reel_of = {i: store.module(i)["reel"] for i in ids}
    vp = ctx.vp
    summary = {}

    # 1. preflight
    ctx.log("Pre-flight: reading EEPROM of every module that can reply")
    before = {}
    for mid in ids:
        m = store.module(mid)
        if not m["can_reply"]:
            ctx.bus.set_offset(mid, m["offset"])
            ctx.bus.set_total(mid, m["total"])
            continue
        d = ctx.bus.dump(mid)
        before[mid] = d
        if d is None:
            # can't read it: make the module match what we store, since the
            # sweep maths assumes we know the offset it homes with
            ctx.log(f"  module {mid}: no reply — setting offset {m['offset']} / total {m['total']} from stored values")
            ctx.bus.set_offset(mid, m["offset"])
            ctx.bus.set_total(mid, m["total"])
            continue
        if 3900 <= d["total"] <= 4300:
            m["total"] = d["total"]
        else:
            ctx.bus.set_total(mid, m["total"])
        if 0 <= d["offset"] < m["total"]:
            m["offset"] = d["offset"]   # the offset the module will actually home with
        else:
            ctx.bus.set_offset(mid, m["offset"])
        if measure_total:
            t = measure_steps_per_rev(ctx, mid)
            if t:
                m["total"] = t
    with open(os.path.join(session, "before.json"), "w") as f:
        json.dump(before, f, indent=2)

    # 2. sweep (several times: the firmware re-anchors at the hall magnet
    # mid-revolution, so each sweep sees one jitter sample; averaging helps)
    results = {i: [] for i in ids}
    first_trace = {}
    vis = {}
    jammed = {}          # mid -> JamError; hard jams are dropped from later sweeps
    sweep_ids = list(ids)
    job_active = ctx.active
    with open(os.path.join(session, "sweep.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["sweep", "module", "pos", "blank", "white_px"])
        for sw in range(sweeps):
            ctx.log(f"Sweep {sw + 1}/{sweeps}" + ("" if sweep_ids == list(ids) else f" (modules {sweep_ids})"))
            ctx.active = set(sweep_ids)
            traces = sweep(ctx, sweep_ids, step, frac=(0.6 * sw / sweeps, 0.6 * (sw + 1) / sweeps))
            np.savez_compressed(os.path.join(session, f"sweep{sw}.npz"),
                                pos=np.array([t[0] for t in next(iter(traces.values()))]),
                                **{f"m{mid}": np.stack([t[3] for t in tr]) for mid, tr in traces.items()})
            jam_now = {}
            for mid, tr in traces.items():
                for p, sig, bl, _ in tr:
                    w.writerow([sw, mid, p, int(bl), int(sig.sum())])
                try:
                    res = analyze(tr, store.module(mid)["total"], reel_of[mid], vp, glyph_refs(store))
                except JamError as e:
                    ctx.log(f"  module {mid}, sweep {sw + 1}: {e}")
                    cv2.imwrite(os.path.join(session, f"jam_m{mid}_s{sw}_i{e.shown:02d}.png"), tr[e.sample][3])
                    jammed[mid] = jam_now[mid] = e
                    continue
                except ValueError as e:
                    ctx.log(f"  module {mid}, sweep {sw + 1}: {e}")
                    continue
                for note in res["notes"]:
                    ctx.log(f"  module {mid}: {note}")
                results[mid].append(res["windows"])
                vis.setdefault(mid, {"white_thresh": res["white_thresh"], "change_thresh": res["change_thresh"]})
                first_trace.setdefault(mid, (tr, res))
            # a module that jammed hard and has nothing usable won't get better
            # by sweeping again: skip it so the others don't wait on it
            drop = [mid for mid in sweep_ids if mid in jam_now and jam_now[mid].hard and not results[mid]]
            for mid in drop:
                ctx.log(f"  module {mid}: hard jam — skipped for the remaining sweeps")
                sweep_ids.remove(mid)
            if not sweep_ids:
                break
            # two sweeps that agree are enough; a third only helps if they don't
            if sw >= 1 and sw + 1 < sweeps and all(
                    len(results[mid]) >= 2 and _sweeps_agree(results[mid][-2], results[mid][-1],
                                                             store.module(mid)["total"])
                    for mid in sweep_ids):
                ctx.log(f"  sweeps {sw} and {sw + 1} agree for every module — skipping the rest")
                break
    ctx.active = job_active

    # 3. combine + push
    ok_ids = []
    for mid in ids:
        m = store.module(mid)
        if not results[mid]:
            j = jammed.get(mid)
            hint = f" — free the '{label(j.stuck, reel_of[mid])}' flap (index {j.stuck})" if j else ""
            ctx.log(f"✗ module {mid}: no usable sweep{hint}")
            summary[mid] = {"status": "failed", "error": "no sweep could be analysed",
                            **({"stuck_flap": j.stuck} if j else {})}
            continue
        windows = average_windows(results[mid], m["total"])
        old_off = m["offset"]
        new_off, pos, shifted = solve(windows, old_off, m["total"])
        # flaps the sweep reached after passing the hall magnet: their
        # positions are relative to a second, independently jittered anchor
        p_hall = m["total"] - old_off
        post = sorted(k for k, (a, b) in windows.items() if ((a + b) / 2) % m["total"] >= p_hall)
        tr, res = first_trace[mid]
        for idx, k in res["ref_sample"].items():
            store.save_ref(mid, idx, tr[k][3])
        store.update_module(mid, "camera calibration", offset=new_off,
                            map={str(k): v for k, v in sorted(pos.items())},
                            windows={str(k): v for k, v in sorted(shifted.items())}, post_hall=post,
                            vision=vis.get(mid, {}))
        err = push_module(ctx, mid)
        ctx.log(f"✓ module {mid}: offset {old_off} → {new_off}, 64 positions written "
                f"({len(results[mid])} sweep(s))" + (f" (readback: {err})" if err else ""))
        summary[mid] = {"status": "calibrated", "offset": new_off, "readback": err}
        ok_ids.append(mid)
    ctx.progress(0.65, "written")
    if not ok_ids:
        return summary

    # 4. homing jitter → refine offset
    if jitter_homes:
        jit = job_jitter(ctx, ok_ids, homes=jitter_homes, frac=(0.65, 0.75), apply=True)
        for mid, j in jit.items():
            summary[mid]["jitter"] = j

        jit2 = job_hall_frame(ctx, ok_ids, homes=jitter_homes, frac=(0.8, 0.85))
        for mid, j in jit2.items():
            summary[mid]["post_hall"] = j

    # 5. verify
    if verify_passes:
        ver = job_verify(ctx, ok_ids, passes=verify_passes, frac=(0.8, 1.0), session=session)
        for mid, v in ver.items():
            summary[mid]["verify"] = v
            if v["fails"] == 0:
                store.update_module(mid, "verified", last_verified=time.strftime("%Y-%m-%dT%H:%M:%S"))
        bad = [mid for mid, v in ver.items() if v["fails"]]
        if bad and refine_rounds:
            ref = job_fix(ctx, bad, rounds=refine_rounds, session=session, frac=(0.9, 1.0))
            for mid, r in ref.items():
                summary[mid]["refine"] = r
    with open(os.path.join(session, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2, default=str)
    ctx.log(f"Session saved in {session}")
    return summary


def job_jitter(ctx, ids, homes=5, frac=(0.0, 1.0), apply=False, probe_step=4):
    """Home repeatedly and find the blank→index-1 boundary each time. Its
    spread is the hall jitter; its mean (vs the expected half window) is the
    remaining offset error, applied when apply=True."""
    store, vp = ctx.store, ctx.vp
    results = {i: [] for i in ids}
    span = int(1.6 * max(store.module(i)["total"] for i in ids) / NUM_FLAPS)
    for r in range(homes):
        ctx.log(f"Jitter probe: home {r + 1}/{homes}")
        frame = ctx.home_all(ids)
        cells = ctx.geom.cells(frame)
        mv = {i: ctx.mvp(i) for i in ids}
        base = {i: signature(cells[i], mv[i]) for i in ids}
        prev_p = 0
        found = {}
        for p in range(probe_step, span, probe_step):
            ctx.bus.goto(p, "*")
            frame = ctx.settle(probe_step)
            cells = ctx.geom.cells(frame)
            for i in ids:
                if i not in found and sig_dist(base[i], signature(cells[i], mv[i]), mv[i]) > mv[i].change_thresh:
                    found[i] = (prev_p + p) / 2
            prev_p = p
            if len(found) == len(ids):
                break
        for i in ids:
            results[i].append(found.get(i))
        ctx.progress(frac[0] + (frac[1] - frac[0]) * (r + 1) / homes, f"jitter {r + 1}")
    out = {}
    for i in ids:
        vals = [v for v in results[i] if v is not None]
        m = store.module(i)
        if len(vals) < max(2, homes // 2):
            out[i] = {"error": "boundary after blank not found — offset far off?", "samples": results[i]}
            ctx.log(f"✗ module {i}: jitter probe failed {results[i]}")
            continue
        win0 = m.get("windows", {}).get("0")
        expected = win0[1] if win0 else m["total"] / NUM_FLAPS / 2
        mean = statistics.mean(vals)
        spread = max(vals) - min(vals)
        corr = int(round(mean - expected))
        corr = (corr + m["total"] // 2) % m["total"] - m["total"] // 2
        out[i] = {"mean": round(mean, 1), "spread": spread, "correction": corr, "samples": vals}
        msg = f"module {i}: hall spread {spread:.0f} steps, offset correction {corr:+d}"
        if spread > m["total"] / NUM_FLAPS / 2:
            msg += "  ⚠ spread exceeds half a flap — check magnet seating"
        ctx.log(msg)
        if apply and abs(corr) >= probe_step:
            new_off = (m["offset"] + corr) % m["total"]
            store.update_module(i, f"jitter correction {corr:+d}", offset=new_off,
                                jitter={"mean": round(mean, 1), "spread": spread})
            ctx.bus.set_offset(i, new_off)
        else:
            store.update_module(i, "jitter probe", jitter={"mean": round(mean, 1), "spread": spread})
    return out


def job_hall_frame(ctx, ids, homes=5, frac=(0.0, 1.0), probe_step=4):
    """Re-centre the flaps that the sweep measured after the hall magnet.

    The firmware resets its step counter at every hall edge, so a sweep's
    positions past the magnet carry that pass's jitter, not the home's. Here
    we measure one boundary past the magnet over several homes and shift all
    post-magnet map entries by (mean observed - swept) boundary."""
    store, vp = ctx.store, ctx.vp
    plan = {}
    for i in ids:
        m = store.module(i)
        post = m.get("post_hall") or []
        flap_w = m["total"] / NUM_FLAPS
        p_hall = m["total"] - m["offset"]
        bl = blank_flags(m["reel"])
        W = m["windows"]

        def prev_centre(k):
            a, b = W[str((k - 1) % NUM_FLAPS)]
            return (a + b) / 2

        # probe from the centre of the previous flap (must already be past the
        # magnet) to this flap's start; skip blank→blank (invisible) boundaries
        cands = [k for k in post if k != 0 and not (bl[k] and bl[(k - 1) % NUM_FLAPS])
                 and prev_centre(k) >= p_hall + 8
                 and W[str(k)][0] + flap_w < m["total"]]
        if cands:
            k = min(cands, key=lambda c: W[str(c)][0])
            plan[i] = {"idx": k, "expected": W[str(k)][0], "flap_w": flap_w,
                       "start": int(prev_centre(k))}
        elif post:
            ctx.log(f"  module {i}: no usable boundary past the magnet; post-magnet flaps not re-centred")
    if not plan:
        return {}
    found = {i: [] for i in plan}
    for r in range(homes):
        ctx.log(f"Post-magnet probe: home {r + 1}/{homes}")
        ctx.home_all(list(plan))
        starts = {i: p["start"] for i, p in plan.items()}
        for i, p0 in starts.items():
            ctx.bus.goto(p0, i)
        frame = ctx.settle(max(starts.values()), timeout=5.0)
        cells = ctx.geom.cells(frame)
        mv = {i: ctx.mvp(i) for i in plan}
        base = {i: signature(cells[i], mv[i]) for i in plan}
        hit = {}
        for n in range(1, int(2 * max(p["flap_w"] for p in plan.values()) / probe_step) + 1):
            for i, p0 in starts.items():
                if i not in hit:
                    ctx.bus.goto(p0 + n * probe_step, i)
            frame = ctx.settle(probe_step)
            cells = ctx.geom.cells(frame)
            for i, p0 in starts.items():
                if i not in hit and sig_dist(base[i], signature(cells[i], mv[i]), mv[i]) > mv[i].change_thresh:
                    hit[i] = p0 + (n - 0.5) * probe_step
            if len(hit) == len(plan):
                break
        for i in plan:
            found[i].append(hit.get(i))
        # The probe parks right after the hall edge, i.e. possibly still on the
        # magnet. Firmware homeModule() stops at once when already on the
        # magnet, which would give a wrong zero, so move well clear first.
        for i, p0 in starts.items():
            ctx.bus.goto(int(p0 + 6 * plan[i]["flap_w"]) % store.module(i)["total"], i)
        ctx.settle(int(6 * max(p["flap_w"] for p in plan.values())))
        ctx.progress(frac[0] + (frac[1] - frac[0]) * (r + 1) / homes, f"post-magnet {r + 1}")
    out = {}
    for i, p in plan.items():
        vals = [v for v in found[i] if v is not None]
        m = store.module(i)
        if len(vals) < max(2, homes // 2):
            out[i] = {"error": "boundary not found", "samples": found[i]}
            ctx.log(f"✗ module {i}: post-magnet probe failed")
            continue
        shift = int(round(statistics.mean(vals) - p["expected"]))
        out[i] = {"shift": shift, "spread": max(vals) - min(vals), "samples": vals, "idx": p["idx"], "expected": p["expected"], "start": p["start"]}
        ctx.log(f"module {i}: post-magnet flaps shifted {shift:+d} (spread {max(vals) - min(vals):.0f})")
        if abs(shift) >= probe_step:
            T = m["total"]
            for k in m.get("post_hall", []):
                if k == 0:
                    continue
                m["map"][str(k)] = (m["map"][str(k)] + shift) % T
                a, b = m["windows"][str(k)]
                m["windows"][str(k)] = [a + shift, b + shift]
                ctx.bus.write_map(i, k, m["map"][str(k)])
            store.update_module(i, f"post-magnet shift {shift:+d}")
    return out


def job_health(ctx, ids, homes=4, probe_idx=(8, 30, 45)):
    """Read-only hardware check, nothing is written to the modules.

      1. flip test: one sweep → jams (which flap) and sticky flaps;
      2. homing: does the reel stop after a home (hall sensor sees the magnet)?
      3. repeatability: home several times, show the same indices, compare
         the images → drum slip / loose magnet;
      4. magnet: hall spread from the jitter probe.
    Ends with one verdict per module and the fix to try."""
    store = ctx.store
    session = store.new_session("health")
    rep = {i: {"issues": []} for i in ids}

    def issue(mid, kind, text):
        rep[mid]["issues"].append({"kind": kind, "text": text})

    # 1. flip test
    ctx.log("Health 1/4: flip test (one sweep)")
    traces = sweep(ctx, ids, 8, frac=(0.0, 0.45))
    for mid, tr in traces.items():
        m = store.module(mid)
        reel = m["reel"]
        try:
            res = analyze(tr, m["total"], reel, ctx.vp, glyph_refs(store))
        except JamError as e:
            cv2.imwrite(os.path.join(session, f"jam_m{mid}_i{e.shown:02d}.png"), tr[e.sample][3])
            rep[mid]["jam"] = {"shown": e.shown, "stuck": e.stuck, "flaps": round(e.flaps, 1)}
            issue(mid, "jam", f"reel stops after '{label(e.shown, reel)}' for {e.flaps:.0f} flaps — "
                              f"free the '{label(e.stuck, reel)}' flap (index {e.stuck})")
            continue
        except ValueError as e:
            issue(mid, "sweep", f"sweep not readable: {e}")
            continue
        rep[mid]["changes"] = f"{res['changes']}/{res['expected_changes']}"
        if res["sticky"] or res["changes"] < res["expected_changes"] - 4:
            where = ", ".join(f"'{label(i, reel)}' ({w} flaps)" for i, w in res["sticky"][:6])
            issue(mid, "sticky", f"{res['changes']}/{res['expected_changes']} flap changes"
                                 + (f"; reel pauses on {where}" if where else "")
                                 + " — check the flaps after those swing freely")

    # 2 + 3. homing and repeatability
    ctx.log(f"Health 2/4: homing + repeatability ({homes} homes)")
    mv = {i: ctx.mvp(i) for i in ids}
    seen = {i: {k: [] for k in probe_idx} for i in ids}
    spinning = {i: 0 for i in ids}
    for r in range(homes):
        frame = ctx.home_all(ids)
        time.sleep(0.6)
        frame2, _, _ = ctx.cam.latest()
        c1, c2 = ctx.geom.cells(frame), ctx.geom.cells(frame2)
        for i in ids:
            if sig_dist(signature(c1[i], mv[i]), signature(c2[i], mv[i]), mv[i]) > mv[i].change_thresh:
                spinning[i] += 1
        prev = {i: 0 for i in ids}               # every module sits at step 0 after the home
        for k in probe_idx:
            # wait for the longest move in the row, not one flap's worth
            # (a short wait photographed reels that were still turning)
            steps = 0
            for i in ids:
                m = store.module(i)
                tgt = m["map"].get(str(k), k * m["total"] // NUM_FLAPS)
                steps = max(steps, (tgt - prev[i]) % m["total"])
                prev[i] = tgt
            ctx.bus.show_index(k, "*")
            ctx.settle(steps + 64, timeout=ctx.move_time(steps) + 3.0)
            time.sleep(0.3)                           # let the last flap stop bouncing
            frame, _, _ = ctx.cam.latest()
            cells = ctx.geom.cells(frame)
            for i in ids:
                seen[i][k].append(cells[i].copy())
        ctx.progress(0.45 + 0.3 * (r + 1) / homes, f"repeat {r + 1}")
    pool = glyph_refs(store)
    for i in ids:
        reel = store.module(i)["reel"]
        if spinning[i]:
            issue(i, "homing", f"reel still turning after {spinning[i]}/{homes} homes — hall sensor doesn't "
                               "see the magnet: check magnet seating / sensor gap")
        bad = []
        for k, crops in seen[i].items():
            # which glyph is showing: nearest reference among k±3 (same font on
            # every module). Slip = it differs between homes; a pixel of flap
            # sag is not slip.
            who = [_identify(mv[i], c, k, pool) for c in crops]
            if None in who:   # no references: fall back to a loose image test
                sigs = [signature(c, mv[i]) for c in crops]
                spread = max(match_dist(sigs[0], s, mv[i]) for s in sigs[1:]) if len(sigs) > 1 else 0.0
                differs, wrong = spread > 0.35, False
            else:
                differs = len(set(who)) > 1
                wrong = not differs and who[0] != k
            if differs or wrong:
                for n, c in enumerate(crops):
                    cv2.imwrite(os.path.join(session, f"repeat_m{i}_i{k:02d}_h{n}.png"), c)
            if differs:
                bad.append(label(k, reel) + ("" if None in who else
                                            " (saw " + "/".join(label(w, reel) for w in who) + ")"))
            elif wrong:
                rep[i].setdefault("off", []).append(f"{label(k, reel)} shows {label(who[0], reel)}")
        if bad:
            issue(i, "slip", f"lands differently from home to home: {'; '.join(bad)} — "
                             "drum slipping on the motor shaft, or the magnet is loose")
        if rep[i].get("off") and not bad:
            issue(i, "calibration", f"consistently off: {'; '.join(rep[i]['off'])} — repeatable, "
                                    "so re-run Calibrate (or Refine) once the hardware is OK")

    # 4. magnet spread (only modules that home)
    homing_ok = [i for i in ids if not spinning[i]]
    if homing_ok:
        ctx.log("Health 3/4: magnet spread")
        jit = job_jitter(ctx, homing_ok, homes=homes, frac=(0.75, 0.98), apply=False)
        for i, j in jit.items():
            half = store.module(i)["total"] / NUM_FLAPS / 2
            if "error" in j:
                issue(i, "magnet", "home boundary not found — uncalibrated or homing is off")
            else:
                rep[i]["hall_spread"] = j["spread"]
                if j["spread"] > half:
                    issue(i, "magnet", f"hall spread {j['spread']:.0f} steps (> half a flap) — reseat the magnet")
                elif j["spread"] > half / 2:
                    issue(i, "magnet", f"hall spread {j['spread']:.0f} steps (borderline) — check the magnet "
                                       "sits flat and close to the sensor")

    # verdicts
    ctx.log("Health 4/4: report")
    for i in ids:
        r = rep[i]
        r["ok"] = not r["issues"]
        store.update_module(i, "health check", health={"t": time.strftime("%Y-%m-%dT%H:%M:%S"), **r})
        extra = []
        if "changes" in r:
            extra.append(f"changes {r['changes']}")
        if "hall_spread" in r:
            extra.append(f"hall spread {r['hall_spread']:.0f}")
        ctx.log(f"{'✓' if r['ok'] else '✗'} module {i}: {'OK' if r['ok'] else 'needs work'}"
                + (f" ({', '.join(extra)})" if extra else ""))
        for it in r["issues"]:
            ctx.log(f"    [{it['kind']}] {it['text']}")
    with open(os.path.join(session, "health.json"), "w") as f:
        json.dump(rep, f, indent=2, default=str)
    ctx.progress(1.0, "done")
    return rep


def _identify(mvp, crop, k, pool, reach=3):
    """Index (k±reach) whose pooled reference looks most like the crop, or
    None without references."""
    s = signature(crop, mvp)
    best, bd = None, None
    for j in range(k - reach, k + reach + 1):
        j %= NUM_FLAPS
        for c in pool.get(j, []):
            d = match_dist(s, signature(c, mvp), mvp)
            if bd is None or d < bd:
                best, bd = j, d
    return best


def glyph_refs(store):
    """{idx: [crop, ...]} from every module that passed a camera verify.
    Used to name a stuck glyph on any module (same font everywhere)."""
    pool = {}
    # crops depend on where the cell boxes sit: references saved before the
    # latest rig save (realignment) no longer line up with today's crops
    rig_t = os.path.getmtime(store.align_path()) if os.path.exists(store.align_path()) else 0
    for mid, m in store.modules.items():
        p0 = store.ref_path(mid, 1)
        if not os.path.exists(p0) or os.path.getmtime(p0) < rig_t:
            continue
        # references are rewritten by every calibration: only trust them
        # when a verify passed after the latest one
        cal_t = max((h["t"] for h in m.get("history", []) if h.get("note") == "camera calibration"), default="")
        if m.get("last_verified", "") > cal_t:
            for k, c in store.load_refs(mid).items():
                pool.setdefault(k, []).append(c)
    return pool


def _refs_for(ctx, mid):
    mv = ctx.mvp(mid)
    return {k: signature(v, mv) for k, v in ctx.store.load_refs(mid).items()}


def judge(vp, crop, idx, refs, reel):
    """Is the crop showing flap idx? Compares against this module's own
    reference crops of idx and its neighbours (the realistic error is
    off-by-one or two). Identical-looking neighbours (blank run) count as a
    match. Without references, falls back to the blank test."""
    bl = blank_flags(reel)
    if idx not in refs:
        return (is_blank(crop, vp) == bl[idx]), "no reference"
    s = signature(crop, vp)
    cands = {k % NUM_FLAPS for k in range(idx - 2, idx + 3)}
    dists = {k: match_dist(s, refs[k], vp) for k in cands if k in refs}
    best = min(dists, key=dists.get)
    same_look = best == idx or (bl[best] and bl[idx])
    # blank vs blank: glare makes blank flaps differ a little, and every
    # blank looks the same anyway, so the nearest-reference test is enough
    # dim light: the crop was brightened (vision.normalize) and is noisier,
    # so allow a bit more distance; the nearest-reference test still has to
    # pick idx, which is what catches off-by-one errors
    thr = max(vp.change_thresh * 1.5, 0.2)
    if is_dim_ink(crop, vp):
        thr = max(thr, vp.dim_match)
    ok = same_look and (bl[idx] or dists[idx] <= thr)
    if ok:
        return True, None
    return False, label(best, reel) if best != idx else f"d={dists[idx]:.2f}"


def job_verify(ctx, ids, passes=2, frac=(0.0, 1.0), session=None, order=None):
    """Home, then show every index in ascending order; judge each by camera."""
    store, vp = ctx.store, ctx.vp
    session = session or store.new_session("verify")
    refs = {i: _refs_for(ctx, i) for i in ids}
    mvs = {i: ctx.mvp(i) for i in ids}
    reel = {i: store.module(i)["reel"] for i in ids}
    order = order or list(range(1, NUM_FLAPS)) + [0]
    res = {i: {"fails": 0, "checks": 0, "failed": []} for i in ids}
    total_steps = passes * len(order)
    n = 0
    for pss in range(passes):
        ctx.log(f"Verify pass {pss + 1}/{passes}")
        ctx.check_alignment()
        ctx.home_all(ids)
        for idx in order:
            ctx.bus.show_index(idx, "*")
            frame = ctx.settle(int(2 * max(store.module(i)["total"] for i in ids) / NUM_FLAPS))
            cells = ctx.geom.cells(frame)
            for i in ids:
                ok, why = judge(mvs[i], cells[i], idx, refs[i], reel[i])
                res[i]["checks"] += 1
                if not ok:
                    res[i]["fails"] += 1
                    res[i]["failed"].append({"pass": pss, "idx": idx, "want": label(idx, reel[i]), "saw": why})
                    cv2.imwrite(os.path.join(session, f"fail_m{i}_p{pss}_i{idx:02d}.png"), cells[i])
            n += 1
            ctx.progress(frac[0] + (frac[1] - frac[0]) * n / total_steps, f"verify {idx}")
    for i in ids:
        r = res[i]
        ctx.log(f"{'✓' if r['fails'] == 0 else '✗'} module {i}: {r['checks'] - r['fails']}/{r['checks']} correct"
                + ("" if not r["failed"] else "  failed: " + ", ".join(f"{f['want']}" for f in r["failed"][:10])))
    return res


def _who(sig, k, refsigs, vp, reach=2):
    """Which index (k±reach) this signature matches best, by the module's own
    reference crops. None without references."""
    best, bd = None, None
    for j in range(k - reach, k + reach + 1):
        j %= NUM_FLAPS
        if j in refsigs:
            d = match_dist(sig, refsigs[j], vp)
            if bd is None or d < bd:
                best, bd = j, d
    return best


def scan_windows(ctx, todo, step=8, reach=96, points=None):
    """Measure where each listed index is actually visible.

    todo: {mid: [idx, ...]}. One home, then every module steps forward
    through [map[idx]-reach, map[idx]+reach] for its indices in ascending
    order (forward-only, the way the display moves anyway), photographing
    each step. Returns {mid: {idx: (first_pos, last_pos) or None}}."""
    store = ctx.store
    plan, refs, mvs = {}, {}, {}
    for mid, idxs in todo.items():
        m = store.module(mid)
        T = m["total"]
        pts = set()
        for k in idxs:
            c = m["map"].get(str(k), k * T // NUM_FLAPS)
            pts.update(p for p in range(c - reach, c + reach + 1, step) if 0 < p < T)
        if points is not None:
            pts = set(points[mid])
        plan[mid] = sorted(p for p in pts if 0 < p < T)
        mvs[mid] = ctx.mvp(mid)
        refs[mid] = _refs_for(ctx, mid)
    ids = list(todo)
    ctx.home_all(ids)
    seen = {mid: [] for mid in ids}           # (pos, who)
    cur = {mid: 0 for mid in ids}
    n = max(len(p) for p in plan.values())
    for s in range(n):
        ctx.check()
        moved = 0
        for mid in ids:
            if s < len(plan[mid]):
                p = plan[mid][s]
                ctx.bus.goto(p, mid)
                moved = max(moved, p - cur[mid])
                cur[mid] = p
        ctx.settle(moved, timeout=ctx.move_time(moved) + 2.0)
        cells = ctx.geom.cells(ctx.cam.latest()[0])
        for mid in ids:
            if s < len(plan[mid]):
                sig = signature(cells[mid], mvs[mid])
                k_near = min(todo[mid], key=lambda k: abs(store.module(mid)["map"].get(str(k), 0) - cur[mid]))
                seen[mid].append((cur[mid], _who(sig, k_near, refs[mid], mvs[mid], reach=3)))
    out = {}
    for mid in ids:
        out[mid] = {}
        for k in todo[mid]:
            hits = [p for p, w in seen[mid] if w == k]
            out[mid][k] = (min(hits), max(hits)) if hits else None
    return out


def scan_windows_adaptive(ctx, todo, coarse=8, fine=1, reach=96):
    """Coarse scan to find each window, then re-scan only the step-wide gap
    at both edges in fine steps. Edge error drops from ±coarse to ±fine
    for the cost of ~2*coarse/fine extra photos per character."""
    win = scan_windows(ctx, todo, step=coarse, reach=reach)
    pts, owner = {}, {}
    for mid, ws in win.items():
        pts[mid] = []
        for k, w in ws.items():
            if w is None:
                continue
            pts[mid] += list(range(w[0] - coarse + fine, w[0], fine))
            pts[mid] += list(range(w[1] + fine, w[1] + coarse, fine))
    edge_todo = {mid: [k for k, w in win[mid].items() if w] for mid in win}
    edge_todo = {mid: ks for mid, ks in edge_todo.items() if ks and pts[mid]}
    if not edge_todo:
        return win
    ctx.log(f"  fine edge scan ({fine}-step) on modules {sorted(edge_todo)}")
    fine_w = scan_windows(ctx, edge_todo, points={m: pts[m] for m in edge_todo})
    for mid, ws in fine_w.items():
        for k, fw in ws.items():
            w = win[mid][k]
            if not fw:
                continue
            # only accept fine hits that touch the coarse window (a glyph match
            # a whole flap away would be a misread, not an edge)
            lo = fw[0] if w[0] - coarse < fw[0] <= w[0] else w[0]
            hi = fw[1] if w[1] <= fw[1] < w[1] + coarse else w[1]
            win[mid][k] = (lo, hi)
    return win


def job_fix(ctx, ids, rounds=2, session=None, frac=(0.0, 1.0)):
    """Verify; for every wrong character scan its real window with the
    camera and store the window centre; verify again. Replaces the blind
    ±16 nudges of job_refine."""
    store = ctx.store
    session = session or store.new_session("fix")
    res = {}
    todo_ids = list(ids)
    for r in range(rounds + 1):
        f0 = frac[0] + (frac[1] - frac[0]) * r / (rounds + 1)
        f1 = frac[0] + (frac[1] - frac[0]) * (r + 0.5) / (rounds + 1)
        ver = job_verify(ctx, todo_ids, passes=1, frac=(f0, f1), session=session)
        for mid, v in ver.items():
            res[mid] = {"fails": v["fails"], "round": r}
            if v["fails"] == 0:
                store.update_module(mid, "verified after fix", last_verified=time.strftime("%Y-%m-%dT%H:%M:%S"))
        # blank flaps all look alike, so a window scan can't tell them apart
        bad = {mid: sorted(k for k in {f["idx"] for f in v["failed"]}
                           if not blank_flags(store.module(mid)["reel"])[k])
               for mid, v in ver.items() if v["fails"]}
        bad = {mid: ks for mid, ks in bad.items() if ks}
        if not bad or r == rounds:
            break
        ctx.log(f"Fix: scanning the real windows of {sum(map(len, bad.values()))} characters "
                f"on modules {sorted(bad)}")
        # Many wrong characters = the home is off or the module doesn't land
        # the same way twice; per-character scans would only write noise.
        for mid in [mid for mid, ks in bad.items() if len(ks) > 16]:
            ctx.log(f"  module {mid}: {len(bad[mid])} characters wrong — not a per-character problem "
                    "(home offset off, magnet not detected reliably, or sticky reel). "
                    "Nothing written; check its homing, then re-run Calibrate.")
            res[mid]["unstable"] = True
            del bad[mid]
        if not bad:
            break
        win = scan_windows_adaptive(ctx, bad)
        for mid, ws in win.items():
            m = store.module(mid)
            flap_w = m["total"] / NUM_FLAPS
            changed, missing, odd = [], [], []
            for k, w in ws.items():
                if w is None:
                    missing.append(label(k, m["reel"]))
                    continue
                c = int(round((w[0] + w[1]) / 2))
                old = m["map"].get(str(k))
                # a window wider than ~1.25 flaps means the reel stuck while
                # scanning (a clean window is ~1 flap); a move over one flap
                # means something else is off
                if w[1] - w[0] > 1.25 * flap_w or (old is not None and abs(c - old) > flap_w):
                    odd.append(f"{label(k, m['reel'])} (seen {w[0]}–{w[1]})")
                    continue
                if old != c:
                    m["map"][str(k)] = c
                    ctx.bus.write_map(mid, k, c)
                    changed.append(f"{label(k, m['reel'])} {old}→{c} (seen {w[0]}–{w[1]})")
            store.update_module(mid, "fix: window scan")
            if changed:
                ctx.log(f"  module {mid}: " + "; ".join(changed))
            if missing:
                ctx.log(f"  module {mid}: never saw {', '.join(missing)} near its stored position — "
                        "stuck flap or far-off calibration (re-run Calibrate)")
            if odd:
                ctx.log(f"  module {mid}: not written, implausible scan: {', '.join(odd)} — reel sticking?")
        todo_ids = sorted(bad)
    for mid, r in res.items():
        ctx.log(f"{'✓' if r['fails'] == 0 else '✗'} module {mid}: {r['fails']} wrong after fix")
    return res


def job_refine(ctx, ids, rounds=3, nudge=16, session=None, frac=(0.0, 1.0)):
    """Verify, then nudge every position that shows a neighbouring flap
    towards the right one (forward if it shows the previous flap, back if
    it shows the next), write it, and verify again."""
    store = ctx.store
    session = session or store.new_session("refine")
    res = {}
    todo = list(ids)
    last_fails, last_moves = {}, {}
    for r in range(rounds + 1):
        ctx.log(f"Refine: check {r + 1}/{rounds + 1} for modules {todo}")
        n0 = frac[0] + (frac[1] - frac[0]) * r / (rounds + 1)
        n1 = frac[0] + (frac[1] - frac[0]) * (r + 1) / (rounds + 1)
        ver = job_verify(ctx, todo, passes=1, frac=(n0, n1), session=session)
        for mid, v in ver.items():
            res[mid] = {"fails": v["fails"], "round": r}
            if v["fails"] == 0:
                store.update_module(mid, "verified after refine",
                                    last_verified=time.strftime("%Y-%m-%dT%H:%M:%S"))
        # a module that got worse is not off by a fixed amount: it lands
        # differently from home to home. Undo the nudges and stop on it.
        for mid, v in ver.items():
            if mid in last_fails and v["fails"] >= last_fails[mid]:
                m = store.module(mid)
                for idx, d in last_moves.get(mid, []):
                    m["map"][str(idx)] = (m["map"][str(idx)] - d) % m["total"]
                    ctx.bus.write_map(mid, idx, m["map"][str(idx)])
                store.update_module(mid, "refine reverted (unstable)")
                res[mid]["unstable"] = True
                ctx.log(f"  module {mid}: got worse ({last_fails[mid]} → {v['fails']} fails) — nudges undone. "
                        "It doesn't land consistently between homes: check its magnet / drum for slip.")
        todo = [mid for mid, v in ver.items() if v["fails"] and not res[mid].get("unstable")]
        last_fails = {mid: v["fails"] for mid, v in ver.items()}
        if not todo or r == rounds:
            break
        for mid in todo:
            m = store.module(mid)
            reel = m["reel"]
            moved = []
            last_moves[mid] = []
            for f in ver[mid]["failed"]:
                idx, saw = f["idx"], f["saw"]
                prev_l = label((idx - 1) % NUM_FLAPS, reel)
                next_l = label((idx + 1) % NUM_FLAPS, reel)
                if saw == prev_l:
                    d = nudge
                elif saw == next_l:
                    d = -nudge
                else:
                    continue
                if idx == 0:
                    continue  # index 0 is the home position; fix via offset, not map
                pos = (m["map"][str(idx)] + d) % m["total"]
                m["map"][str(idx)] = pos
                ctx.bus.write_map(mid, idx, pos)
                moved.append(f"{label(idx, reel)}{d:+d}")
                last_moves.setdefault(mid, []).append((idx, d))
            store.update_module(mid, "refine: " + " ".join(moved))
            ctx.log(f"  module {mid}: nudged {' '.join(moved) or 'nothing (unexpected glyphs)'}")
    return res
