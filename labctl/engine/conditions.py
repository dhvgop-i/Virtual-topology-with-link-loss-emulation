"""`when:` conditions, evaluated on the collectors' samples.

    route_changed(r1)              r1's OSPF next hops changed since the condition was armed
    ospf_neighbor_down(r1, r2)     r1 has no Full adjacency with r2
    link_state(r2-r4, down|up)     carrier of the link: down if either end is not UP, up if both are

A condition sees the network only through the collectors (routes and OSPF neighbors every
0.5 s, links every 1 s), so it fires up to one poll interval after the change itself. The
`trigger` line records the timestamp of the sample that showed the change (`observed_ts`).

route_changed compares against the last routes sample taken before arming, so a reroute
caused by the event the condition waits on (`after:`) is not missed when it happens within
the first poll interval. The other two are levels: they fire on the first sample taken after
arming that shows them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..topology import Lab
from ..topology.model import router_id

_CALL = re.compile(r"^\s*([a-z_]+)\s*\((.*)\)\s*$")
_ARITY = {"route_changed": 1, "ospf_neighbor_down": 2, "link_state": 2}
KIND = {"route_changed": "routes", "ospf_neighbor_down": "ospf_neighbors", "link_state": "links"}


@dataclass(frozen=True)
class Condition:
    name: str
    args: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.name}({', '.join(self.args)})"


def parse_condition(text: str) -> Condition:
    """Syntax only; names are checked against the lab by check_condition. Raises ValueError."""
    m = _CALL.match(text)
    if not m:
        raise ValueError(f"cannot parse condition {text!r} (expected e.g. route_changed(r1))")
    name, raw = m.groups()
    if name not in _ARITY:
        raise ValueError(f"unknown condition {name!r} (known: {', '.join(_ARITY)})")
    args = tuple(a.strip() for a in raw.split(",")) if raw.strip() else ()
    if len(args) != _ARITY[name] or not all(args):
        raise ValueError(f"{name} takes {_ARITY[name]} argument(s), got {len(args)}")
    if name == "link_state" and args[1] not in ("up", "down"):
        raise ValueError(f"link_state: the state must be up or down, got {args[1]!r}")
    return Condition(name, args)


def check_condition(cond: Condition, lab: Lab) -> list[str]:
    """Problems with the routers and links a condition names (empty = fine)."""
    try:
        if cond.name == "route_changed":
            lab.resolve_router(cond.args[0])
        elif cond.name == "ospf_neighbor_down":
            a, b = (lab.resolve_router(r) for r in cond.args)
            if not any({l.a.node, l.b.node} == {a, b} for l in lab.links):
                return [f"{cond}: {a} and {b} share no link, so they are never OSPF neighbors"]
        else:
            lab.resolve_link(cond.args[0])
    except KeyError as e:
        return [f"{cond}: {e.args[0]}"]
    return []


# --- reading samples ----------------------------------------------------------------------------
def nexthop_signature(routes_json: dict) -> dict[str, tuple]:
    """prefix -> sorted (interface, gateway) of the selected OSPF route's active next hops."""
    out = {}
    for prefix, entries in (routes_json or {}).items():
        hops = sorted({(nh.get("interfaceName", ""), nh.get("ip", "")) for e in entries if e.get("selected")
                       for nh in e.get("nexthops", []) if nh.get("active")})
        out[prefix] = tuple(hops)
    return out


def full_neighbors(neighbors_json: dict) -> set[str]:
    """Router ids with at least one adjacency in state Full."""
    return {rid for rid, adjs in (neighbors_json or {}).get("neighbors", {}).items()
            if any(str(a.get("nbrState", "")).startswith("Full") for a in adjs)}


def iface_up(links_json: list, iface: str) -> bool | None:
    """operstate == UP for `iface` in `ip -j link`; None if the interface is missing."""
    for entry in links_json or []:
        if entry.get("ifname") == iface:
            return entry.get("operstate") == "UP"
    return None


# --- watching -----------------------------------------------------------------------------------
Latest = dict[tuple[str, str], tuple[float, object]]     # (node, kind) -> (ts, data), Collector.latest


class Watch:
    """One armed condition. check(latest) -> (sample ts, detail) once it holds, else None."""

    def __init__(self, cond: Condition, lab: Lab, armed_ts: float, latest: Latest):
        self.cond, self.lab, self.armed = cond, lab, armed_ts
        self._before: tuple[float, dict] | None = None
        if cond.name == "route_changed":
            got = latest.get((cond.args[0], "routes"))
            if got is not None and got[0] <= armed_ts:
                self._before = (got[0], nexthop_signature(got[1]))
        elif cond.name == "link_state":
            link = lab.resolve_link(cond.args[0])
            self._ends = [(link.a.node, link.a.iface), (link.b.node, link.b.iface)]

    def check(self, latest: Latest) -> tuple[float, str] | None:
        return getattr(self, f"_{self.cond.name}")(latest)

    def _route_changed(self, latest: Latest) -> tuple[float, str] | None:
        got = latest.get((self.cond.args[0], "routes"))
        if got is None:
            return None
        ts, data = got
        sig = nexthop_signature(data)
        if self._before is None:                  # no sample before arming: the first one is the reference
            self._before = (ts, sig)
            return None
        if ts <= self._before[0]:
            return None
        old = self._before[1]
        changed = sorted(p for p in set(old) | set(sig) if old.get(p) != sig.get(p))
        if not changed:
            return None
        def hops(h):
            return "+".join(i for i, _ in h) if h else "none"
        shown = ", ".join(f"{p}: {hops(old.get(p))} -> {hops(sig.get(p))}" for p in changed[:3])
        more = f" (+{len(changed) - 3} more)" if len(changed) > 3 else ""
        return ts, shown + more

    def _ospf_neighbor_down(self, latest: Latest) -> tuple[float, str] | None:
        rx, ry = self.cond.args
        got = latest.get((rx, "ospf_neighbors"))
        if got is None or got[0] <= self.armed:
            return None
        if router_id(ry) in full_neighbors(got[1]):
            return None
        return got[0], f"{rx} has no Full adjacency with {ry}"

    def _link_state(self, latest: Latest) -> tuple[float, str] | None:
        want = self.cond.args[1]
        fresh = []
        for node, iface in self._ends:
            got = latest.get((node, "links"))
            if got is not None and got[0] > self.armed:
                fresh.append((got[0], node, iface, iface_up(got[1], iface)))
        if want == "down":
            down = [f for f in fresh if f[3] is False]
            if down:
                ts, node, iface, _ = min(down)
                return ts, f"{node}:{iface} is not UP"
            return None
        if len(fresh) == 2 and all(f[3] for f in fresh):
            return max(f[0] for f in fresh), "both ends UP"
        return None
