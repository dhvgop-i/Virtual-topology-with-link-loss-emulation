"""Turning a run's logs into facts: fault windows, ping outages, the active path over time.
Pure functions over parsed records, so they are testable without a lab."""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field

from ..topology import Topology
from ..traffic.ping import Reply

FAILBACK_WINDOW_S = 10.0       # an outage starting this soon after a revert counts as failback


# --- fault windows ------------------------------------------------------------------------------
@dataclass
class FaultWindow:
    event_id: str
    handle: str
    action: str
    target: str
    params: dict
    apply_ts: float
    apply_planned: float | None
    revert_ts: float | None = None
    revert_planned: float | None = None
    revert_event: str | None = None
    updates: int = 0
    apply_exec_ms: float = 0.0

    @property
    def apply_lag_ms(self) -> float | None:
        return None if self.apply_planned is None else (self.apply_ts - self.apply_planned) * 1000

    @property
    def revert_lag_ms(self) -> float | None:
        if self.revert_ts is None or self.revert_planned is None:
            return None
        return (self.revert_ts - self.revert_planned) * 1000


def fault_windows(events: list[dict]) -> list[FaultWindow]:
    """One window per successfully applied handle, from its apply to its revert."""
    out: dict[str, FaultWindow] = {}
    for e in events:
        if e.get("action") == "scheduler" or not e.get("handle"):
            continue
        h = e["handle"]
        if e["phase"] == "apply" and e["ok"]:
            out[h] = FaultWindow(e["event_id"], h, e["action"], e["target"], e["params"],
                                 e["ts_actual"], e["ts_planned"], apply_exec_ms=e.get("exec_ms") or 0.0)
        elif h in out and e["phase"] == "update":
            out[h].updates += 1
        elif h in out and e["phase"] == "revert":
            w = out[h]
            w.revert_ts, w.revert_planned, w.revert_event = e["ts_actual"], e["ts_planned"], e["event_id"]
    return sorted(out.values(), key=lambda w: w.apply_ts)


def failed_events(events: list[dict]) -> list[dict]:
    return [e for e in events if not e.get("ok", True)]


# --- ping outages -------------------------------------------------------------------------------
@dataclass(frozen=True)
class Outage:
    start: float          # the last reply before the gap (its -D timestamp)
    end: float | None     # the first reply after it; None = no reply until the probe ended
    lost: int             # probes missing in the gap

    @property
    def duration(self) -> float | None:
        return None if self.end is None else self.end - self.start


def outages(replies: list[Reply], transmitted: int | None = None, min_lost: int = 1,
            in_flight: int = 0) -> list[Outage]:
    """Gaps in icmp_seq between replies. Duration = the first reply after the
    gap minus the last reply before it, not lost × interval. After the last reply, up to
    `in_flight` unanswered probes were still travelling when ping stopped: not an outage."""
    out = []
    ordered = sorted({r.seq: r for r in replies}.values(), key=lambda r: r.seq)
    for prev, cur in zip(ordered, ordered[1:]):
        missing = cur.seq - prev.seq - 1
        if missing >= min_lost:
            out.append(Outage(prev.ts, cur.ts, missing))
    if ordered and transmitted is not None and transmitted - ordered[-1].seq - in_flight >= min_lost:
        out.append(Outage(ordered[-1].ts, None, transmitted - ordered[-1].seq))
    return out


@dataclass
class EventOutages:
    during: list[Outage] = field(default_factory=list)
    failback: list[Outage] = field(default_factory=list)


def outages_for(window: FaultWindow, all_outages: list[Outage], end_ts: float) -> EventOutages:
    """Outages that overlap the fault's active time (the last reply before the gap may come
    shortly before the apply), and those that start within FAILBACK_WINDOW_S after its
    revert (the original path coming back)."""
    stop = window.revert_ts if window.revert_ts is not None else end_ts
    res = EventOutages()
    for o in all_outages:
        end = o.end if o.end is not None else float("inf")
        if o.start < stop and end > window.apply_ts:
            res.during.append(o)
        elif window.revert_ts is not None and stop <= o.start < stop + FAILBACK_WINDOW_S:
            res.failback.append(o)
    return res


# --- active path --------------------------------------------------------------------------------
def selected_nexthops(routes_json: dict, prefix: str) -> list[str]:
    """Next-hop interfaces of the selected OSPF route to `prefix` in `show ip route ospf json`."""
    return sorted({nh.get("interfaceName", "") for e in routes_json.get(prefix, []) if e.get("selected")
                   for nh in e.get("nexthops", []) if nh.get("active")} - {""})


def trace_path(topo: Topology, routes: dict[str, dict], src_router: str, dst_router: str,
               prefix: str) -> str:
    """Follow next hops from src_router to dst_router using each router's latest routes.
    Returns e.g. "r1-r2-r4"; "r1-r3 x" when a router has no route; "?" for missing data."""
    by_iface = {}
    for link in topo.links:
        by_iface[(link.a.node, link.a.iface)] = link.b.node
        by_iface[(link.b.node, link.b.iface)] = link.a.node
    path, cur = [src_router], src_router
    for _ in range(len(topo.routers) + 1):
        if cur == dst_router:
            return "-".join(path)
        if cur not in routes:
            return "-".join(path) + " ?"
        hops = selected_nexthops(routes[cur], prefix)
        if not hops:
            return "-".join(path) + " x"
        nxt = by_iface.get((cur, hops[0]))
        if nxt is None:
            return "-".join(path) + " ?"
        suffix = "" if len(hops) == 1 else "*"            # ECMP: first next hop shown, marked
        path.append(nxt + suffix)
        cur = nxt
    return "-".join(path) + " loop"


ROUND_GAP_S = 0.1     # records closer than this belong to one poll round (all routers poll together)


def path_timeline(topo: Topology, route_records, src_host: str, dst_host: str,
                  spf_ends: list[tuple[str, float]] | None = None) -> list[tuple[float, str]]:
    """(ts, path) at every change of the src → dst path, from `routes` records of state.jsonl
    (in time order). The collectors poll every router on the same tick, so the path is
    evaluated once per poll round, after its last record: evaluating in the middle of a round
    would combine new routes from some routers with old ones from others.

    A poll only shows that the path changed since the previous round (0.5 s earlier). Routes
    change when SPF runs, so with `spf_ends` ((router, end time) of every SPF run, from the FRR
    logs) a change is dated to the first SPF run that ended between the two rounds on a router
    of the old or the new path (the first SPF after a change already sees the LSA that caused
    it); without one, to the poll."""
    src_router = topo.hosts[src_host].router
    dst_router = topo.hosts[dst_host].router
    prefix = str(ipaddress.ip_interface(str(topo.hosts[dst_host].address)).network)
    spf_ends = sorted(spf_ends or [], key=lambda x: x[1])
    latest: dict[str, dict] = {}
    out: list[tuple[float, str]] = []
    needed = set(topo.routers)
    recs = list(route_records)
    prev_round: float | None = None
    for i, rec in enumerate(recs):
        latest[rec["node"]] = rec["data"]
        if not needed <= latest.keys():
            continue
        if i + 1 < len(recs) and recs[i + 1]["ts"] - rec["ts"] < ROUND_GAP_S:
            continue
        p = trace_path(topo, latest, src_router, dst_router, prefix)
        if not out or out[-1][1] != p:
            ts = rec["ts"]
            if out and prev_round is not None:
                lo = max(prev_round, out[-1][0])
                involved = {n.rstrip("*") for path in (out[-1][1], p) for n in path.split(" ")[0].split("-")}
                ts = next((end for router, end in spf_ends if lo < end <= ts and router in involved), ts)
            out.append((ts, p))
        prev_round = rec["ts"]
    return out


# --- link parameters over time ------------------------------------------------------------------
@dataclass
class LinkSeries:
    """What the faults set on one link over time: (ts, value) steps."""
    rate: list[tuple[float, float]] = field(default_factory=list)     # Mbit/s; 0 while the link is down
    loss: list[tuple[float, float]] = field(default_factory=list)     # % (netem loss; 100 while silent)
    cost: list[tuple[float, float]] = field(default_factory=list)     # OSPF cost (only with ospf_cost)


def link_params(events: list[dict], baselines: dict[str, dict], costs: dict[str, int],
                start_ts: float) -> dict[str, LinkSeries]:
    """Per link (canonical name) touched by link_quality, link_down, link_flap, link_silent or
    ospf_cost: the rate, loss and cost in force after every successful change. `baselines` =
    link -> baseline fields (meta.json media), `costs` = link -> configured OSPF cost."""
    out: dict[str, LinkSeries] = {}
    state: dict[str, dict] = {}
    for e in sorted(events, key=lambda e: e["ts_actual"]):
        action, target, phase = e.get("action"), e.get("target"), e.get("phase")
        if action not in ("link_quality", "link_down", "link_flap", "link_silent", "ospf_cost") or not e.get("ok"):
            continue
        if phase not in ("apply", "update", "revert"):
            continue
        base = baselines.get(target, {})
        st = state.get(target)
        if st is None:
            st = state[target] = {"rate": base.get("rate_mbit"), "loss": 0.0, "down": 0, "flap_down": False,
                                  "silent": False, "cost": costs.get(target)}
            out[target] = LinkSeries()
            _emit(out[target], st, start_ts, cost=False)
        p = e.get("params") or {}
        if action == "link_quality":
            if phase == "revert":
                st["rate"], st["loss"] = base.get("rate_mbit"), 0.0
            else:
                st["rate"], st["loss"] = p.get("rate_mbit", base.get("rate_mbit")), p.get("loss_pct") or 0.0
        elif action == "link_down":
            st["down"] += {"apply": 1, "revert": -1}.get(phase, 0)
        elif action == "link_flap":
            st["flap_down"] = phase == "update" and p.get("link") == "down"
        elif action == "link_silent":
            st["silent"] = phase != "revert"
        elif action == "ospf_cost":
            st["cost"] = costs.get(target) if phase == "revert" else p.get("cost")
        _emit(out[target], st, e["ts_actual"], cost=action == "ospf_cost")
    for target, series in out.items():           # a cost series starts at the configured cost
        if series.cost and costs.get(target) is not None:
            series.cost.insert(0, (start_ts, float(costs[target])))
    return out


def _emit(s: LinkSeries, st: dict, ts: float, cost: bool) -> None:
    down = st["down"] > 0 or st["flap_down"]
    if st["rate"] is not None:
        s.rate.append((ts, 0.0 if down else float(st["rate"])))
    s.loss.append((ts, 100.0 if st["silent"] else float(st["loss"])))
    if cost and st["cost"] is not None:
        s.cost.append((ts, float(st["cost"])))
