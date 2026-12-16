"""`labctl matrix experiments/<name>.yaml`: run every (profile, variant, OSPF profile) cell of an
experiment `repeat` times and compare the cells (docs/CONTRACTS.md, section 12).

    name: blind-spot
    description: ...
    repeat: 3
    ospf: [tuned]                        # OSPF profiles (default: each profile's own)
    profiles: [profiles/wifi-walk-away-and-back.yaml, profiles/microwave-rain-fade.yaml]
    variants:                            # optional; default: one variant "base", the profile as it is
      - {name: bn-off, set: {bandwidth_notification: false}}
      - {name: bn-on, set: {bandwidth_notification: true}}
      - {name: bbr, tcp_congestion: bbr} # every iperf3-tcp flow

Output: runs/<stamp>-matrix-<name>/ with the variant profiles (profiles/), every run
(runs/), matrix.json (the plan and each run's outcome: the resume state), and the comparison
(labctl.report.matrix). Runs are ordered so the lab is deployed once per (OSPF profile, media)
and reused while every baseline is back in force; repeats are interleaved across cells, so a
drift of the machine over hours spreads over all cells. An interrupted matrix continues with
`--resume DIR`: finished runs are kept, failed ones are tried again.
"""
from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ..topology import Lab
from .run import RunError, run_once
from .schema import Profile, ProfileError, load_profile
from .validate import check_against_lab


class Variant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    set: dict = Field(default_factory=dict)              # top-level profile fields
    tcp_congestion: str | None = None


class Experiment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    description: str = ""
    repeat: int = Field(3, ge=1)
    ospf: list[str] | None = None
    profiles: list[str] = Field(min_length=1)
    variants: list[Variant] = Field(default_factory=lambda: [Variant(name="base")])


def load_experiment(path: str | Path) -> Experiment:
    try:
        return Experiment.model_validate(yaml.safe_load(Path(path).read_text()))
    except Exception as e:
        raise ProfileError(f"{path}: {e}") from None


def variant_profile(data: dict, v: Variant) -> dict:
    d = copy.deepcopy(data)
    d.update(copy.deepcopy(v.set))
    if v.tcp_congestion:
        for t in d.get("traffic", []):
            if t.get("type") == "iperf3-tcp":
                t["congestion"] = v.tcp_congestion
    if v.name != "base":
        d["name"] = f"{d['name']}--{v.name}"
    return d


def plan(exp: Experiment, exp_dir: Path, out: Path, lab: Lab) -> list[dict]:
    """Write the variant profiles, check them all, and return the cells (without repeats)."""
    (out / "profiles").mkdir(parents=True, exist_ok=True)
    cells, problems = [], []
    for ppath in exp.profiles:
        src = Path(ppath) if Path(ppath).is_absolute() or Path(ppath).exists() else exp_dir / ppath
        data = yaml.safe_load(src.read_text())
        for v in exp.variants:
            d = variant_profile(data, v)
            f = out / "profiles" / f"{d['name']}.yaml"
            f.write_text(f"# {exp.name}: {src.name}, variant {v.name}\n" + yaml.safe_dump(d, sort_keys=False))
            try:
                prof = load_profile(f)
            except ProfileError as e:
                problems.append(str(e))
                continue
            for ospf in exp.ospf or [prof.ospf_profile or "default"]:
                for p in check_against_lab(prof, lab, ospf):
                    problems.append(f"{f.name} ({ospf}): {p}")
                cells.append({"key": f"{data['name']}|{v.name}|{ospf}", "profile": data["name"], "variant": v.name,
                              "ospf": ospf, "file": str(f), "overrides": prof.medium_overrides,
                              "control_priority": prof.control_priority})
    if problems:
        raise ProfileError("experiment does not validate:\n  " + "\n  ".join(problems))
    return cells


def order(cells: list[dict], repeat: int) -> list[tuple[dict, int]]:
    """Grouped by (OSPF profile, media) so the lab is deployed once per group; inside a group,
    repeat 1 of every cell, then repeat 2, ..."""
    groups: dict[tuple, list[dict]] = {}
    for c in cells:
        groups.setdefault((c["ospf"], json.dumps(c["overrides"], sort_keys=True), c.get("control_priority")),
                          []).append(c)
    return [(c, r) for g in groups.values() for r in range(1, repeat + 1) for c in g]


def run_matrix(exp_path: str | Path, *, out_dir: str | Path = "runs", resume: str | Path | None = None,
               topology: str | Path = "lab/topology.yaml", echo: Callable[[str], None] = print) -> Path:
    exp = load_experiment(exp_path)
    lab = Lab.load(topology)
    if resume is not None:
        out = Path(resume)
        state = json.loads((out / "matrix.json").read_text())
    else:
        out = Path(out_dir) / f"{datetime.now():%Y%m%d-%H%M%S}-matrix-{exp.name}"
        out.mkdir(parents=True)
        state = {"experiment": exp.model_dump(), "source": str(exp_path), "started": time.time(), "runs": []}
    cells = plan(exp, Path(exp_path).parent, out, lab)
    state["cells"] = cells
    todo = order(cells, exp.repeat)
    done = {(r["key"], r["repeat"]) for r in state["runs"] if r["status"] == "ok"}
    state["runs"] = [r for r in state["runs"] if r["status"] == "ok"]        # failed ones run again
    pending = [(c, i) for c, i in todo if (c["key"], i) not in done]
    echo(f"matrix {exp.name}: {len(cells)} cells x {exp.repeat} = {len(todo)} runs, {len(pending)} to do -> {out}")
    _save(out, state)
    t_start, last_ok = time.time(), True
    try:
        for k, (cell, i) in enumerate(pending, 1):
            nxt = pending[k] if k < len(pending) else None
            same_next = nxt is not None and all(nxt[0].get(k) == cell.get(k)
                                                for k in ("ospf", "overrides", "control_priority"))
            eta = (time.time() - t_start) / (k - 1) * (len(pending) - k + 1) if k > 1 else None
            echo(f"--- [{k}/{len(pending)}] {cell['key']} repeat {i}"
                 + (f" (about {eta / 60:.0f} min left)" if eta else ""))
            prof = load_profile(cell["file"])
            check_against_lab(prof, lab, cell["ospf"])
            entry = {"key": cell["key"], "repeat": i, "started": time.time()}
            try:
                d = run_once(prof, Path(cell["file"]), lab, ospf=cell["ospf"], out_dir=out / "runs", index=i,
                             keep=same_next, report=True, echo=echo, reuse=last_ok)
                entry.update(status="ok", dir=str(d.relative_to(out)))
                last_ok = True
            except RunError as e:
                entry.update(status="failed", error=str(e),
                             dir=str(e.run_dir.relative_to(out)) if e.run_dir else None)
                last_ok = False                   # redeploy before the next run
            state["runs"].append(entry)
            _save(out, state)
    finally:
        state["ended"] = time.time()
        _save(out, state)
    from ..report.matrix import build_matrix_report
    echo(f"comparison: {build_matrix_report(out)}")
    return out


def _save(out: Path, state: dict) -> None:
    tmp = out / "matrix.json.tmp"
    tmp.write_text(json.dumps(state, indent=2, default=str) + "\n")
    tmp.replace(out / "matrix.json")
