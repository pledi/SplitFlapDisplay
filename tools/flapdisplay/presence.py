"""Is anyone in the room? When nobody has been there for a while, the
display stops changing (or blanks once): no noise and no wear for nobody.

Sources (settings.presence.source):
  gpio — a mmWave sensor's OUT pin on a Raspberry Pi GPIO, e.g. HLK-LD2410:
         OUT is 3.3 V push-pull, high while it senses someone. Wire
         OUT → GPIO pin (BCM number), GND → GND, VCC → 5 V. Needs gpiozero
         (pip install gpiozero lgpio).
  http — something else reports it: POST /api/display/presence
         {"present": true|false} (Home Assistant, ESPHome, a script).

No reading yet, or the GPIO can't be opened → counts as present, so a
broken sensor never leaves the display frozen.
"""


class Presence:
    def __init__(self, settings, clock, log):
        self.settings = settings     # callable → the settings dict
        self.clock = clock
        self.log = log
        self.raw = None              # last reading: True / False / None (none yet)
        self.last_seen = clock()     # last time someone was there
        self.note = ""               # problem with the source, for the page
        self._dev = None
        self._dev_pin = None
        self._src = None             # source the reading came from

    def cfg(self):
        return self.settings().get("presence", {})

    def _sync(self, p):
        src = p.get("source") if p.get("enabled") else None
        if src != self._src:          # switched on/off or to another sensor: old reading is void
            self._src, self.raw, self.last_seen, self.note = src, None, self.clock(), ""
            self._close()

    def report(self, present):
        """A new reading (from the API or the GPIO pin)."""
        self._sync(self.cfg())
        now = self.clock()
        if present or self.raw:      # still there, or just left: count the away time from now
            self.last_seen = now
        self.raw = bool(present)

    def _poll_gpio(self, pin):
        if self._dev_pin != pin:
            self._close()
            self._dev_pin = pin
            try:
                from gpiozero import DigitalInputDevice
                self._dev = DigitalInputDevice(pin, pull_up=False)
                self.note = ""
                self.log(f"presence: reading GPIO {pin}")
            except Exception as e:   # not a Pi, gpiozero missing, pin busy
                self._dev = None
                self.note = f"GPIO {pin} not available: {e}"
                self.log("presence: " + self.note)
        if self._dev is not None:
            self.report(bool(self._dev.value))

    def _close(self):
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
        self._dev, self._dev_pin = None, None

    def present(self):
        """True unless presence is enabled and the room has been empty
        for longer than away_min."""
        p = self.cfg()
        self._sync(p)
        if not p.get("enabled"):
            return True
        if p.get("source") == "gpio":
            self._poll_gpio(int(p.get("pin", 17)))
            if self._dev is None:
                return True
        if self.raw is None or self.raw:
            return True
        return self.clock() - self.last_seen < 60 * float(p.get("away_min", 5))

    def state(self):
        p = self.cfg()
        return {"enabled": bool(p.get("enabled")), "raw": self.raw, "present": self.present(),
                "empty_s": None if self.raw is None or self.raw else int(self.clock() - self.last_seen),
                "note": self.note}
