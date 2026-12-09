"""Cellular model: cell_load (LTE cell load changing over time).

Formulas, parameter values and their sources: docs/MODELS.md, section 3.
"""
from __future__ import annotations

import math
import random

from pydantic import Field, model_validator

from .base import Model, Spec

# Huang et al., SIGCOMM 2013, Table 1 (commercial LTE, Oct 2012): TCP downlink throughput
# 5th / 95th percentile 0.569 / 24.229 Mbit/s; TCP handshake RTT 5th / 50th percentile 30 / 70 ms
# (one way = half). The RTT tail (95th: 467 ms) is queueing, which the netem queue of the
# lte medium produces by itself when the link is loaded.
RATE_MIN, RATE_MAX = 0.569, 24.229
DELAY_MIN_MS, DELAY_MAX_MS = 15.0, 35.0


class CellLoadSpec(Spec):
    rate_min: float = Field(RATE_MIN, gt=0)
    rate_max: float = Field(RATE_MAX, gt=0)
    delay_min_ms: float = Field(DELAY_MIN_MS, ge=0)
    delay_max_ms: float = Field(DELAY_MAX_MS, ge=0)
    every_s: float = Field(1.0, gt=0)
    step: float = Field(0.1, gt=0, le=1, description="largest load change per step (fraction of the range)")
    start_load: float = Field(0.5, ge=0, le=1)

    @model_validator(mode="after")
    def _ranges(self):
        if self.rate_min > self.rate_max or self.delay_min_ms > self.delay_max_ms:
            raise ValueError("need rate_min <= rate_max and delay_min_ms <= delay_max_ms")
        return self


class CellLoad(Model):
    """The cell's load (0 = idle, 1 = full) wanders as a bounded random walk; more load means
    a smaller share of the cell's capacity and longer scheduling delay."""

    name = "cell_load"
    spec_class = CellLoadSpec

    def __init__(self, spec, seed, baseline):
        super().__init__(spec, seed, baseline)
        self._rng = random.Random(seed)
        self._load = [spec.start_load]

    def load(self, k: int) -> float:
        while len(self._load) <= k:
            v = self._load[-1] + self._rng.uniform(-self.spec.step, self.spec.step)
            v = -v if v < 0 else (2 - v if v > 1 else v)        # reflect into [0, 1]
            self._load.append(min(max(v, 0.0), 1.0))
        return self._load[k]

    def params_at(self, t: float) -> dict:
        s = self.spec
        load = self.load(max(0, int(t // s.every_s)))
        return {"rate_mbit": round(s.rate_max - (s.rate_max - s.rate_min) * load, 3),
                "delay_ms": round(s.delay_min_ms + (s.delay_max_ms - s.delay_min_ms) * load, 3),
                "link": "up"}

    def next_change(self, t: float) -> float | None:
        return (math.floor(max(t, 0) / self.spec.every_s) + 1) * self.spec.every_s
