"""Offline tests for labctl matrix: variants, the plan, the run order, and the comparison
built from synthetic runs (no lab)."""
from __future__ import annotations

import json

import yaml

from labctl.engine.matrix import Experiment, Variant, order, plan, variant_profile
from labctl.report.matrix import build_matrix_report

PROFILE = {"name": "p", "duration": "10s", "ospf_profile": "tuned",
           "traffic": [{"id": "t", "type": "iperf3-tcp", "src": "h1", "dst": "h2"}],
           "events": [{"id": "cut", "at": "1s", "action": "link_down", "target": "r2-r4", "duration": "2s"}]}


def test_variant_profile():
    d = variant_profile(PROFILE, Variant(name="bbr", tcp_congestion="bbr", set={"bandwidth_notification": True}))
    assert d["name"] == "p--bbr" and d["traffic"][0]["congestion"] == "bbr" and d["bandwidth_notification"]
    assert "congestion" not in PROFILE["traffic"][0]                       # the original is untouched
    assert variant_profile(PROFILE, Variant(name="base"))["name"] == "p"


def test_plan_and_order(tmp_path, lab):
    (tmp_path / "p.yaml").write_text(yaml.safe_dump(PROFILE))
    q = dict(PROFILE, name="q", medium_overrides={"r1-r3": "wifi"})
    (tmp_path / "q.yaml").write_text(yaml.safe_dump(q))
    exp = Experiment(name="e", repeat=2, ospf=["tuned", "bfd"], profiles=["p.yaml", "q.yaml"],
                     variants=[Variant(name="a"), Variant(name="b", set={"bandwidth_notification": True})])
    cells = plan(exp, tmp_path, tmp_path / "out", lab)
    assert len(cells) == 8 and len(list((tmp_path / "out" / "profiles").glob("*.yaml"))) == 4
    seq = order(cells, 2)
    assert len(seq) == 16
    # Deployments: one per (OSPF profile, media) group -> 4 groups, each run without a break.
    groups = [(c["ospf"], json.dumps(c["overrides"])) for c, _ in seq]
    assert sum(1 for a, b in zip(groups, groups[1:]) if a != b) == 3
    first = seq[:4]                                                         # tuned, no overrides
    assert [r for _, r in first] == [1, 1, 2, 2]                            # repeats interleaved


def test_matrix_report(tmp_path):
    out = tmp_path / "m"
    cells = [{"key": f"p|base|{o}", "profile": "p", "variant": "base", "ospf": o, "file": "x", "overrides": {}}
             for o in ("default", "tuned")]
    runs = []
    for c, values in zip(cells, ([39.0, 38.5, 39.4], [2.9, 3.1, 3.0])):
        for i, v in enumerate(values, 1):
            d = out / "runs" / f"{c['ospf']}-{i}" / "report"
            d.mkdir(parents=True)
            (d / "metrics.json").write_text(json.dumps({"status": "ok", "events": {
                "silent": {"action": "link_silent", "target": "r2-r4", "outage_max_s": v, "blind_udp_s": v - 0.1}}}))
            runs.append({"key": c["key"], "repeat": i, "status": "ok", "dir": f"runs/{c['ospf']}-{i}"})
    runs.append({"key": cells[1]["key"], "repeat": 4, "status": "failed", "dir": None})
    (out / "matrix.json").write_text(json.dumps({"experiment": {"name": "detect", "repeat": 3, "ospf": ["default", "tuned"],
        "variants": [{"name": "base"}]}, "started": 0, "ended": 3600, "cells": cells, "runs": runs}))
    html = build_matrix_report(out).read_text()
    assert "38.967 ± 0.451" in html and "3.000 ± 0.100" in html and "1 run(s) failed" in html
    rows = (out / "matrix.csv").read_text().splitlines()
    assert rows[0].startswith("profile,variant,ospf,event") and any("tuned,silent,link_silent,outage_max_s" in r for r in rows)
    assert (out / "boxes-p--silent.png").exists()
