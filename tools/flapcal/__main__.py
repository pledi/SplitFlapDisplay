"""Entry point.

    .venv/bin/python -m tools.flapcal serve            # real bus + webcam
    .venv/bin/python -m tools.flapcal serve --sim      # simulated row, no hardware
    .venv/bin/python -m tools.flapcal calibrate --ids 0-11   # headless
"""

import argparse

from .store import Store


def build(args, store):
    if args.sim:
        from .camera import Geometry
        from .sim import SimWorld, SimBus, SimCamera, sim_quad
        g = Geometry.from_dict(store.rig["geometry"])
        world = SimWorld(g.ids, seed=args.seed, receive_only=tuple(store.rig.get("receive_only", [])))
        for n, r in enumerate(g.rows):
            r["quad"] = sim_quad(len(r["ids"]), n)
        store.rig["geometry"] = g.to_dict()
        store.rig["timing"].update(ms_per_step=0.0, still_s=0.05)
        return SimBus(world), SimCamera(world, rows=[r["ids"] for r in g.rows])
    from .bus import Bus
    from .camera import Camera
    bus = Bus(args.port or store.rig["port"], gap_s=store.rig["timing"].get("gap_s", 0.03))
    cam = Camera(store.rig["camera_index"] if args.camera is None else args.camera)
    return bus, cam


def main():
    ap = argparse.ArgumentParser(prog="flapcal")
    ap.add_argument("cmd", choices=["serve", "calibrate"])
    ap.add_argument("--sim", action="store_true", help="simulated modules + camera")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--port", help="serial port (default from calibration/rig.json)")
    ap.add_argument("--camera", type=int, help="camera index (default from rig.json)")
    ap.add_argument("--http", type=int, default=5050)
    ap.add_argument("--ids", help="modules for headless calibrate, e.g. 0-11")
    args = ap.parse_args()

    import os
    from .store import ROOT
    store = Store(os.path.join(ROOT, "sim") if args.sim else ROOT)
    bus, cam = build(args, store)

    if args.cmd == "serve":
        from .web import create_app
        app = create_app(bus, cam, store)
        print(f"Flap calibration UI → http://localhost:{args.http}")
        app.run(host="127.0.0.1", port=args.http, threaded=True, debug=False)
    else:
        from .calibrate import Ctx, job_calibrate
        from .web import parse_ids
        from .camera import Geometry
        ids = parse_ids(args.ids, Geometry.from_dict(store.rig["geometry"]).ids)
        job_calibrate(Ctx(bus, cam, store), ids)


if __name__ == "__main__":
    main()
