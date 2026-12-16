"""Build report/index.html (+ timeline.png, metrics.json) for a run directory."""
from __future__ import annotations

import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path

import jinja2

from .analysis import fault_windows, failed_events, link_params, outages, outages_for, path_timeline
from .data import RunData, load_run
from .frrlog import read_log, significant
from .metrics import METRICS, Inputs, event_metrics, event_spans
from .plots import timeline
from ..traffic.ping import REPLY_WAIT_S

TEMPLATES = Path(__file__).parent / "templates"


def build_report(run_dir: str | Path) -> Path:
    run = load_run(run_dir)
    out_dir = run.dir / "report"
    out_dir.mkdir(exist_ok=True)
    windows = fault_windows(run.events)
    path = []
    flows_meta = run.meta.get("flows", {})
    pings = [f for f, s in flows_meta.items() if s.get("type") == "ping"]
    frr = _frr(run)
    if run.topo is not None:
        ends = next(((s["src"], s["dst"]) for s in flows_meta.values()), None)
        if ends and ends[0] in run.topo.hosts and ends[1] in run.topo.hosts:
            spf_ends = [(r.router, r.ts + (r.usecs or 0) / 1e6) for r in frr["_spf"]]
            path = path_timeline(run.topo, run.route_records(), *ends, spf_ends=spf_ends)
    media = run.meta.get("media") or {}
    costs = {}
    if run.topo is not None:
        costs = {l.canonical: l.cost for l in run.topo.links}
    links = link_params(run.events, {t: m.get("baseline", {}) for t, m in media.items()}, costs,
                        run.meta.get("traffic_start") or run.t0)
    image = timeline(run, windows, path, out_dir / "timeline.png", links)

    end_ts = run.meta.get("traffic_end") or run.meta.get("ended") or 0
    probe = pings[0] if pings else None
    all_outages = []
    if probe and probe in run.ping:
        interval = flows_meta[probe].get("interval") or 0.01
        all_outages = outages(*run.ping[probe], in_flight=math.ceil(REPLY_WAIT_S / interval))
    inputs = Inputs(adjacency=frr.pop("_adj"), spf=frr.pop("_spf"), path=path, outages=all_outages,
                    metrics=run.metrics, flows=flows_meta, end_ts=end_ts)
    per_event = []
    for span in event_spans(windows):
        values = event_metrics(span, inputs)
        per_event.append({"id": span.event_id, "action": span.action, "target": span.target,
                          "t_apply": run.rel(span.apply_ts), "t_revert": run.rel(span.revert_ts), "m": values})
    (out_dir / "metrics.json").write_text(json.dumps({
        "run": run.dir.name, "profile": run.meta.get("profile"), "ospf_profile": run.meta.get("ospf_profile"),
        "repeat": run.meta.get("repeat"), "status": run.meta.get("status"),
        "events": {e["id"]: {"action": e["action"], "target": e["target"], "t_apply": e["t_apply"],
                             **{k: _round(v) for k, v in e["m"].items()}} for e in per_event},
    }, indent=2) + "\n")
    rows = []
    for w in windows:
        eo = outages_for(w, all_outages, end_ts)
        rows.append({"w": w, "t_apply": run.rel(w.apply_ts), "t_revert": run.rel(w.revert_ts),
                     "during": _outage_summary(eo.during), "failback": _outage_summary(eo.failback)})

    ctx = {
        "meta": run.meta,
        "started": _fmt_time(run.meta.get("started")),
        "image": image.name if image else None,
        "rows": rows,
        "failed": [{**e, "t": run.rel(e["ts_actual"])} for e in failed_events(run.events)],
        "path": [{"t": run.rel(ts), "path": p} for ts, p in path],
        "outages": [{"t": run.rel(o.start), "duration": o.duration, "lost": o.lost} for o in all_outages],
        "probe": probe,
        "flows": _flow_rows(run),
        "lag": _lag(run.events),
        "collector": _collector(run.meta.get("collector") or {}),
        "events": per_event,
        "metric_names": METRICS,
        **frr,
    }
    # Missing meta fields (an older or interrupted run) render as "–", not as an error.
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES), autoescape=True,
                             trim_blocks=True, lstrip_blocks=True)
    env.filters["num"] = _num
    html = env.get_template("report.html.j2").render(ctx)
    out = out_dir / "index.html"
    out.write_text(html)
    return out


def _outage_summary(items) -> dict | None:
    if not items:
        return None
    durs = [o.duration for o in items if o.duration is not None]
    return {"count": len(items), "longest": max(durs) if durs else None,
            "lost": sum(o.lost for o in items), "open": any(o.duration is None for o in items)}


def _flow_rows(run: RunData) -> list[dict]:
    m = run.metrics
    dur = run.meta.get("duration_s") or 0
    rows = []
    phases = {"baseline": lambda t: t < 0, "profile": lambda t: (t >= 0) & (t < dur), "cooldown": lambda t: t >= dur}
    headline = {"ping": "rtt_ms", "iperf3-udp": "throughput_mbps", "iperf3-tcp": "goodput_mbps"}
    for fid, spec in run.meta.get("flows", {}).items():
        kind = spec.get("type")
        metric = headline.get(kind)
        s = m[(m["flow"] == fid) & (m["metric"] == metric)]
        means = {}
        for ph, sel in phases.items():
            v = s[sel(s["t"])]["value"]
            means[ph] = float(v.mean()) if len(v) else None
        extra = {}
        if kind == "ping":
            extra = {"replies": spec.get("replies"), "lost": spec.get("lost")}
        else:
            if kind == "iperf3-tcp":
                r = m[(m["flow"] == fid) & (m["metric"] == "retransmits")]["value"]
                extra["retransmits"] = int(r.sum()) if len(r) else 0
            if kind == "iperf3-udp":
                extra["rate_mbps"] = spec.get("rate", 0) / 1e6
            extra.update(attempts=spec.get("attempts"), errors=spec.get("errors") or [])
        rows.append({"id": fid, "type": kind, "src": spec.get("src"), "dst": spec.get("dst"),
                     "metric": metric, "means": means, "samples": int(len(s)), **extra})
    return rows


def _frr(run: RunData) -> dict:
    """Adjacency changes and SPF runs from the routers' FRR logs, within the traffic window."""
    lo = run.meta.get("traffic_start") or run.meta.get("started") or 0
    hi = run.meta.get("traffic_end") or run.meta.get("ended") or float("inf")
    adj, spf, raw_spf = [], {}, {}
    for path in sorted((run.dir / "raw").glob("frr-*.log")):
        router = path.stem.removeprefix("frr-")
        changes, runs = read_log(path, router)
        adj += [c for c in significant(changes) if lo <= c.ts <= hi]
        inside = [r for r in runs if lo <= r.ts <= hi]
        if inside:
            spf[router] = [run.rel(r.ts) for r in inside]
            raw_spf[router] = inside
    adj.sort(key=lambda c: c.ts)
    all_spf = sorted((r for runs in raw_spf.values() for r in runs), key=lambda r: r.ts)
    return {"adjacency": [{"t": run.rel(c.ts), "c": c} for c in adj],
            "spf": [{"router": r, "count": len(ts), "times": ts} for r, ts in sorted(spf.items())],
            "_adj": adj, "_spf": all_spf}


def _lag(events: list[dict]) -> dict | None:
    lags = [(e["ts_actual"] - e["ts_planned"]) * 1000 for e in events
            if e.get("ts_planned") is not None and e.get("phase") in ("apply", "update", "revert", "trigger", "start")]
    if not lags:
        return None
    return {"n": len(lags), "max": max(lags), "median": statistics.median(lags)}


def _collector(stats: dict) -> list[dict]:
    by_kind: dict[str, dict] = {}
    for key, s in stats.items():
        kind = key.split("/", 1)[1]
        k = by_kind.setdefault(kind, {"kind": kind, "samples": 0, "skipped": 0})
        k["samples"] += s["samples"]
        k["skipped"] += s["skipped"]
    return sorted(by_kind.values(), key=lambda k: k["kind"])


def _fmt_time(ts: float | None) -> str:
    if not ts:
        return "?"
    return datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def _round(v):
    return round(v, 4) if isinstance(v, float) else v


def _num(v, digits: int = 2) -> str:
    if v is None or isinstance(v, jinja2.Undefined):
        return "–"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)
