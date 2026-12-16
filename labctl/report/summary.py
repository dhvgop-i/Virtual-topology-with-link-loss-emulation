"""Summary of repeated runs (`labctl run --repeat N`, `labctl summary DIR...`): every per-event
metric (report/metrics.json) as n, mean, sd, min and max over the runs, in summary.html,
summary.csv and summary.json, with box plots of the key metrics. Runs whose status is not
"ok" are listed but left out of the statistics."""
from __future__ import annotations

import csv
import json
import statistics
from datetime import datetime
from pathlib import Path

import jinja2
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from .build import TEMPLATES, _num, build_report  # noqa: E402
from .metrics import METRICS  # noqa: E402
from .plots import GRID, SERIES, SURFACE, TEXT_2  # noqa: E402

# The metrics the box plots show (when they have values), in this order.
BOX_METRICS = ["adj_down_s", "reroute_s", "restored_s", "outage_max_s", "failback_outage_s", "tcp_lag_s",
               "tcp_drop_pct", "blind_udp_s", "blind_tcp_s"]


def load_metrics(run_dir: Path) -> dict:
    f = run_dir / "report" / "metrics.json"
    if not f.exists():
        build_report(run_dir)
    return json.loads(f.read_text())


def stats(values: list[float]) -> dict:
    n = len(values)
    if not n:
        return {"n": 0, "mean": None, "sd": None, "min": None, "max": None}
    return {"n": n, "mean": statistics.fmean(values), "sd": statistics.stdev(values) if n > 1 else None,
            "min": min(values), "max": max(values)}


def aggregate(runs: list[dict]) -> dict[str, dict]:
    """event id -> {"action", "target", "runs": k, "metrics": {name: stats + values}}."""
    out: dict[str, dict] = {}
    for r in runs:
        for eid, m in r["events"].items():
            e = out.setdefault(eid, {"action": m.get("action"), "target": m.get("target"), "runs": 0,
                                     "values": {k: [] for k in METRICS}})
            e["runs"] += 1
            for k in METRICS:
                if m.get(k) is not None:
                    e["values"][k].append(float(m[k]))
    for e in out.values():
        e["metrics"] = {k: {**stats(v), "values": v} for k, v in e.pop("values").items()}
    return out


def build_summary(run_dirs: list[str | Path], out_dir: str | Path) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    loaded = [(Path(d), load_metrics(Path(d))) for d in run_dirs]
    ok = [m for _, m in loaded if m.get("status") == "ok"]
    excluded = [(d.name, m.get("status")) for d, m in loaded if m.get("status") != "ok"]
    events = aggregate(ok)
    first = loaded[0][1] if loaded else {}

    (out_dir / "summary.json").write_text(json.dumps({
        "profile": first.get("profile"), "ospf_profile": first.get("ospf_profile"),
        "runs": [d.name for d, m in loaded if m.get("status") == "ok"], "excluded": excluded,
        "events": events}, indent=2) + "\n")
    with open(out_dir / "summary.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["event", "action", "metric", "unit", "n", "mean", "sd", "min", "max", "values"])
        for eid, e in events.items():
            for k, s in e["metrics"].items():
                if s["n"]:
                    w.writerow([eid, e["action"], k, METRICS[k][1], s["n"], *(_r(s[x]) for x in ("mean", "sd", "min", "max")),
                                " ".join(f"{v:g}" for v in s["values"])])
    image = boxes([(eid, e["metrics"]) for eid, e in events.items()], BOX_METRICS, out_dir / "boxes.png")

    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES), autoescape=True,
                             trim_blocks=True, lstrip_blocks=True)
    env.filters["num"] = _num
    html = env.get_template("summary.html.j2").render(
        profile=first.get("profile"), ospf_profile=first.get("ospf_profile"),
        runs=[{"name": d.name, "rel": _rel(d, out_dir), "status": m.get("status")} for d, m in loaded],
        n_ok=len(ok), events=events, metric_names=METRICS, image=image.name if image else None,
        created=datetime.now().strftime("%Y-%m-%d %H:%M"))
    out = out_dir / "summary.html"
    out.write_text(html)
    return out


def _r(v):
    return None if v is None else round(v, 4)


def _rel(run_dir: Path, out_dir: Path) -> str:
    try:
        return str(Path("..") / run_dir.resolve().relative_to(out_dir.resolve().parent) / "report" / "index.html")
    except ValueError:
        return str(run_dir.resolve() / "report" / "index.html")


def boxes(groups: list[tuple[str, dict]], metrics: list[str], out: Path, colors: dict[str, str] | None = None,
          title: str | None = None) -> Path | None:
    """Small multiples, one per metric: a box per group (an event, or a matrix cell) with every
    run's value on top. groups = [(label, {metric: {"n", "values", ...}})]."""
    shown = [k for k in metrics if any(g[k]["n"] for _, g in groups)]
    if not shown:
        return None
    ids = [label for label, _ in groups]
    events = {label: {"metrics": g} for label, g in groups}
    color = colors or {eid: SERIES[i % len(SERIES)] for i, eid in enumerate(ids)}
    cols = min(3, len(shown))
    rows = (len(shown) + cols - 1) // cols
    fig, axes = plt.subplots(rows, cols, figsize=(4.6 * cols, 2.9 * rows), facecolor="white", squeeze=False)
    for ax in axes.flat[len(shown):]:
        ax.set_visible(False)
    for ax, k in zip(axes.flat, shown):
        data = [(i, eid, events[eid]["metrics"][k]["values"]) for i, eid in enumerate(ids)
                if events[eid]["metrics"][k]["n"]]
        bp = ax.boxplot([v for *_, v in data], positions=[i for i, *_ in data], widths=0.5, patch_artist=True,
                        showfliers=False, medianprops={"color": TEXT_2, "linewidth": 1.5})
        for patch, (_, eid, _) in zip(bp["boxes"], data):
            patch.set(facecolor=color[eid], alpha=0.25, edgecolor=color[eid])
        for i, eid, vals in data:
            n = len(vals)
            xs = [i + (j - (n - 1) / 2) * min(0.08, 0.4 / max(n, 1)) for j in range(n)]
            ax.scatter(xs, vals, s=22, color=color[eid], zorder=3, edgecolors="white", linewidths=1)
        label, unit = METRICS[k]
        ax.set_title(f"{label}" + (f", {unit}" if unit else ""), fontsize=9, color=TEXT_2, loc="left")
        ax.set_xticks(range(len(ids)), ids, fontsize=8, rotation=25 if len(ids) > 3 else 0,
                      ha="right" if len(ids) > 3 else "center")
        ax.set_xlim(-0.6, len(ids) - 0.4)
        ax.set_ylim(bottom=0)
        ax.set_facecolor(SURFACE)
        ax.grid(axis="y", color=GRID, linewidth=0.8)
        ax.tick_params(colors=TEXT_2, labelsize=8, length=0)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
    if title:
        fig.suptitle(title, fontsize=10, color=TEXT_2, x=0.01, ha="left")
    fig.tight_layout()
    fig.savefig(out, dpi=110, facecolor="white")
    plt.close(fig)
    return out
