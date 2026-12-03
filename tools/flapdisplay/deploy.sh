#!/usr/bin/env bash
# Deploy the display app from this checkout to the Raspberry Pi over SSH.
#
#   tools/flapdisplay/deploy.sh                # code only, then restart
#   tools/flapdisplay/deploy.sh --config       # also copy calibration/display.json
#   tools/flapdisplay/deploy.sh --no-restart   # copy, don't restart
#
# Needs a `Host flappi` entry in ~/.ssh/config (key login, user pi) and
# passwordless sudo on the Pi. Override with FLAPPI_HOST / FLAPPI_DIR.
#
# display.json is copied only on the first deploy or with --config: after that
# the Pi's copy is the live one (the web page edits it). The Pi's old copy is
# kept as display.json.bak-<date> before it is replaced.
set -euo pipefail

HOST=${FLAPPI_HOST:-flappi}
DIR=${FLAPPI_DIR:-flapdisplay}            # relative to the Pi user's home
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
PUSH_CONFIG=0
RESTART=1
for a in "$@"; do
  case $a in
    --config) PUSH_CONFIG=1 ;;
    --no-restart) RESTART=0 ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done
cd "$ROOT"

echo "→ code to $HOST:~/$DIR"
ssh "$HOST" "mkdir -p '$DIR/tools' '$DIR/calibration'"
rsync -az --delete --exclude __pycache__ --exclude '*.pyc' --exclude deploy.sh \
  tools/__init__.py tools/flapdisplay "$HOST:$DIR/tools/"

if [ "$PUSH_CONFIG" = 0 ] && ! ssh "$HOST" "test -f '$DIR/calibration/display.json'"; then
  echo "  (no display.json on the Pi yet: copying it)"
  PUSH_CONFIG=1
fi
if [ "$PUSH_CONFIG" = 1 ]; then
  echo "→ calibration/display.json"
  ssh "$HOST" "sudo systemctl stop flapdisplay 2>/dev/null || true
    f='$DIR/calibration/display.json'; [ -f \"\$f\" ] && cp \"\$f\" \"\$f.bak-\$(date +%Y%m%d-%H%M%S)\" || true"
  rsync -a calibration/display.json "$HOST:$DIR/calibration/display.json"
fi

echo "→ venv, service"
ssh "$HOST" "bash -s" "$DIR" <<'EOF'
set -euo pipefail
cd "$HOME/$1"
REQ=tools/flapdisplay/requirements.txt
[ -x .venv/bin/python ] || python3 -m venv --system-site-packages .venv
if [ "$(sha256sum "$REQ" | cut -d' ' -f1)" != "$(cat .venv/.req-sha 2>/dev/null)" ]; then
  .venv/bin/pip install -q --disable-pip-version-check -r "$REQ"
  sha256sum "$REQ" | cut -d' ' -f1 > .venv/.req-sha
fi
UNIT=/etc/systemd/system/flapdisplay.service
if ! cmp -s tools/flapdisplay/flapdisplay.service "$UNIT"; then
  sudo install -m 644 tools/flapdisplay/flapdisplay.service "$UNIT"
  sudo systemctl daemon-reload
  sudo systemctl enable flapdisplay
fi
RULE=/etc/udev/rules.d/99-flapbus.rules
if [ -f tools/flapdisplay/99-flapbus.rules ] && ! cmp -s tools/flapdisplay/99-flapbus.rules "$RULE"; then
  sudo install -m 644 tools/flapdisplay/99-flapbus.rules "$RULE"
  sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=tty
fi
EOF

if [ "$RESTART" = 1 ]; then
  echo "→ restart"
  ssh "$HOST" "sudo systemctl restart flapdisplay; sleep 3; systemctl --no-pager -n 0 status flapdisplay | head -3; journalctl -u flapdisplay -n 8 --no-pager -o cat"
fi
echo "done: http://${HOST%%.*}.local:8080/display   logs: ssh $HOST journalctl -fu flapdisplay"
