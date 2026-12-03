"""Run the display on its own (Raspberry Pi), without the camera tools.

    python -m tools.flapdisplay serve --port /dev/ttyUSB0 --host 0.0.0.0
    python -m tools.flapdisplay serve --sim                 # no hardware

On the Mac use `python -m tools.flapcal serve` instead: it runs the same
display (Apps tab) next to calibration, on the one serial port.
"""

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main():
    ap = argparse.ArgumentParser(prog="flapdisplay")
    ap.add_argument("cmd", choices=["serve"])
    ap.add_argument("--port", default="/dev/ttyUSB0", help="RS-485 serial port")
    ap.add_argument("--baud", type=int, default=9600)
    ap.add_argument("--config", default=os.path.join(ROOT, "calibration"),
                    help="folder for display.json (created if missing)")
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to reach the page from other devices")
    ap.add_argument("--http", type=int, default=8080)
    ap.add_argument("--sim", action="store_true", help="simulated modules instead of a serial port")
    args = ap.parse_args()

    from flask import Flask, redirect

    from .config import ConfigStore
    from .engine import Engine
    from .server import create_blueprint

    config_dir = os.path.join(args.config, "sim") if args.sim else args.config
    config = ConfigStore(config_dir)
    if args.sim:
        from .sim import SimBus, SimWorld
        bus = SimBus(SimWorld([m for row in config.rows for m in row]))
    else:
        from .bus import Bus
        try:
            bus = Bus(args.port, args.baud)
        except Exception as e:  # pyserial raises SerialException
            sys.exit(f"cannot open {args.port}: {e}\n(on the Pi: is the user in the 'dialout' group?)")

    engine = Engine(bus, config, log=lambda m: print(m, flush=True))
    app = Flask(__name__)
    app.register_blueprint(create_blueprint(engine))
    app.add_url_rule("/", "root", lambda: redirect("/display"))
    print(f"Split-flap display → http://{args.host}:{args.http}/display", flush=True)
    app.run(host=args.host, port=args.http, threaded=True, debug=False)


if __name__ == "__main__":
    main()
