"""Loading a run directory."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yaml

from ..engine.logs import read_jsonl
from ..topology import Topology
from ..traffic.ping import Reply, read_replies


@dataclass
class RunData:
    dir: Path
    meta: dict
    events: list[dict]
    metrics: pd.DataFrame          # ts, source, flow, metric, value, t (seconds from t0)
    topo: Topology | None
    ping: dict[str, tuple[list[Reply], int | None]]

    @property
    def t0(self) -> float:
        return self.meta.get("t0") or self.meta.get("started") or 0.0

    @property
    def t_end(self) -> float | None:
        return self.meta.get("t_end")

    def rel(self, ts: float | None) -> float | None:
        return None if ts is None else ts - self.t0

    def route_records(self):
        """`routes` records of state.jsonl, in time order (streamed: the file can be large)."""
        path = self.dir / "state.jsonl"
        if not path.exists():
            return []
        recs = [r for r in read_jsonl(path) if r.get("kind") == "routes"]
        recs.sort(key=lambda r: r["ts"])
        return recs


def load_run(run_dir: str | Path) -> RunData:
    d = Path(run_dir)
    meta = json.loads((d / "meta.json").read_text())
    events = list(read_jsonl(d / "events.jsonl")) if (d / "events.jsonl").exists() else []
    if (d / "metrics.jsonl").exists():
        metrics = pd.DataFrame(read_jsonl(d / "metrics.jsonl"))
    else:
        metrics = pd.DataFrame()
    if metrics.empty:
        metrics = pd.DataFrame(columns=["ts", "source", "flow", "metric", "value"])
    t0 = meta.get("t0") or meta.get("started") or 0.0
    metrics["t"] = metrics["ts"] - t0
    topo = None
    topo_file = d / "lab" / "topology.yaml"
    if topo_file.exists():
        topo = Topology.model_validate(yaml.safe_load(topo_file.read_text()))
    ping = {p.stem.removeprefix("ping-"): read_replies(p) for p in sorted((d / "raw").glob("ping-*.txt"))}
    return RunData(d, meta, events, metrics, topo, ping)
