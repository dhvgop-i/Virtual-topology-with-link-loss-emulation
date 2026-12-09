"""Model base class, spec validation and shared helpers (docs/CONTRACTS.md, section 5)."""
from __future__ import annotations

import bisect
import random
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, field_validator

# link_quality fields a model may govern, with their valid range (min, max); None = open.
FIELDS: dict[str, tuple[float, float | None]] = {
    "rate_mbit": (1e-3, None), "delay_ms": (0, None), "jitter_ms": (0, None), "buffer_ms": (1e-3, None),
    "loss_pct": (0, 100), "loss_corr_pct": (0, 100), "corrupt_pct": (0, 100),
    "reorder_pct": (0, 100), "duplicate_pct": (0, 100),
}


class Spec(BaseModel):
    """A model's spec fields (everything in the profile's `model:` except `name`)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


Hold = float | list[float]           # a number, or [min, max] drawn uniformly


def check_hold(v: Hold, what: str = "value") -> Hold:
    if isinstance(v, list):
        if len(v) != 2 or not 0 < v[0] <= v[1]:
            raise ValueError(f"{what}: a range must be [min, max] with 0 < min <= max")
    elif v <= 0:
        raise ValueError(f"{what}: must be > 0")
    return v


def sample(rng: random.Random, v: Hold) -> float:
    return rng.uniform(*v) if isinstance(v, list) else float(v)


def clamp_field(field: str, value: float) -> float:
    lo, hi = FIELDS[field]
    value = max(lo, value)
    return min(hi, value) if hi is not None else value


class FieldSpec(Spec):
    field: str

    @field_validator("field")
    @classmethod
    def _field(cls, v: str) -> str:
        if v not in FIELDS:
            raise ValueError(f"unknown field {v!r} (known: {', '.join(FIELDS)})")
        return v


class Model:
    """A link's parameters as a pure function of time since the event started.

    params_at(t) returns link_quality fields (absolute values) plus "link": "up"|"down".
    The same spec, seed and baseline always give the same output, whatever order the
    engine samples in. next_change(t) gives the next instant where the output jumps
    (None = continuous from here on), so short events are not missed between samples.
    """

    name: ClassVar[str]
    spec_class: ClassVar[type[Spec]]

    def __init__(self, spec: Spec, seed: int, baseline: dict):
        self.spec, self.seed, self.baseline = spec, seed, dict(baseline)
        self.duration: float | None = None

    def base(self, field: str) -> Any:
        """The baseline value of a field (None if the medium leaves it unset)."""
        return self.baseline.get(field)

    def params_at(self, t: float) -> dict:
        raise NotImplementedError

    def next_change(self, t: float) -> float | None:
        return None


class Timeline:
    """Sorted change times, for next_change() of piecewise-constant outputs."""

    def __init__(self, times: list[float] | None = None):
        self.times = sorted(times or [])

    def add(self, t: float) -> None:
        bisect.insort(self.times, t)

    def next_after(self, t: float) -> float | None:
        i = bisect.bisect_right(self.times, t)
        return self.times[i] if i < len(self.times) else None
