"""Physical link models (formulas and sources: docs/MODELS.md).

    from labctl.models import build_model, cost_for_rate, MODELS
    m = build_model({"name": "rain_fade", "frequency_ghz": 23, ...}, seed=42, baseline=lab.baseline("r1-r3"))
    m.duration          # seconds, or None = until the profile ends
    m.params_at(t)      # {"rate_mbit": ..., "loss_pct": ..., "link": "up"}
    m.next_change(t)    # next instant the output jumps, or None
    notified_cost(130.6, 20, 400)   # 61: OSPF cost under bandwidth notification
"""
from __future__ import annotations

from pydantic import ValidationError

from .base import Model
from .cellular import CellLoad
from .fiber import FiberDegradation
from .generic import Ramp, RandomWalk, Sine, Step
from .microwave import RainFade
from .wifi import Handover, Interference, WifiDistance

MODELS: dict[str, type[Model]] = {m.name: m for m in (
    Ramp, Step, Sine, RandomWalk, WifiDistance, Interference, Handover, RainFade, FiberDegradation, CellLoad)}

# OSPF reference bandwidth for bandwidth notification: cost = reference / rate.
# 10 Gbit/s gives the 1 Gbit/s fiber its configured cost 10.
REFERENCE_MBIT = 10_000


def build_model(spec: dict, seed: int = 0, baseline: dict | None = None) -> Model:
    """Build a model from a profile's `model:` mapping. Raises ValueError for an unknown
    name or bad fields (so `labctl validate` can call it without a lab)."""
    if not isinstance(spec, dict) or "name" not in spec:
        raise ValueError("model spec must be a mapping with a 'name'")
    name = spec["name"]
    cls = MODELS.get(name)
    if cls is None:
        raise ValueError(f"unknown model {name!r} (known: {', '.join(MODELS)})")
    fields = {k: v for k, v in spec.items() if k != "name"}
    try:
        parsed = cls.spec_class.model_validate(fields)
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(map(str, err['loc'])) or 'spec'}: {err['msg']}" for err in e.errors())
        raise ValueError(f"model {name}: {msgs}") from None
    return cls(parsed, seed, baseline or {})


def cost_for_rate(rate_mbit: float, reference_mbit: float = REFERENCE_MBIT) -> int:
    """OSPF cost for a link's current capacity (bandwidth notification), clamped to 1-65535."""
    if rate_mbit <= 0:
        return 65535
    return max(1, min(65535, round(reference_mbit / rate_mbit)))


def notified_cost(rate_mbit: float, configured_cost: int, baseline_rate_mbit: float | None) -> int:
    """OSPF cost under bandwidth notification: the link's configured cost scaled by the capacity
    it lost (configured x baseline rate / rate), so a link at its full rate keeps the cost the
    topology gives it. Without a baseline rate, cost_for_rate(). Clamped to 1-65535."""
    if not baseline_rate_mbit:
        return cost_for_rate(rate_mbit)
    if rate_mbit <= 0:
        return 65535
    return max(1, min(65535, round(configured_cost * baseline_rate_mbit / rate_mbit)))


__all__ = ["MODELS", "REFERENCE_MBIT", "Model", "build_model", "cost_for_rate", "notified_cost"]
