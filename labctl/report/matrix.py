"""The comparison of a matrix's cells (labctl.engine.matrix): matrix.html, matrix.csv and one
box-plot figure per (profile, event), every metric as mean ± sd over the cell's repeats."""
from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

import jinja2

from .build import TEMPLATES, _num
from .metrics import METRICS
from .plots import SERIES
from .summary import BOX_METRICS, aggregate, boxes, load_metrics

# Metrics shown in the comparison tables, in this order.
TABLE_METRICS = ["adj_down_s", "reroute_s", "restored_s", "outage_max_s", "lost_probes", "failback_outage_s",
                 "path_back_s", "udp_loss_pct", "udp_bad_s", "tcp_drop_pct", "tcp_lag_s", "tcp_recovered_s",
                 "blind_udp_s", "blind_tcp_s"]


def load_matrix(out: Path) -> tuple[dict, dict[str, dict]]:
    """matrix.json and, per cell key, its aggregate over the ok runs (summary.aggregate)."""
    state = json.loads((out / "matrix.json").read_text())
    by_cell: dict[str, list] = {}
    for r in state["runs"]:
        if r.get("status") == "ok" and r.get("dir"):
            m = load_metrics(out / r["dir"])
            if m.get("status") == "ok":
                by_cell.setdefault(r["key"], []).append(m)
    return state, {key: {"n_runs": len(ms), "events": aggregate(ms)} for key, ms in by_cell.items()}


def build_matrix_report(out: str | Path) -> Path:
    out = Path(out)
    state, cells = load_matrix(out)
    exp = state["experiment"]
    cell_info = {c["key"]: c for c in state["cells"]}
    keys = [c["key"] for c in state["cells"] if c["key"] in cells]

    with open(out / "matrix.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["profile", "variant", "ospf", "event", "action", "metric", "unit", "n", "mean", "sd", "min", "max"])
        for key in keys:
            c = cell_info[key]
            for eid, e in cells[key]["events"].items():
                for k, s in e["metrics"].items():
                    if s["n"]:
                        w.writerow([c["profile"], c["variant"], c["ospf"], eid, e["action"], k, METRICS[k][1], s["n"],
                                    *(None if s[x] is None else round(s[x], 4) for x in ("mean", "sd", "min", "max"))])

    # One section per profile, one table + figure per event; columns = that profile's cells.
    sections = []
    for profile in dict.fromkeys(cell_info[k]["profile"] for k in keys):
        pkeys = [k for k in keys if cell_info[k]["profile"] == profile]
        label = {k: _label(cell_info[k], exp) for k in pkeys}
        colors = {label[k]: SERIES[i % len(SERIES)] for i, k in enumerate(pkeys)}
        event_ids = list(dict.fromkeys(eid for k in pkeys for eid in cells[k]["events"]))
        events = []
        for eid in event_ids:
            per = {k: cells[k]["events"].get(eid) for k in pkeys}
            first = next(e for e in per.values() if e)
            rows = []
            for m in TABLE_METRICS:
                vals = {k: (e["metrics"][m] if e else None) for k, e in per.items()}
                if any(v and v["n"] for v in vals.values()):
                    rows.append({"metric": m, "cells": [vals[k] for k in pkeys]})
            safe = f"{profile}--{eid}".replace("/", "_")
            img = boxes([(label[k], per[k]["metrics"]) for k in pkeys if per[k]], BOX_METRICS,
                        out / f"boxes-{safe}.png", colors=colors, title=f"{profile}: {eid}")
            events.append({"id": eid, "action": first["action"], "target": first["target"], "rows": rows,
                           "image": img.name if img else None})
        sections.append({"profile": profile, "cells": [{"label": label[k], "n": cells[k]["n_runs"]} for k in pkeys],
                         "events": events})

    failed = [r for r in state["runs"] if r.get("status") != "ok"]
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES), autoescape=True,
                             trim_blocks=True, lstrip_blocks=True)
    env.filters["num"] = _num
    html = env.get_template("matrix.html.j2").render(
        exp=exp, sections=sections, metric_names=METRICS, failed=failed, n_runs=len(state["runs"]),
        planned=len(state["cells"]) * exp["repeat"], created=datetime.now().strftime("%Y-%m-%d %H:%M"),
        started=datetime.fromtimestamp(state["started"]).strftime("%Y-%m-%d %H:%M"),
        hours=((state.get("ended") or state["started"]) - state["started"]) / 3600)
    path = out / "matrix.html"
    path.write_text(html)
    return path


def _label(cell: dict, exp: dict) -> str:
    """Only what varies in this experiment: the variant and/or the OSPF profile."""
    parts = []
    if len(exp.get("variants") or [None]) > 1:
        parts.append(cell["variant"])
    if len(exp.get("ospf") or [None]) > 1 or not parts:
        parts.append(cell["ospf"])
    return " / ".join(parts)
