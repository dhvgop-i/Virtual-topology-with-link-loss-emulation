"""Fault actions: parameter validation and the commands that apply/revert them.

Each action turns (target, params) into a Plan: lists of commands to apply,
update and revert, and for background actions (link_flap, node_reboot) a body
the injector runs as a task. The injector executes plans, logs them and handles
rollback. See docs/CONTRACTS.md, section 4.
"""
from __future__ import annotations

import random
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ..topology import Lab, Link, netem_args
from ..topology.lab import DEBUG_COMMANDS


class FaultError(RuntimeError):
    """Invalid fault request, or a fault failed to apply/revert."""


@dataclass(frozen=True)
class Cmd:
    """One command, run inside a node's container (or on the host if host=True)."""

    node: str
    argv: tuple[str, ...]
    ignore_errors: tuple[str, ...] = ()   # stderr substrings that still count as success
    host: bool = False                    # e.g. `docker pause <container>`
    timeout_s: float = 30                 # a hung command (e.g. vtysh to a frozen daemon) fails

    def full_argv(self, lab: Lab) -> tuple[str, ...]:
        return self.argv if self.host else ("docker", "exec", lab.container(self.node), *self.argv)

    def render(self, lab: Lab) -> str:
        return shlex.join(self.full_argv(lab))


class Steps(Protocol):
    """What a background body gets from the injector."""

    async def step(self, cmds: list[Cmd], params: dict) -> None:
        """Run commands and log one `update` line with these params; raises FaultError."""

    async def hold(self, seconds: float) -> bool:
        """Wait (on an absolute schedule, so command time doesn't add drift).
        False = revert was requested: return at once."""


@dataclass
class Plan:
    target: str                      # canonical target name for logs
    params: dict                     # effective params (for link_quality: baseline + given), logged
    locks: list[tuple[str, str]]     # (target, mechanism): at most one active handle each
    given: dict = field(default_factory=dict)   # params as requested (what update() merges into)
    apply: list[Cmd] = field(default_factory=list)
    # revert[i] undoes apply[i]; revert runs them in REVERSE order (an undo stack),
    # so e.g. `docker unpause` comes before anything else is exec'd in the container.
    revert: list[Cmd] = field(default_factory=list)
    body: Callable[[Steps], Awaitable[None]] | None = None   # background part, then auto-revert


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
    """Effective link parameters. Fields left as None take the link's baseline value
    (docs/CONTRACTS.md, section 4: link_quality values are absolute, not added)."""

    rate_mbit: float | None = Field(None, gt=0)
    delay_ms: float | None = Field(None, ge=0)
    jitter_ms: float | None = Field(None, ge=0)
    buffer_ms: float | None = Field(None, gt=0)
    loss_pct: float | None = Field(None, ge=0, le=100)
    loss_corr_pct: float | None = Field(None, ge=0, le=100)
    ge: GilbertElliott | None = None
    corrupt_pct: float | None = Field(None, ge=0, le=100)
    reorder_pct: float | None = Field(None, ge=0, le=100)
    duplicate_pct: float | None = Field(None, ge=0, le=100)
    direction: Direction = "both"

    @model_validator(mode="after")
    def _check(self) -> LinkQualityParams:
        if self.ge is not None and self.loss_pct:
            raise ValueError("use either loss_pct or ge, not both")
        return self

    def effective(self, baseline: dict) -> dict:
        """Baseline overlaid with the given fields; validated as a whole."""
        out = {**baseline, **self.model_dump(exclude_none=True, exclude={"direction"})}
        if out.get("jitter_ms") and not out.get("delay_ms"):
            raise ValueError("jitter_ms needs delay_ms > 0 (on this link's baseline it is 0)")
        if out.get("reorder_pct") and not out.get("delay_ms"):
            raise ValueError("reorder_pct needs delay_ms > 0 (netem reorders by skipping the delay)")
        return out


class LinkDownParams(_Params):
    pass


class LinkSilentParams(_Params):
    direction: Direction = "both"


Hold = float | list[float]           # seconds, or [min, max] drawn uniformly per cycle
MIN_HOLD_S = 0.1                     # a docker exec + netlink change takes ~30-50 ms


class LinkFlapParams(_Params):
    down_s: Hold
    up_s: Hold
    count: int | None = Field(None, ge=1, description="number of down/up cycles; None = until revert")
    speedup: float = Field(1.0, gt=0, description="each cycle's holds = previous x this (<1: faster)")
    seed: int | None = None

    @field_validator("down_s", "up_s")
    @classmethod
    def _hold(cls, v: Hold) -> Hold:
        if isinstance(v, list):
            if len(v) != 2 or not 0 < v[0] <= v[1]:
                raise ValueError("a range must be [min, max] with 0 < min <= max")
        elif v <= 0:
            raise ValueError("must be > 0")
        return v


Daemon = Literal["ospfd", "bfdd", "zebra"]
FRR_DAEMONS = ("mgmtd", "zebra", "bfdd", "ospfd", "staticd")   # what watchfrr runs in our image


class DaemonFreezeParams(_Params):
    daemon: Daemon | list[Daemon] = "ospfd"

    def names(self) -> list[str]:
        d = [self.daemon] if isinstance(self.daemon, str) else self.daemon
        return list(dict.fromkeys(d))


class NodeFreezeParams(_Params):
    pass


class NodeRebootParams(_Params):
    down_s: float = Field(5.0, gt=0, description="time between FRR stopping and the boot")


class OspfCostParams(_Params):
    cost: int = Field(ge=1, le=65535)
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


def _router(lab: Lab, target: str) -> str:
    try:
        return lab.resolve_router(target)
    except KeyError as e:
        raise FaultError(str(e).strip("'\"")) from None


def _ends(link: Link, direction: str) -> list:
    """Endpoints whose egress carries the given direction (netem shapes egress only)."""
    return {"both": [link.a, link.b], "a2b": [link.a], "b2a": [link.b]}[direction]


_NO_QDISC = ("No such file or directory", "Cannot delete qdisc with handle of zero")


def _netem(ep, args: list[str], verb: str = "replace") -> Cmd:
    return Cmd(ep.node, ("tc", "qdisc", verb, "dev", ep.iface, "root", "netem", *args))


def _baseline_cmd(lab: Lab, link: Link, ep) -> Cmd:
    """Return one end of a link to its medium's baseline (or to no qdisc if unshaped)."""
    args = lab.baseline_args(link.canonical)
    if args:
        return _netem(ep, args)
    return Cmd(ep.node, ("tc", "qdisc", "del", "dev", ep.iface, "root"), ignore_errors=_NO_QDISC)


def _effective(p: LinkQualityParams, baseline: dict) -> dict:
    try:
        return p.effective(baseline)
    except ValueError as e:
        raise FaultError(f"invalid params: {e}") from None


# --- actions -------------------------------------------------------------------
def plan_link_down(lab: Lab, target: str, params: dict | None) -> Plan:
    _validate(LinkDownParams, params)
    link = _link(lab, target)
    # Taking one veth end down drops carrier on the peer too: both routers see it (loud failure).
    return Plan(target=link.canonical, params={}, locks=[(link.canonical, "admin")],
                apply=[Cmd(link.a.node, ("ip", "link", "set", link.a.iface, "down"))],
                revert=[Cmd(link.a.node, ("ip", "link", "set", link.a.iface, "up"))])


def plan_link_quality(lab: Lab, target: str, params: dict | None) -> Plan:
    p = _validate(LinkQualityParams, params)
    link = _link(lab, target)
    eff = _effective(p, lab.baseline(link.canonical))
    ends = _ends(link, p.direction)
    given = p.model_dump(exclude_none=True)
    return Plan(target=link.canonical, params={**eff, "direction": p.direction}, given=given,
                locks=[(link.canonical, "netem")],
                apply=[_netem(ep, netem_args(**eff)) for ep in ends],
                revert=[_baseline_cmd(lab, link, ep) for ep in ends])


def update_link_quality(lab: Lab, plan: Plan, params: dict) -> tuple[dict, dict, list[Cmd]]:
    """Merge new fields into the given ones; a field sent as None returns to the baseline.
    netem 'change' resets anything not given, so the full effective set is always sent."""
    if params.get("direction", plan.given.get("direction")) != plan.given.get("direction"):
        raise FaultError("direction cannot change in update(); revert and apply again")
    merged = {**plan.given, **params}
    if params.get("loss_pct"):
        merged.pop("ge", None)
    if params.get("ge"):
        merged.pop("loss_pct", None)
    merged = {k: v for k, v in merged.items() if v is not None}
    p = _validate(LinkQualityParams, merged)
    link = _link(lab, plan.target)
    eff = _effective(p, lab.baseline(link.canonical))
    cmds = [_netem(ep, netem_args(**eff), "change") for ep in _ends(link, p.direction)]
    return p.model_dump(exclude_none=True), {**eff, "direction": p.direction}, cmds


def plan_link_silent(lab: Lab, target: str, params: dict | None) -> Plan:
    p = _validate(LinkSilentParams, params)
    link = _link(lab, target)
    ends = _ends(link, p.direction)
    # Interface stays up and keeps carrier; only hellos stop arriving (silent failure).
    eff = {**lab.baseline(link.canonical), "loss_pct": 100}
    return Plan(target=link.canonical, params={**eff, "direction": p.direction}, given=p.model_dump(),
                locks=[(link.canonical, "netem")],
                apply=[_netem(ep, netem_args(**eff)) for ep in ends],
                revert=[_baseline_cmd(lab, link, ep) for ep in ends])


def _sample(rng: random.Random, hold: Hold) -> float:
    return rng.uniform(*hold) if isinstance(hold, list) else float(hold)


def plan_link_flap(lab: Lab, target: str, params: dict | None) -> Plan:
    p = _validate(LinkFlapParams, params)
    link = _link(lab, target)
    seed = p.seed if p.seed is not None else random.SystemRandom().randrange(2**31)
    down = Cmd(link.a.node, ("ip", "link", "set", link.a.iface, "down"))
    up = Cmd(link.a.node, ("ip", "link", "set", link.a.iface, "up"))

    async def body(steps: Steps) -> None:
        # The whole schedule follows from the seed: rerunning with it repeats the flaps.
        rng = random.Random(seed)
        cycle = 0
        while p.count is None or cycle < p.count:
            factor = p.speedup ** cycle
            d = max(MIN_HOLD_S, _sample(rng, p.down_s) * factor)
            u = max(MIN_HOLD_S, _sample(rng, p.up_s) * factor)
            cycle += 1
            last = p.count is not None and cycle >= p.count
            await steps.step([down], {"link": "down", "cycle": cycle, "hold_s": round(d, 3)})
            if not await steps.hold(d):
                return
            await steps.step([up], {"link": "up", "cycle": cycle, "hold_s": None if last else round(u, 3)})
            if last or not await steps.hold(u):
                return

    # One veth end down = carrier lost on both (loud), as in link_down.
    return Plan(target=link.canonical, params={**p.model_dump(), "seed": seed}, given=p.model_dump(),
                locks=[(link.canonical, "admin")], apply=[], revert=[up], body=body)


def _signal(router: str, process: str, sig: str) -> Cmd:
    """kill -<sig> every process with this name; fails if none runs."""
    script = (f'pids=$(pidof {process}) || {{ echo "{process} is not running" >&2; exit 1; }}; '
              f"kill -{sig} $pids")
    return Cmd(router, ("sh", "-c", script))


def plan_daemon_freeze(lab: Lab, target: str, params: dict | None) -> Plan:
    p = _validate(DaemonFreezeParams, params)
    r = _router(lab, target)
    names = p.names()
    # watchfrr is frozen first: its watchdog would otherwise SIGINT the stopped daemon
    # after 90 s; the signal stays pending, so the daemon dies on SIGCONT and comes back
    # only after watchfrr's 60 s backoff (measured; docs/CONTRACTS.md section 4).
    return Plan(target=r, params={"daemon": names}, given=p.model_dump(), locks=[(r, "node")],
                apply=[_signal(r, "watchfrr", "STOP")] + [_signal(r, d, "STOP") for d in names],
                revert=[_signal(r, "watchfrr", "CONT")] + [_signal(r, d, "CONT") for d in names])


_NO_INGRESS = ("Cannot find specified qdisc", "Invalid handle", "No such file or directory")


def plan_node_freeze(lab: Lab, target: str, params: dict | None) -> Plan:
    _validate(NodeFreezeParams, params)
    r = _router(lab, target)
    ifaces = lab.data_ifaces(r)
    container = lab.container(r)
    # `docker pause` freezes the processes only: the kernel in the container's network
    # namespace keeps forwarding and answering pings (measured). A hung router is a black
    # hole, so every data interface also drops all ingress (the ingress hook, so netem
    # faults on the root qdisc are untouched). Carrier stays up: a silent failure.
    drop = [Cmd(r, ("sh", "-c", f"tc qdisc del dev {i} ingress 2>/dev/null; "
                                f"tc qdisc add dev {i} ingress && "
                                f"tc filter add dev {i} ingress matchall action drop")) for i in ifaces]
    undrop = [Cmd(r, ("tc", "qdisc", "del", "dev", i, "ingress"), ignore_errors=_NO_INGRESS) for i in ifaces]
    return Plan(target=r, params={"ifaces": ifaces}, locks=[(r, "node")],
                apply=drop + [Cmd(r, ("docker", "pause", container), host=True)],
                revert=undrop + [Cmd(r, ("docker", "unpause", container), host=True)])


def plan_node_reboot(lab: Lab, target: str, params: dict | None) -> Plan:
    p = _validate(NodeRebootParams, params)
    r = _router(lab, target)
    ifaces = lab.data_ifaces(r)
    # Never `docker restart` (loses the veth links) and never `frrinit.sh stop`: watchfrr
    # is the container's main process (tini -> docker-start -> watchfrr), so stopping it
    # stops the container. Instead: interfaces down, watchfrr frozen, daemons terminated
    # (zebra withdraws its routes on SIGTERM). The boot = revert, in reverse order:
    # watchfrr resumes and restarts every daemon from frr.conf, then interfaces up.
    down = [Cmd(r, ("ip", "link", "set", i, "down")) for i in ifaces]
    up = [Cmd(r, ("ip", "link", "set", i, "up")) for i in ifaces]
    stop = Cmd(r, ("sh", "-c", f"kill -TERM $(pidof {' '.join(FRR_DAEMONS)})"))
    # Last step of the boot: wait until ospfd answers (watchfrr restarts the daemons a few
    # seconds after it resumes), then switch the SPF debug logging back on. So revert
    # returns when the router runs OSPF again.
    debug = " ".join(f"-c '{c}'" for c in DEBUG_COMMANDS)
    booted = Cmd(r, ("sh", "-c", f"for i in $(seq 1 300); do vtysh -d ospfd {debug} >/dev/null 2>&1 && exit 0; "
                                 f'sleep 0.1; done; echo "ospfd did not come back within 30 s" >&2; exit 1'),
                 timeout_s=40)

    async def body(steps: Steps) -> None:
        await steps.hold(p.down_s)

    locks = [(r, "node")] + [(link.canonical, "admin") for link in lab.topo.links_of(r)]
    return Plan(target=r, params={"down_s": p.down_s, "ifaces": ifaces}, given=p.model_dump(), locks=locks,
                apply=[Cmd(r, ("true",))] + down + [_signal(r, "watchfrr", "STOP"), stop],
                revert=[booted] + up + [_signal(r, "watchfrr", "CONT"), Cmd(r, ("true",))],
                body=body)


def _cost_cmd(ep, cost: int) -> Cmd:
    return Cmd(ep.node, ("vtysh", "-d", "ospfd", "-c", "configure terminal", "-c", f"interface {ep.iface}",
                         "-c", f"ip ospf cost {cost}"))


def plan_ospf_cost(lab: Lab, target: str, params: dict | None) -> Plan:
    p = _validate(OspfCostParams, params)
    link = _link(lab, target)
    ends = _ends(link, p.direction)
    original = lab.ospf_cost(link.canonical)
    return Plan(target=link.canonical, params=p.model_dump(), given=p.model_dump(),
                locks=[(link.canonical, "cost")],
                apply=[_cost_cmd(ep, p.cost) for ep in ends],
                revert=[_cost_cmd(ep, original) for ep in ends])


def update_ospf_cost(lab: Lab, plan: Plan, params: dict) -> tuple[dict, dict, list[Cmd]]:
    if params.get("direction", plan.given["direction"]) != plan.given["direction"]:
        raise FaultError("direction cannot change in update(); revert and apply again")
    p = _validate(OspfCostParams, {**plan.given, **params})
    link = _link(lab, plan.target)
    return p.model_dump(), p.model_dump(), [_cost_cmd(ep, p.cost) for ep in _ends(link, p.direction)]


PLANNERS = {
    "link_down": plan_link_down,
    "link_quality": plan_link_quality,
    "link_silent": plan_link_silent,
    "link_flap": plan_link_flap,
    "node_freeze": plan_node_freeze,
    "node_reboot": plan_node_reboot,
    "daemon_freeze": plan_daemon_freeze,
    "ospf_cost": plan_ospf_cost,
}
UPDATERS = {
    "link_quality": update_link_quality,
    "ospf_cost": update_ospf_cost,
}
