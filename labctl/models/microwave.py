"""Microwave model: rain_fade (ITU-R P.838-3, ITU-R P.530-19, ETSI EN 302 217-2-2).

Formulas, parameter values and their sources: docs/MODELS.md, section 3.
"""
from __future__ import annotations

import bisect
import math
from typing import Literal

from pydantic import Field

from .base import Model, Spec, Timeline

# ITU-R P.838-3, Tables 1-4: log10 k = sum a_j exp(-((log10 f - b_j)/c_j)^2) + m log10 f + c,
# alpha = the same form. (terms (a_j, b_j, c_j), m, c)
P838 = {
    "kH": ([(-5.33980, -0.10008, 1.13098), (-0.35351, 1.26970, 0.45400),
            (-0.23789, 0.86036, 0.15354), (-0.94158, 0.64552, 0.16817)], -0.18961, 0.71147),
    "kV": ([(-3.80595, 0.56934, 0.81061), (-3.44965, -0.22911, 0.51059),
            (-0.39902, 0.73042, 0.11899), (0.50167, 1.07319, 0.27195)], -0.16398, 0.63297),
    "aH": ([(-0.14318, 1.82442, -0.55187), (0.29591, 0.77564, 0.19822), (0.32177, 0.63773, 0.13164),
            (-5.37610, -0.96230, 1.47828), (16.1721, -3.29980, 3.43990)], 0.67849, -1.95537),
    "aV": ([(-0.07771, 2.33840, -0.76284), (0.56727, 0.95545, 0.54039), (-0.20238, 1.14520, 0.26809),
            (-48.2991, 0.791669, 0.116226), (48.5833, 0.791459, 0.116479)], -0.053739, 0.83433),
}
TILT_DEG = {"h": 0.0, "v": 90.0, "circular": 45.0}

# ETSI EN 302 217-2-2 V2.2.1, 23 GHz band, 56 MHz channel: spectral efficiency class
# (Table 0: typical modulation), minimum payload (Mbit/s) and RSL upper bound for BER <= 1e-6
# (dBm). Classes 2 and 3 from Table E.8a, the rest from Table E.8b.
ACM_CLASSES = (  # (class, modulation, capacity_mbit, rsl_dbm), lowest first
    ("2", "4QAM", 64, -77.0), ("3", "8PSK", 96, -72.0), ("4L", "16QAM", 128, -70.0),
    ("4H", "32QAM", 196, -67.0), ("5L", "64QAM", 235, -64.0), ("5H", "128QAM", 274, -61.0),
    ("6L", "256QAM", 313, -58.0), ("6H", "512QAM", 352, -55.0), ("7", "1024QAM", 392, -51.5),
)
# Same standard, Table A.6 note 1: the RSL for BER 1e-3 is 4 dB below the one for 1e-6,
# "may be used for deriving a typical RSL versus BER curve" -> 0.75 decades of BER per dB.
BER_DECADES_PER_DB = 3 / 4
LINK_DOWN_BER = 1e-3
PACKET_BYTES = 1500
SCAN_STEP_S = 0.01


def specific_attenuation(f_ghz: float, rain_mm_h: float, polarization: str = "h",
                         elevation_deg: float = 0.0) -> tuple[float, float, float]:
    """ITU-R P.838-3: gamma_R = k R^alpha (dB/km). Returns (gamma_R, k, alpha)."""
    x = math.log10(f_ghz)

    def fit(key: str) -> float:
        terms, m, c = P838[key]
        return sum(a * math.exp(-((x - b) / cc) ** 2) for a, b, cc in terms) + m * x + c

    kh, kv, ah, av = 10 ** fit("kH"), 10 ** fit("kV"), fit("aH"), fit("aV")
    q = math.cos(math.radians(elevation_deg)) ** 2 * math.cos(2 * math.radians(TILT_DEG[polarization]))
    k = (kh + kv + (kh - kv) * q) / 2
    alpha = (kh * ah + kv * av + (kh * ah - kv * av) * q) / (2 * k)
    return k * rain_mm_h ** alpha, k, alpha


def distance_factor(d_km: float, rain_mm_h: float, f_ghz: float, alpha: float) -> float:
    """ITU-R P.530-19 eq. (32), with its limits f >= 6 GHz, d <= 30 km, R >= 3 mm/h."""
    d, r, f = min(d_km, 30.0), max(rain_mm_h, 3.0), max(f_ghz, 6.0)
    return 1 / (0.477 * d ** 0.633 * r ** (0.073 * alpha) * f ** 0.123 - 10.579 * (1 - math.exp(-0.024 * d)))


def rain_attenuation_db(f_ghz: float, d_km: float, rain_mm_h: float, polarization: str = "h") -> float:
    """Path attenuation gamma_R * d * r (P.530-19 eq. 33, applied to the current rain rate)."""
    if rain_mm_h <= 0:
        return 0.0
    gamma, _, alpha = specific_attenuation(f_ghz, rain_mm_h, polarization)
    return gamma * d_km * distance_factor(d_km, rain_mm_h, f_ghz, alpha)


def ber_below(margin_db: float) -> float:
    """BER at `margin_db` above (positive) or below (negative) a class's 1e-6 threshold."""
    return min(0.5, 1e-6 * 10 ** (-BER_DECADES_PER_DB * margin_db))


class RainFadeSpec(Spec):
    frequency_ghz: float = Field(ge=1, le=1000)
    length_km: float = Field(gt=0, le=60)
    peak_mm_h: float = Field(gt=0)
    build_s: float = Field(gt=0)
    hold_s: float = Field(ge=0)
    decay_s: float = Field(gt=0)
    polarization: Literal["h", "v", "circular"] = "h"
    design_mm_h: float = Field(32.0, gt=0, description="R_0.01 the link was planned for")
    margin_db: float | None = Field(None, gt=0, description="clear-sky margin over the lowest class")
    hysteresis_db: float = Field(0.0, ge=0, description="extra margin needed to shift up again")


class RainFade(Model):
    """A storm crosses a microwave hop: rain rate builds, holds and decays; attenuation per
    P.838/P.530 eats the fade margin; adaptive modulation steps capacity down class by class;
    below the lowest class bit errors climb and at BER 1e-3 the link drops; it all comes back
    as the rain passes."""

    name = "rain_fade"
    spec_class = RainFadeSpec

    def __init__(self, spec, seed, baseline):
        super().__init__(spec, seed, baseline)
        if not baseline.get("rate_mbit"):
            raise ValueError("rain_fade needs a medium with a rate (e.g. microwave)")
        self.duration = spec.build_s + spec.hold_s + spec.decay_s
        lowest, top = ACM_CLASSES[0][3], ACM_CLASSES[-1][3]
        # Default design: top modulation in clear sky, and the lowest class survives the
        # design rain rate (the link stays up 99.99 % of the year in that climate).
        design_fade = rain_attenuation_db(spec.frequency_ghz, spec.length_km, spec.design_mm_h, spec.polarization)
        self.margin_db = spec.margin_db if spec.margin_db is not None else max(design_fade, top - lowest)
        self.clear_rsl = lowest + self.margin_db
        self._scan()

    def rain_at(self, t: float) -> float:
        s = self.spec
        if t <= 0 or t >= self.duration:
            return 0.0
        if t < s.build_s:
            return s.peak_mm_h * (1 - math.cos(math.pi * t / s.build_s)) / 2
        if t < s.build_s + s.hold_s:
            return s.peak_mm_h
        u = (t - s.build_s - s.hold_s) / s.decay_s
        return s.peak_mm_h * (1 + math.cos(math.pi * u)) / 2

    def rsl_at(self, t: float) -> float:
        s = self.spec
        return self.clear_rsl - rain_attenuation_db(s.frequency_ghz, s.length_km, self.rain_at(t), s.polarization)

    def _scan(self) -> None:
        """Walk the storm once at 10 ms steps: the active class with up-shift hysteresis, and
        link down while the BER of the lowest class is at or above 1e-3."""
        h = self.spec.hysteresis_db
        top = len(ACM_CLASSES) - 1
        cls = max((i for i, c in enumerate(ACM_CLASSES) if c[3] <= self.clear_rsl), default=0)
        down = False
        self._times, self._cls, self._down = [0.0], [cls], [down]
        changes = []
        t = 0.0
        while t <= self.duration + SCAN_STEP_S:
            rsl = self.rsl_at(t)
            new = cls
            while new > 0 and rsl < ACM_CLASSES[new][3]:
                new -= 1                                       # shift down at once
            # Shift up with hysteresis, but never ask for more than the clear-sky level:
            # without rain the modem always gets back to its clear-sky class.
            while new < top and rsl >= min(ACM_CLASSES[new + 1][3] + h, self.clear_rsl):
                new += 1
            low_ber = ber_below(rsl - ACM_CLASSES[0][3])
            new_down = low_ber >= LINK_DOWN_BER if not down else low_ber > 1e-6 * 10 ** (-BER_DECADES_PER_DB * h)
            if (new, new_down) != (cls, down):
                cls, down = new, new_down
                self._times.append(round(t, 6))
                self._cls.append(cls)
                self._down.append(down)
                changes.append(round(t, 6))
            t = round(t + SCAN_STEP_S, 6)
        self._timeline = Timeline(changes)

    def state_at(self, t: float) -> tuple[int, bool]:
        i = bisect.bisect_right(self._times, t) - 1
        return self._cls[i], self._down[i]

    def params_at(self, t: float) -> dict:
        cls, down = self.state_at(t)
        capacity = ACM_CLASSES[cls][2]
        # Adaptive modulation switches down before errors show ("errorless" switching), so
        # loss appears only in the lowest class, when there is nothing left to switch to.
        if cls == 0:
            ber = ber_below(self.rsl_at(t) - ACM_CLASSES[0][3])
            per = 1 - (1 - ber) ** (8 * PACKET_BYTES)
        else:
            per = 0.0
        rate = self.base("rate_mbit") * capacity / ACM_CLASSES[-1][2]
        return {"rate_mbit": round(rate, 3), "loss_pct": round(100 * per, 4),
                "link": "down" if down else "up"}

    def next_change(self, t: float) -> float | None:
        return self._timeline.next_after(t)
