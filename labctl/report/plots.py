"""The run's timeline figure: stacked panels on one time axis (seconds from the profile
start), faults drawn as shaded bands. One y-scale per panel; one colour per flow, in a
fixed order, the same in every panel."""
from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.transforms import blended_transform_factory  # noqa: E402

from .analysis import FaultWindow, LinkSeries  # noqa: E402
from .data import RunData  # noqa: E402

# Categorical slots (validated reference palette, light mode), assigned in this order.
SERIES = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"]
TEXT, TEXT_2, GRID, SURFACE = "#0b0b0b", "#52514e", "#e4e3df", "#fcfcfb"
BAND, BAND_EDGE = "#8a8984", "#52514e"


def _style(ax, ylabel: str) -> None:
    ax.set_facecolor(SURFACE)
    ax.set_ylabel(ylabel, color=TEXT_2, fontsize=9)
    ax.tick_params(colors=TEXT_2, labelsize=8, length=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)


def _bands(ax, run: RunData, windows: list[FaultWindow], end_rel: float, label: bool) -> None:
    """One band per event, from its first apply to its last revert (a model event has several
    handles: link_quality, ospf_cost, link_down); the time a model held its link down is
    shaded darker. Labels that would collide go on a second or third row."""
    spans: dict[str, list] = {}                  # event id -> [start, end, action of the first handle]
    for w in windows:
        a = run.rel(w.apply_ts)
        b = run.rel(w.revert_ts) if w.revert_ts is not None else end_rel
        s = spans.setdefault(w.event_id, [a, b, w.action])
        s[0], s[1] = min(s[0], a), max(s[1], b)
        if w.action == "link_down" and s[2] != "link_down":
            ax.axvspan(a, b, color=BAND, alpha=0.22, linewidth=0, zorder=0)
    width = end_rel - run.rel(run.meta.get("traffic_start") or run.t0)      # the x range of the figure
    row_end: list[float] = []                    # x where each label row is free again
    tr = blended_transform_factory(ax.transData, ax.transAxes)
    for event_id, (a, b, action) in sorted(spans.items(), key=lambda kv: kv[1][0]):
        ax.axvspan(a, b, color=BAND, alpha=0.13, linewidth=0, zorder=0)
        ax.axvline(a, color=BAND_EDGE, linewidth=0.8, alpha=0.6, zorder=0)
        if label:
            row = next((i for i, x in enumerate(row_end) if a >= x), len(row_end))
            text = f"{event_id} ({action})"
            if row == len(row_end):
                row_end.append(0.0)
            row_end[row] = a + width * 0.0085 * len(text)     # ~ the label's width at 8 pt
            ax.text(a, 1.02 + 0.09 * row, text, transform=tr, fontsize=8, color=TEXT,
                    rotation=0, ha="left", va="bottom", clip_on=False)
    for x in (0.0, run.meta.get("duration_s")):
        if x is not None:
            ax.axvline(x, color=TEXT_2, linewidth=0.8, linestyle=(0, (4, 3)), zorder=0)


def _varies(points: list[tuple[float, float]]) -> bool:
    return len({v for _, v in points}) > 1


def timeline(run: RunData, windows: list[FaultWindow], path: list[tuple[float, str]], out: Path,
             links: dict[str, LinkSeries] | None = None) -> Path | None:
    """Panels top to bottom: the path, what the faults set on the links (cause), then what the
    traffic felt (effect)."""
    m = run.metrics
    flows = list(run.meta.get("flows", {}))
    color = {f: SERIES[i % len(SERIES)] for i, f in enumerate(flows)}
    links = links or {}
    media = run.meta.get("media") or {}
    alias = {t: (media.get(t) or {}).get("alias", t) for t in links}
    for k, t in enumerate(links):                      # links take the slots after the flows
        color[t] = SERIES[(len(flows) + k) % len(SERIES)]
    kinds = {f: spec.get("type") for f, spec in run.meta.get("flows", {}).items()}
    udp = [f for f in flows if kinds[f] == "iperf3-udp"]
    tcp = [f for f in flows if kinds[f] == "iperf3-tcp"]
    pings = [f for f in flows if kinds[f] == "ping"]

    panels = []
    if path:
        panels.append("path")
    for field in ("rate", "loss", "cost"):              # only links whose value changed
        if any(_varies(getattr(s, field)) for s in links.values()):
            panels.append(f"link_{field}")
    if pings or tcp:
        panels.append("rtt")
    if udp:
        panels += ["udp", "udp_loss"]
    if tcp:
        panels += ["tcp", "tcp_retr"]
    if not panels:
        return None
    heights = {"path": 1.1, "link_rate": 1.2, "link_loss": 0.9, "link_cost": 0.9,
               "rtt": 1.6, "udp": 1.6, "udp_loss": 1.0, "tcp": 1.6, "tcp_retr": 1.0}
    fig, axes = plt.subplots(len(panels), 1, sharex=True, figsize=(14, 1.0 + 1.55 * sum(heights[p] for p in panels)),
                             gridspec_kw={"height_ratios": [heights[p] for p in panels]}, facecolor="white")
    axes = [axes] if len(panels) == 1 else list(axes)
    start_rel = -run.meta.get("baseline_s", 0)
    end_rel = (run.meta.get("traffic_end") or run.t0) - run.t0

    def series(flow: str, metric: str):
        s = m[(m["flow"] == flow) & (m["metric"] == metric)].sort_values("t")
        return s["t"], s["value"]

    for i, (name, ax) in enumerate(zip(panels, axes)):
        if name == "path":
            labels = sorted({p for _, p in path}, key=lambda p: (p.endswith(("x", "?")), len(p), p))
            idx = {p: k for k, p in enumerate(labels)}
            xs = [run.rel(ts) for ts, _ in path] + [end_rel]
            ys = [idx[p] for _, p in path] + [idx[path[-1][1]]]
            ax.step(xs, ys, where="post", color=SERIES[0], linewidth=2)
            ax.set_yticks(range(len(labels)), labels)
            ax.set_ylim(-0.6, len(labels) - 0.4)
            _style(ax, "h1→h2 path")
        elif name in ("link_rate", "link_loss", "link_cost"):
            field = name.removeprefix("link_")
            for t, ls in links.items():
                pts = getattr(ls, field)
                if not _varies(pts):
                    continue
                xs = [run.rel(ts) for ts, _ in pts] + [end_rel]
                ys = [v for _, v in pts] + [pts[-1][1]]
                ax.step(xs, ys, where="post", color=color[t], linewidth=2, label=alias[t])
            ax.set_ylim(bottom=0)
            _style(ax, {"rate": "link rate set,\nMbit/s", "loss": "link loss set, %", "cost": "OSPF cost"}[field])
        elif name == "rtt":
            for f in pings:
                t, v = series(f, "rtt_ms")
                ax.scatter(t, v, s=2, color=color[f], label=f"{f} (ping)", linewidths=0, rasterized=True)
                lt, _ = series(f, "lost")
                if len(lt):
                    tr = blended_transform_factory(ax.transData, ax.transAxes)
                    ax.scatter(lt, [0.03] * len(lt), transform=tr, marker="|", s=40, color=SERIES[7],
                               label=f"{f}: lost", rasterized=True)
            for f in tcp:
                t, v = series(f, "rtt_ms")
                ax.plot(t, v, color=color[f], linewidth=2, label=f"{f} (TCP sRTT)")
            ax.set_yscale("log")
            _style(ax, "RTT, ms (log)")
        elif name == "udp":
            for f in udp:
                t, v = series(f, "throughput_mbps")
                ax.plot(t, v, color=color[f], linewidth=2, label=f"{f} received")
                t, v = series(f, "sender_mbps")
                ax.plot(t, v, color=color[f], linewidth=1, linestyle=(0, (3, 2)), alpha=0.8, label=f"{f} sent")
            ax.set_ylim(bottom=0)
            _style(ax, "UDP, Mbit/s")
        elif name == "udp_loss":
            for f in udp:
                t, v = series(f, "loss_pct")
                ax.plot(t, v, color=color[f], linewidth=2, label=f"{f} loss")
            ax.set_ylim(bottom=0)
            _style(ax, "UDP loss, %")
        elif name == "tcp":
            for f in tcp:
                t, v = series(f, "goodput_mbps")
                ax.plot(t, v, color=color[f], linewidth=2, label=f"{f} goodput (received)")
                t, v = series(f, "sender_mbps")
                ax.plot(t, v, color=color[f], linewidth=1, linestyle=(0, (3, 2)), alpha=0.8, label=f"{f} sent")
            ax.set_ylim(bottom=0)
            _style(ax, "TCP, Mbit/s")
        elif name == "tcp_retr":
            for f in tcp:
                t, v = series(f, "retransmits")
                ax.bar(t, v, width=0.35, color=color[f], label=f"{f} retransmits", align="edge")
            _style(ax, "TCP retransmits\nper interval")
        _bands(ax, run, windows, end_rel, label=(i == 0))
        handles, _ = ax.get_legend_handles_labels()
        if len(handles) >= 2 or (handles and name.startswith("link_")):    # a link needs its name
            ax.legend(loc="upper left", bbox_to_anchor=(1.005, 1.0), fontsize=8, frameon=False,
                      labelcolor=TEXT_2, markerscale=3)
    axes[-1].set_xlim(start_rel, end_rel)
    axes[-1].set_xlabel("seconds from the profile start (t = 0; baseline before, cooldown after the dashed lines)",
                        color=TEXT_2, fontsize=9)
    fig.tight_layout(h_pad=0.6)
    fig.savefig(out, dpi=110, facecolor="white")
    plt.close(fig)
    return out
