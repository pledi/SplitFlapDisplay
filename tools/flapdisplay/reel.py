"""Reel appearance tables.

The vision code works in flap indices 0-63. A reel table says what is
physically printed at each index, which may differ from the firmware's
FLAP_CHARS string (that string is only the protocol mapping).
"""

# Firmware / frontend protocol string (index -> character code sent with '-').
FLAP_CHARS = " ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!@#$&()-+=;q:%'.,/?*roygbpw"
NUM_FLAPS = 64

# What is printed on the reel. None = blank flap.
# standard-v1: firmware order, '*' printed as a degree sign, 'q' printed as
# a double quote, the colour
# slots (r o y g b p w) left blank for now.
_STANDARD_V1 = [None if c == " " else c for c in FLAP_CHARS]
_STANDARD_V1[FLAP_CHARS.index("*")] = "°"
_STANDARD_V1[FLAP_CHARS.index("q")] = '"'
for _c in "roygbpw":
    _STANDARD_V1[FLAP_CHARS.index(_c)] = None

REELS = {
    "standard-v1": _STANDARD_V1,
}
DEFAULT_REEL = "standard-v1"


def appearance(reel=DEFAULT_REEL):
    """List of 64 entries: printed glyph string, or None for blank."""
    table = REELS[reel]
    assert len(table) == NUM_FLAPS
    return table


def blank_flags(reel=DEFAULT_REEL):
    return [g is None for g in appearance(reel)]


def label(idx, reel=DEFAULT_REEL):
    g = appearance(reel)[idx]
    return "␣" if g is None else g
