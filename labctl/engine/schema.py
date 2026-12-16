"""Event profile schema.

A profile is checked in two steps:
1. `load_profile` / `Profile.model_validate`: the file on its own (fields, units, anchors,
   references between events, cycles);
2. `check_against_lab` (engine.validate): actions, targets, params and model specs against
   the topology. No deployed lab is needed for either.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Annotated, Literal, Union

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator

from .conditions import parse_condition
from .units import parse_duration, parse_rate

Duration = Annotated[float, BeforeValidator(parse_duration)]
Rate = Annotated[float, BeforeValidator(parse_rate)]

_ID = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"


class ProfileError(ValueError):
    """The profile file is invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- traffic ------------------------------------------------------------------------------------
class _TrafficBase(_Strict):
    id: str = Field(pattern=_ID)
    src: str
    dst: str
    # Traffic times count from the start of the baseline period, when traffic starts (not from
    # the profile's t = 0). Without `duration`, a flow runs until the end of the cooldown.
    start: Duration = 0.0
    duration: Duration | None = None

    @model_validator(mode="after")
    def _distinct_ends(self):
        if self.src == self.dst:
            raise ValueError(f"traffic {self.id}: src and dst are the same node")
        return self


class PingTraffic(_TrafficBase):
    type: Literal["ping"]
    interval: Duration = 0.01

    @model_validator(mode="after")
    def _interval(self):
        if self.interval < 0.002:
            raise ValueError(f"traffic {self.id}: ping interval below 2ms")
        return self


class UdpTraffic(_TrafficBase):
    type: Literal["iperf3-udp"]
    rate: Rate
    interval: Duration = 0.5          # iperf3 reporting interval (-i)
    length: int | None = Field(default=None, ge=64, le=1472)   # datagram payload; default 1460 at MTU 1500

    @model_validator(mode="after")
    def _rate(self):
        if self.rate <= 0:
            raise ValueError(f"traffic {self.id}: rate must be positive")
        if not 0.1 <= self.interval <= 10:
            raise ValueError(f"traffic {self.id}: interval must be between 100ms and 10s")
        return self


class TcpTraffic(_TrafficBase):
    type: Literal["iperf3-tcp"]
    streams: int = Field(default=1, ge=1, le=32)
    congestion: Literal["cubic", "bbr", "reno"] | None = None   # None = the kernel default (cubic)
    interval: Duration = 0.5

    @model_validator(mode="after")
    def _interval(self):
        if not 0.1 <= self.interval <= 10:
            raise ValueError(f"traffic {self.id}: interval must be between 100ms and 10s")
        return self


Traffic = Annotated[Union[PingTraffic, UdpTraffic, TcpTraffic], Field(discriminator="type")]


# --- events -------------------------------------------------------------------------------------
class Event(_Strict):
    id: str = Field(pattern=_ID)
    action: str
    target: str
    # Exactly one anchor: `at`; `after` (+ `delay`); or `when` (optionally gated by `after`).
    at: Duration | None = None
    after: str | None = None
    delay: Duration = 0.0
    when: str | None = None
    duration: Duration | None = None          # automatic revert; None = until the profile ends
    params: dict | None = None
    model: dict | None = None
    update: Duration = 1.0                    # model sampling period (plus every next_change())

    @model_validator(mode="after")
    def _anchor(self):
        if self.when is None:
            if (self.at is None) == (self.after is None):
                raise ValueError(f"event {self.id}: needs exactly one of `at`, `after` or `when`")
        elif self.at is not None:
            raise ValueError(f"event {self.id}: `when` cannot be combined with `at`")
        if self.delay and self.after is None:
            raise ValueError(f"event {self.id}: `delay` only goes with `after`")
        if self.delay and self.when is not None:
            raise ValueError(f"event {self.id}: `delay` cannot be combined with `when`")
        if self.params is not None and self.model is not None:
            raise ValueError(f"event {self.id}: give either `params` or `model`, not both")
        if self.model is not None:
            if self.action != "link_quality":
                raise ValueError(f"event {self.id}: a `model` event's action must be link_quality")
            if "name" not in self.model:
                raise ValueError(f"event {self.id}: `model` needs a `name`")
        if self.duration is not None and self.duration <= 0:
            raise ValueError(f"event {self.id}: duration must be positive")
        if self.update < 0.1:
            raise ValueError(f"event {self.id}: update must be at least 100ms")
        if self.when is not None:
            try:
                parse_condition(self.when)
            except ValueError as err:
                raise ValueError(f"event {self.id}: when: {err}") from None
        return self

    @property
    def anchor(self) -> str:
        return "when" if self.when is not None else ("at" if self.at is not None else "after")


# --- profile ------------------------------------------------------------------------------------
class Profile(_Strict):
    name: str = Field(pattern=_ID)
    description: str = ""
    seed: int = 0
    ospf_profile: str | None = None
    duration: Duration
    baseline: Duration = 30.0
    cooldown: Duration = 30.0
    bandwidth_notification: bool = False
    medium_overrides: dict[str, str] = Field(default_factory=dict)
    control_priority: bool | None = None      # None = lab/topology.yaml's setting
    traffic: list[Traffic] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)

    @model_validator(mode="after")
    def _references(self):
        if self.duration <= 0:
            raise ValueError("duration must be positive")
        for kind, ids in (("event", [e.id for e in self.events]), ("traffic", [t.id for t in self.traffic])):
            dup = sorted({i for i in ids if ids.count(i) > 1})
            if dup:
                raise ValueError(f"duplicate {kind} id(s): {', '.join(dup)}")
        by_id = {e.id: e for e in self.events}
        for e in self.events:
            if e.after is not None and e.after not in by_id:
                raise ValueError(f"event {e.id}: `after: {e.after}` is not an event of this profile")
            if e.after == e.id:
                raise ValueError(f"event {e.id}: `after` refers to itself")
            if e.at is not None and e.at >= self.duration:
                raise ValueError(f"event {e.id}: at {e.at:g}s is not before the profile's end "
                                 f"({self.duration:g}s)")
        for e in self.events:                       # cycles in `after`
            seen, cur = [e.id], e
            while cur.after is not None:
                if cur.after in seen:
                    raise ValueError(f"events form a cycle through `after`: {' -> '.join(seen + [cur.after])}")
                seen.append(cur.after)
                cur = by_id[cur.after]
        total = self.baseline + self.duration + self.cooldown
        for t in self.traffic:
            if t.start >= total:
                raise ValueError(f"traffic {t.id}: starts after the run ends ({total:g}s)")
        return self

    # --- derived timing (seconds; traffic clock starts at the baseline) -------------------------
    @property
    def total_s(self) -> float:
        """Traffic time from the start of the baseline to the end of the cooldown."""
        return self.baseline + self.duration + self.cooldown

    def flow_window(self, t: PingTraffic | UdpTraffic | TcpTraffic) -> tuple[float, float]:
        """(start, length) of a flow in seconds after traffic start, clipped to the run."""
        length = t.duration if t.duration is not None else self.total_s - t.start
        return t.start, max(0.0, min(length, self.total_s - t.start))

    def event_seed(self, event_id: str) -> int:
        """A per-event seed derived from the profile seed (same profile -> same randomness)."""
        digest = hashlib.sha256(f"{self.seed}:{event_id}".encode()).digest()
        return int.from_bytes(digest[:4], "big")


def load_profile(path: str | Path) -> Profile:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise ProfileError(f"{path}: {e}") from None
    if not isinstance(data, dict):
        raise ProfileError(f"{path}: not a YAML mapping")
    try:
        return Profile.model_validate(data)
    except ValidationError as e:
        raise ProfileError(f"{path}:\n{_format_errors(e)}") from None


def _format_errors(e: ValidationError) -> str:
    lines = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err["loc"] if not re.fullmatch(r"(ping|iperf3-udp|iperf3-tcp)", str(p)))
        msg = err["msg"].removeprefix("Value error, ")
        lines.append(f"  {loc}: {msg}" if loc else f"  {msg}")
    return "\n".join(lines)
