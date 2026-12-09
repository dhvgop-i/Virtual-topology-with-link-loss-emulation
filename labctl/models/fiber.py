"""Fiber model: fiber_degradation (a dirty or bent connector).

Formulas, parameter values and their sources: docs/MODELS.md, section 3.
"""
from __future__ import annotations

import math

from pydantic import Field, model_validator

from .base import Model, Spec

# 10GBASE-R (IEEE 802.3 clause 49) declares hi_ber at 16 bad sync headers in 125 us:
# 125 us = 19 531 66-bit blocks at 10.3125 GBd; a header is bad if either of its 2 bits
# flips (about 2 x BER), so 16 / 19 531 / 2 = about 4e-4.
LOS_BER = 4e-4
BER_OBJECTIVE = 1e-12            # IEEE 802.3 BER objective for 1000BASE-X / 10GBASE-R links


def q_from_ber(ber: float) -> float:
    """Inverse of BER = erfc(Q / sqrt 2) / 2 (bisection; Q in 0..20)."""
    lo, hi = 0.0, 20.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if math.erfc(mid / math.sqrt(2)) / 2 > ber:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def ber_from_q(q: float) -> float:
    return math.erfc(q / math.sqrt(2)) / 2


class FiberDegradationSpec(Spec):
    ber_from: float = Field(BER_OBJECTIVE, gt=0, lt=0.5)
    ber_to: float = Field(gt=0, lt=0.5)
    over_s: float = Field(gt=0)
    packet_bytes: int = Field(1518, ge=64, le=9216, description="Ethernet frame incl. header and FCS")
    los_ber: float = Field(LOS_BER, gt=0, lt=0.5)

    @model_validator(mode="after")
    def _order(self):
        if self.ber_to <= self.ber_from:
            raise ValueError("ber_to must be above ber_from (the link degrades)")
        return self


class FiberDegradation(Model):
    """A connector's extra loss grows steadily (linear in dB) -> received optical power falls ->
    the receiver's Q factor falls with it -> BER = erfc(Q/sqrt 2)/2 rises -> frames fail their
    FCS and are dropped -> past the loss-of-sync BER the link goes down. Holds at the end."""

    name = "fiber_degradation"
    spec_class = FiberDegradationSpec

    def __init__(self, spec, seed, baseline):
        super().__init__(spec, seed, baseline)
        self._q0, self._q1 = q_from_ber(spec.ber_from), q_from_ber(spec.ber_to)
        # Thermal-noise-limited receiver: Q is proportional to the received power, so a power
        # change linear in dB is a geometric change of Q.
        q_los = q_from_ber(spec.los_ber)
        if self._q1 <= q_los:
            frac = math.log(q_los / self._q0) / math.log(self._q1 / self._q0)
            self._t_los: float | None = frac * spec.over_s
        else:
            self._t_los = None

    def ber_at(self, t: float) -> float:
        frac = min(max(t / self.spec.over_s, 0.0), 1.0)
        return ber_from_q(self._q0 * (self._q1 / self._q0) ** frac)

    def params_at(self, t: float) -> dict:
        ber = self.ber_at(t)
        frame_error = 1 - (1 - ber) ** (8 * self.spec.packet_bytes)
        down = self._t_los is not None and t >= self._t_los
        return {"loss_pct": round(min(100.0, 100 * frame_error), 4), "link": "down" if down else "up"}

    def next_change(self, t: float) -> float | None:
        return self._t_los if self._t_los is not None and self._t_los > t else None
