"""Image processing for module cells: white glyphs on black flaps.

No machine learning: a cell is thresholded into a small binary signature.
Calibration only needs two judgements per cell, "did the image change?" and
"is it blank?". Which window is which flap index comes from the sequence
(the blank run on the reel), not from reading glyphs.
"""

from dataclasses import dataclass, asdict

import cv2
import numpy as np


@dataclass
class VisionParams:
    white_thresh: int = 128      # gray level counted as "white ink"
    blank_frac: float = 0.004    # white fraction below this = blank flap
    change_thresh: float = 0.12  # signature distance above this = different flap
    min_area_frac: float = 0.015 # floor for the distance denominator
    settle_thresh: float = 0.15  # frame-to-frame distance below this = still
    sig_w: int = 24
    sig_h: int = 32
    # dim light: glyphs come out grey (~100) and fall under white_thresh.
    # A crop whose brightest ink is below norm_below, with at least
    # norm_contrast between background and ink, is brightened so the ink
    # reaches norm_target. Bright crops and low-contrast crops (blank flaps,
    # glare on blanks reaches ~65) are left exactly as they are.
    norm_below: int = 150
    norm_contrast: int = 70
    norm_target: int = 200        # tuned on dim verify crops (2026-11-29)
    dim_match: float = 0.3        # verify: distance allowed for brightened crops (noisier)

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        known = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**known)


def is_dim_ink(gray, p: VisionParams):
    lo, hi = np.percentile(gray, (5, 99.5))
    return hi < p.norm_below and hi - lo >= p.norm_contrast


def normalize(gray, p: VisionParams):
    """Brighten a dim crop that shows ink (see VisionParams.norm_*)."""
    lo, hi = np.percentile(gray, (5, 99.5))
    if hi >= p.norm_below or hi - lo < p.norm_contrast:
        return gray
    g = (gray.astype(np.float32) - lo) * ((p.norm_target - lo) / (hi - lo)) + lo
    return np.clip(g, 0, 255).astype(np.uint8)


def binarize(gray, p: VisionParams):
    g = cv2.GaussianBlur(normalize(gray, p), (3, 3), 0)
    return g >= p.white_thresh


def signature(gray, p: VisionParams):
    """Small boolean image used for comparisons."""
    b = binarize(gray, p).astype(np.float32)
    small = cv2.resize(b, (p.sig_w, p.sig_h), interpolation=cv2.INTER_AREA)
    return small > 0.25


def white_frac(gray, p: VisionParams):
    return float(binarize(gray, p).mean())


def is_blank(gray, p: VisionParams):
    return white_frac(gray, p) < p.blank_frac


def sig_dist(a, b, p: VisionParams):
    """0 = identical, ~1 = completely different. Blank vs blank stays ~0."""
    xor = np.count_nonzero(a ^ b)
    union = np.count_nonzero(a | b)
    floor = p.min_area_frac * a.size
    return xor / max(union, floor, 1.0)


def _shift(b, dx, dy):
    out = np.zeros_like(b)
    h, w = b.shape
    out[max(0, dy):h + min(0, dy), max(0, dx):w + min(0, dx)] = \
        b[max(0, -dy):h + min(0, -dy), max(0, -dx):w + min(0, -dx)]
    return out


def match_dist(a, b, p: VisionParams, rx=5, ry=1):
    """sig_dist, but forgiving an offset: for "which glyph is this?" against
    reference crops taken at another time, where camera drift, a module
    sitting loose on the rail or a drum with axial play moves the glyph.
    Generous sideways (±rx cells ≈ ±10 px), strict vertically (±ry): ' and ,
    are the same shape at different heights. Not for change detection
    between consecutive frames."""
    return min(sig_dist(a, _shift(b, dx, dy), p) for dx in range(-rx, rx + 1) for dy in range(-ry, ry + 1))
