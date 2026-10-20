"""Fault actions: parameter validation and the commands that apply/revert them.

Each action turns (target, params) into a Plan: lists of commands to apply,
update and revert. The injector executes plans, logs them and handles rollback.
See docs/CONTRACTS.md, section 4.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..topology import Lab, Link


class FaultError(RuntimeError):
    """Invalid fault request, or a fault failed to apply/revert."""


@dataclass(frozen=True)
class Cmd:
    """One command run inside a node's container."""

    node: str
    argv: tuple[str, ...]
    ignore_errors: tuple[str, ...] = ()   # stderr substrings that still count as success

    def render(self, lab: Lab) -> str:
        return " ".join(("docker", "exec", lab.container(self.node), *self.argv))


@dataclass
class Plan:
    target: str                      # canonical target name for logs
    params: dict                     # effective (validated, defaults filled) params
    lock: tuple[str, str]            # (target, mechanism): at most one active handle each
    apply: list[Cmd] = field(default_factory=list)
    revert: list[Cmd] = field(default_factory=list)   # revert[i] undoes apply[i] (used for rollback)


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


Direction = Literal["both", "a2b", "b2a"]


class GilbertElliott(_Params):
    """Two-state burst-loss model (netem 'loss gemodel')."""

    p_pct: float = Field(ge=0, le=100, description="P(good -> bad) per packet, %")
    r_pct: float = Field(ge=0, le=100, description="P(bad -> good) per packet, %")
    bad_loss_pct: float = Field(100, ge=0, le=100, description="loss probability in the bad state, %")
    good_loss_pct: float = Field(0, ge=0, le=100, description="loss probability in the good state, %")


class LinkQualityParams(_Params):
    delay_ms: float = Field(0, ge=0)
    jitter_ms: float = Field(0, ge=0)
    loss_pct: float = Field(0, ge=0, le=100)
    loss_corr_pct: float = Field(0, ge=0, le=100)
    ge: GilbertElliott | None = None
    rate_mbit: float | None = Field(None, gt=0)
    corrupt_pct: float = Field(0, ge=0, le=100)
    reorder_pct: float = Field(0, ge=0, le=100)
    duplicate_pct: float = Field(0, ge=0, le=100)
    direction: Direction = "both"

    @model_validator(mode="after")
    def _check(self) -> LinkQualityParams:
        if self.ge is not None and self.loss_pct:
            raise ValueError("use either loss_pct or ge, not both")
        if self.reorder_pct and not self.delay_ms:
            raise ValueError("reorder_pct needs delay_ms > 0 (netem reorders by skipping the delay)")
        if self.jitter_ms and not self.delay_ms:
            raise ValueError("jitter_ms needs delay_ms > 0")
        return self

    def netem_args(self) -> list[str]:
        args: list[str] = []
        if self.delay_ms:
            args += ["delay", f"{self.delay_ms:g}ms"]
            if self.jitter_ms:
                args += [f"{self.jitter_ms:g}ms"]
        if self.ge is not None:
            g = self.ge
            args += ["loss", "gemodel", f"{g.p_pct:g}%", f"{g.r_pct:g}%",
                     f"{g.bad_loss_pct:g}%", f"{g.good_loss_pct:g}%"]
        elif self.loss_pct:
            args += ["loss", f"{self.loss_pct:g}%"]
            if self.loss_corr_pct:
                args += [f"{self.loss_corr_pct:g}%"]
        if self.rate_mbit:
            args += ["rate", f"{self.rate_mbit:g}mbit"]
        if self.corrupt_pct:
            args += ["corrupt", f"{self.corrupt_pct:g}%"]
        if self.reorder_pct:
            args += ["reorder", f"{self.reorder_pct:g}%"]
        if self.duplicate_pct:
            args += ["duplicate", f"{self.duplicate_pct:g}%"]
        return args


class LinkDownParams(_Params):
    pass


class LinkSilentParams(_Params):
    direction: Direction = "both"


# --- helpers -------------------------------------------------------------------
def _validate(model: type[_Params], params: dict | None) -> _Params:
    try:
        return model.model_validate(params or {})
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(map(str, err['loc'])) or 'params'}: {err['msg']}" for err in e.errors())
        raise FaultError(f"invalid params: {msgs}") from None


def _link(lab: Lab, target: str) -> Link:
    try:
        return lab.resolve_link(target)
    except (KeyError, ValueError) as e:
        raise FaultError(str(e).strip("'\"")) from None


def _ends(link: Link, direction: str) -> list:
    """Endpoints whose egress carries the given direction (netem shapes egress only)."""
    return {"both": [link.a, link.b], "a2b": [link.a], "b2a": [link.b]}[direction]


_NO_QDISC = ("No such file or directory", "Cannot delete qdisc with handle of zero")


def _netem(ep, args: list[str], verb: str = "replace") -> Cmd:
    return Cmd(ep.node, ("tc", "qdisc", verb, "dev", ep.iface, "root", "netem", *args))


def _netem_del(ep) -> Cmd:
    return Cmd(ep.node, ("tc", "qdisc", "del", "dev", ep.iface, "root"), ignore_errors=_NO_QDISC)


# --- actions -------------------------------------------------------------------
def plan_link_down(lab: Lab, target: str, params: dict | None) -> Plan:
    _validate(LinkDownParams, params)
    link = _link(lab, target)
    # Taking one veth end down drops carrier on the peer too: both routers see it (loud failure).
    return Plan(target=link.canonical, params={}, lock=(link.canonical, "admin"),
                apply=[Cmd(link.a.node, ("ip", "link", "set", link.a.iface, "down"))],
                revert=[Cmd(link.a.node, ("ip", "link", "set", link.a.iface, "up"))])


def plan_link_quality(lab: Lab, target: str, params: dict | None) -> Plan:
    p = _validate(LinkQualityParams, params)
    link = _link(lab, target)
    ends = _ends(link, p.direction)
    return Plan(target=link.canonical, params=p.model_dump(exclude_none=True), lock=(link.canonical, "netem"),
                apply=[_netem(ep, p.netem_args()) for ep in ends],
                revert=[_netem_del(ep) for ep in ends])


def update_link_quality(lab: Lab, plan: Plan, params: dict) -> tuple[dict, list[Cmd]]:
    """New params are merged into the current ones (netem 'change' resets anything not given)."""
    merged = {**plan.params, **params}
    if params.get("direction", plan.params.get("direction")) != plan.params.get("direction"):
        raise FaultError("direction cannot change in update(); revert and apply again")
    if "loss_pct" in params and params["loss_pct"]:
        merged.pop("ge", None)
    if "ge" in params and params["ge"]:
        merged["loss_pct"] = 0
    p = _validate(LinkQualityParams, merged)
    link = _link(lab, plan.target)
    return p.model_dump(exclude_none=True), [_netem(ep, p.netem_args(), "change") for ep in _ends(link, p.direction)]


def plan_link_silent(lab: Lab, target: str, params: dict | None) -> Plan:
    p = _validate(LinkSilentParams, params)
    link = _link(lab, target)
    ends = _ends(link, p.direction)
    # Interface stays up and keeps carrier; only hellos stop arriving (silent failure).
    return Plan(target=link.canonical, params=p.model_dump(), lock=(link.canonical, "netem"),
                apply=[_netem(ep, ["loss", "100%"]) for ep in ends],
                revert=[_netem_del(ep) for ep in ends])


PLANNERS = {
    "link_down": plan_link_down,
    "link_quality": plan_link_quality,
    "link_silent": plan_link_silent,
}
UPDATERS = {
    "link_quality": update_link_quality,
}
