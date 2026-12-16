"""Per-event metrics: what the routing did and what the
traffic felt, for every profile event. Pure functions over a loaded run, testable offline.

One event = all handles with its event_id (a model event has link_quality, link_down and
ospf_cost handles), active from its first apply to its last revert. Times are seconds after
that first apply ("t+"), or after the last revert for the failback metrics.

Traffic metrics use the first flow of each type (ping = probe, iperf3-udp, iperf3-tcp), and
the routing path of the first flow's ends; profiles send all flows h1 -> h2. The reference
for "drop" and "recovered" is the PRE_S seconds before the event, not the run's baseline, so
an event during an earlier failover is measured against the failed-over state.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass, field

import pandas as pd

from .analysis import FaultWindow, Outage

PRE_S = 5.0                   # reference window before an event
UDP_BAD_LOSS_PCT = 5.0        # an interval with more loss than this is "bad"
TCP_BAD_FRACTION = 0.5        # TCP below this share of its pre-event goodput is "bad"
TCP_RESUMED_FRACTION = 0.01   # TCP above this share carries data again (a stalled TCP only sends
                              # single RTO retransmissions, ~0.02 Mbit/s per 0.5 s interval)
TCP_RECOVERED_FRACTION = 0.9  # ... and above this share has recovered
FAILBACK_WINDOW_S = 10.0      # as analysis.FAILBACK_WINDOW_S

# Metric name -> (label, unit) in the order the report shows them; also the summary's columns.
METRICS = {
    "active_s": ("active", "s"),
    "adj_down_s": ("adjacency lost", "s"),
    "spf_s": ("first SPF", "s"),
    "reroute_s": ("path changed", "s"),
    "outage_max_s": ("longest outage", "s"),
    "outage_total_s": ("outage total", "s"),
    "lost_probes": ("probes lost", ""),
    "restored_s": ("connectivity back", "s"),
    "failback_outage_s": ("failback outage", "s"),
    "path_back_s": ("path back", "s"),
    "udp_loss_pct": ("UDP loss (mean)", "%"),
    "udp_bad_s": ("UDP loss > 5 %", "s"),
    "udp_jitter_ms": ("UDP jitter", "ms"),
    "tcp_pre_mbps": ("TCP before", "Mbit/s"),
    "tcp_during_mbps": ("TCP during", "Mbit/s"),
    "tcp_drop_pct": ("TCP drop", "%"),
    "tcp_retransmits": ("TCP retransmits", ""),
    "tcp_lag_s": ("TCP silent after connectivity back", "s"),
    "tcp_recovered_s": ("TCP recovered after revert", "s"),
    "blind_udp_s": ("blind spot (UDP)", "s"),
    "blind_tcp_s": ("blind spot (TCP)", "s"),
}


@dataclass
class EventSpan:
    event_id: str
    action: str                     # the first handle's action
    target: str                     # the first handle's target (canonical link or node)
    apply_ts: float
    revert_ts: float | None         # the last revert; None if something stayed active
    windows: list[FaultWindow] = field(default_factory=list)

    def end(self, fallback: float) -> float:
        return self.revert_ts if self.revert_ts is not None else fallback


def event_spans(windows: list[FaultWindow]) -> list[EventSpan]:
    spans: dict[str, EventSpan] = {}
    for w in sorted(windows, key=lambda w: w.apply_ts):
        s = spans.get(w.event_id)
        if s is None:
            spans[w.event_id] = EventSpan(w.event_id, w.action, w.target, w.apply_ts, w.revert_ts, [w])
            continue
        s.windows.append(w)
        if s.revert_ts is not None:
            s.revert_ts = None if w.revert_ts is None else max(s.revert_ts, w.revert_ts)
    return list(spans.values())


# --- what a target touches ----------------------------------------------------------------------
def target_nodes(target: str) -> tuple[str, ...]:
    """("r1", "r3") for "r1:eth2<->r3:eth1"; ("r3",) for "r3"."""
    if "<->" in target:
        return tuple(side.split(":")[0].strip() for side in target.split("<->"))
    return (target,)


def path_nodes(path: str) -> list[str]:
    """Routers of a path string from analysis.trace_path: "r1-r2*-r4" -> [r1, r2, r4]."""
    head = path.split(" ")[0]
    return [n.rstrip("*") for n in head.split("-") if n]


def path_uses(path: str | None, target: str) -> bool:
    if not path:
        return False
    nodes = path_nodes(path)
    ends = target_nodes(target)
    if len(ends) == 1:
        return ends[0] in nodes
    return any({a, b} == set(ends) for a, b in zip(nodes, nodes[1:]))


class PathAt:
    """The h1 -> h2 path at any time, from analysis.path_timeline."""

    def __init__(self, timeline: list[tuple[float, str]]):
        self.ts = [t for t, _ in timeline]
        self.paths = [p for _, p in timeline]

    def __call__(self, ts: float) -> str | None:
        i = bisect_right(self.ts, ts) - 1
        return self.paths[i] if i >= 0 else None

    def first_change(self, after: float, before: float) -> float | None:
        """First change in (after, before)."""
        i = bisect_right(self.ts, after)
        return self.ts[i] if i < len(self.ts) and self.ts[i] < before else None


# --- inputs for one run ---------------------------------------------------------------------------
@dataclass
class Inputs:
    """Everything the metrics need, already parsed (report.build gathers it)."""
    adjacency: list            # frrlog.AdjChange, significant ones
    spf: list                  # frrlog.SpfRun
    path: list[tuple[float, str]]
    outages: list[Outage]
    metrics: pd.DataFrame      # metrics.jsonl
    flows: dict                # meta["flows"]
    end_ts: float              # the end of traffic

    def flow(self, kind: str) -> str | None:
        return next((f for f, s in self.flows.items() if s.get("type") == kind), None)

    def series(self, flow: str | None, metric: str) -> pd.DataFrame:
        m = self.metrics
        if flow is None or m.empty:
            return m.iloc[0:0]
        return m[(m["flow"] == flow) & (m["metric"] == metric)].sort_values("ts")


def _intervals(df: pd.DataFrame, interval: float) -> list[tuple[float, float, float]]:
    """(start, end, value) per iperf3 interval sample (a sample's ts is its interval's end)."""
    return [(ts - interval, ts, v) for ts, v in zip(df["ts"], df["value"])]


def _inside(rows, lo: float, hi: float):
    """Intervals whose middle falls in [lo, hi)."""
    return [r for r in rows if lo <= (r[0] + r[1]) / 2 < hi]


def _mean(values) -> float | None:
    values = [v for v in values if v is not None and not math.isnan(v)]
    return sum(values) / len(values) if values else None


# --- the metrics ----------------------------------------------------------------------------------
def event_metrics(span: EventSpan, inp: Inputs) -> dict[str, float | int | None]:
    a = span.apply_ts
    z = span.end(inp.end_ts)
    out: dict[str, float | int | None] = {k: None for k in METRICS}
    out["active_s"] = z - a
    ends = target_nodes(span.target)
    path_at = PathAt(inp.path)

    # Routing reaction (FRR logs at ms precision; the path from the 0.5 s route polls).
    def involves(c) -> bool:
        if len(ends) == 2:
            return {c.router, c.neighbor} == set(ends)
        return ends[0] in (c.router, c.neighbor)
    downs = [c for c in inp.adjacency if a - 0.005 <= c.ts < z and involves(c) and c.old.startswith("Full")]
    if downs:
        out["adj_down_s"] = downs[0].ts - a
    spf = [r.ts for r in inp.spf if a - 0.005 <= r.ts < z]
    if spf:
        out["spf_s"] = min(spf) - a
    change = path_at.first_change(a, z)
    if change is not None:
        out["reroute_s"] = change - a

    # Ping: outages overlapping the active time, and after the revert.
    during = [o for o in inp.outages if o.start < z and (o.end if o.end is not None else math.inf) > a]
    if during:
        durs = [(o.end if o.end is not None else inp.end_ts) - o.start for o in during]
        out["outage_max_s"] = max(durs)
        out["outage_total_s"] = sum(durs)
        out["lost_probes"] = sum(o.lost for o in during)
        if during[0].end is not None:
            out["restored_s"] = during[0].end - a
    if span.revert_ts is not None:
        fb = [o for o in inp.outages if z <= o.start < z + FAILBACK_WINDOW_S]
        if fb:
            out["failback_outage_s"] = max((o.end if o.end is not None else inp.end_ts) - o.start for o in fb)
        before = path_at(a - 1e-6)
        if before is not None and path_at(z) != before:
            i = bisect_right(path_at.ts, z)
            back = next((t for t, p in zip(path_at.ts[i:], path_at.paths[i:]) if p == before), None)
            if back is not None:
                out["path_back_s"] = back - z
        elif before is not None:
            out["path_back_s"] = 0.0

    # UDP.
    udp = inp.flow("iperf3-udp")
    if udp is not None:
        iv = float(inp.flows[udp].get("interval") or 0.5)
        loss = _inside(_intervals(inp.series(udp, "loss_pct"), iv), a, z)
        if loss:
            out["udp_loss_pct"] = _mean(v for *_, v in loss)
            out["udp_bad_s"] = sum(e - s for s, e, v in loss if v > UDP_BAD_LOSS_PCT)
            out["blind_udp_s"] = sum(min(e, z) - max(s, a) for s, e, v in loss
                                     if v > UDP_BAD_LOSS_PCT and path_uses(path_at((s + e) / 2), span.target))
        jit = _inside(_intervals(inp.series(udp, "jitter_ms"), iv), a, z)
        out["udp_jitter_ms"] = _mean(v for *_, v in jit)

    # TCP.
    tcp = inp.flow("iperf3-tcp")
    if tcp is not None:
        iv = float(inp.flows[tcp].get("interval") or 0.5)
        good = _intervals(inp.series(tcp, "goodput_mbps"), iv)
        pre = _mean(v for *_, v in _inside(good, a - PRE_S, a))
        out["tcp_pre_mbps"] = pre
        inside = _inside(good, a, z)
        out["tcp_during_mbps"] = _mean(v for *_, v in inside)
        if pre and out["tcp_during_mbps"] is not None:
            out["tcp_drop_pct"] = max(0.0, 100 * (1 - out["tcp_during_mbps"] / pre))
        retr = _inside(_intervals(inp.series(tcp, "retransmits"), iv), a, z)
        if retr:
            out["tcp_retransmits"] = int(sum(v for *_, v in retr))
        if pre:
            out["blind_tcp_s"] = sum(min(e, z) - max(s, a) for s, e, v in inside
                                     if v < TCP_BAD_FRACTION * pre and path_uses(path_at((s + e) / 2), span.target))
            if during and during[0].end is not None:
                # TCP vs routing: connectivity is back (first ping reply), how long until TCP
                # carries data again? Lower bound: the start of the first interval with goodput.
                back = during[0].end
                resumed = next((s for s, e, v in good if e > back and v >= TCP_RESUMED_FRACTION * pre), None)
                if resumed is not None:
                    out["tcp_lag_s"] = max(0.0, resumed - back)
            if span.revert_ts is not None:
                rec = next((e for s, e, v in good if s >= z and v >= TCP_RECOVERED_FRACTION * pre), None)
                if rec is not None:
                    out["tcp_recovered_s"] = rec - z
    return out
