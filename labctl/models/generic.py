"""Generic generators for any link_quality field: ramp, step, sine, random_walk.

Their parameters are scenario choices (what the profile wants to show), not physical
constants, so they have no defaults that would need a source.
"""
from __future__ import annotations

import math
import random

from pydantic import Field, field_validator, model_validator

from .base import FieldSpec, Model, clamp_field


class RampSpec(FieldSpec):
    from_: float = Field(alias="from")
    to: float
    over_s: float = Field(gt=0)


class Ramp(Model):
    """Linear change from `from` to `to` over `over_s`, then holds `to`."""

    name = "ramp"
    spec_class = RampSpec

    def params_at(self, t: float) -> dict:
        s = self.spec
        frac = min(max(t / s.over_s, 0.0), 1.0)
        return {s.field: clamp_field(s.field, s.from_ + (s.to - s.from_) * frac), "link": "up"}


class StepSpec(FieldSpec):
    steps: list[tuple[float, float]] = Field(min_length=1)

    @field_validator("steps")
    @classmethod
    def _sorted(cls, v):
        times = [t for t, _ in v]
        if times != sorted(times) or times[0] < 0:
            raise ValueError("steps must be [[t_s, value], ...] with t_s >= 0 in increasing order")
        return v


class Step(Model):
    """Piecewise constant: the baseline value until the first step, then each step's value."""

    name = "step"
    spec_class = StepSpec

    def params_at(self, t: float) -> dict:
        f = self.spec.field
        value = self.base(f)
        for ts, v in self.spec.steps:
            if t >= ts:
                value = clamp_field(f, v)
        return {f: value, "link": "up"}

    def next_change(self, t: float) -> float | None:
        return next((ts for ts, _ in self.spec.steps if ts > t), None)


class SineSpec(FieldSpec):
    mean: float
    amplitude: float = Field(ge=0)
    period_s: float = Field(gt=0)


class Sine(Model):
    """mean + amplitude * sin(2 pi t / period), clamped to the field's valid range."""

    name = "sine"
    spec_class = SineSpec

    def params_at(self, t: float) -> dict:
        s = self.spec
        return {s.field: clamp_field(s.field, s.mean + s.amplitude * math.sin(2 * math.pi * t / s.period_s)),
                "link": "up"}


class RandomWalkSpec(FieldSpec):
    start: float
    step: float = Field(gt=0, description="largest change per move (uniform in [-step, step])")
    min: float
    max: float
    every_s: float = Field(gt=0)

    @model_validator(mode="after")
    def _bounds(self):
        if not self.min <= self.start <= self.max:
            raise ValueError("need min <= start <= max")
        return self


class RandomWalk(Model):
    """Every `every_s` the value moves by a uniform step, reflected back into [min, max]."""

    name = "random_walk"
    spec_class = RandomWalkSpec

    def __init__(self, spec, seed, baseline):
        super().__init__(spec, seed, baseline)
        self._rng = random.Random(seed)
        self._values = [spec.start]          # value during [k * every_s, (k + 1) * every_s)

    def value(self, k: int) -> float:
        s = self.spec
        while len(self._values) <= k:       # generated in order: independent of query order
            v = self._values[-1] + self._rng.uniform(-s.step, s.step)
            if v > s.max:
                v = 2 * s.max - v
            if v < s.min:
                v = 2 * s.min - v
            self._values.append(min(max(v, s.min), s.max))
        return self._values[k]

    def params_at(self, t: float) -> dict:
        f = self.spec.field
        return {f: clamp_field(f, self.value(max(0, int(t // self.spec.every_s)))), "link": "up"}

    def next_change(self, t: float) -> float | None:
        return (math.floor(max(t, 0) / self.spec.every_s) + 1) * self.spec.every_s
