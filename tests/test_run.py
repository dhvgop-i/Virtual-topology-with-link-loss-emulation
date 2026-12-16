"""End-to-end `labctl run` against the lab (marked `lab`; about 40 s each). Each test redeploys
the lab with the profile's OSPF profile and keeps it running afterwards."""
from __future__ import annotations

import json

import pytest
import yaml

from labctl.engine.logs import read_jsonl
from labctl.engine.run import run_profile

pytestmark = pytest.mark.lab

PROFILE = {
    "name": "e2e", "seed": 1, "ospf_profile": "tuned", "baseline": "3s", "duration": "8s", "cooldown": "3s",
    "traffic": [{"id": "probe", "type": "ping", "src": "h1", "dst": "h2", "interval": "10ms"},
                {"id": "udp1", "type": "iperf3-udp", "src": "h1", "dst": "h2", "rate": "20M"},
                {"id": "tcp1", "type": "iperf3-tcp", "src": "h1", "dst": "h2"}],
    "events": [{"id": "cut", "at": "2s", "action": "link_down", "target": "r2-r4", "duration": "3s"}],
}


def test_short_run_end_to_end(tmp_path, live_lab):
    f = tmp_path / "e2e.yaml"
    f.write_text(yaml.safe_dump(PROFILE))
    (run_dir,) = run_profile(f, out_dir=tmp_path / "runs", keep=True, topology=live_lab.topology_file,
                             echo=lambda _: None)
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["status"] == "ok"
    phases = [(e["phase"], e["event_id"]) for e in read_jsonl(run_dir / "events.jsonl")]
    assert phases == [("start", "profile"), ("trigger", "cut"), ("apply", "cut"), ("revert", "cut"),
                      ("end", "profile")]
    metrics = {(m["flow"], m["metric"]) for m in read_jsonl(run_dir / "metrics.jsonl")}
    assert {("probe", "rtt_ms"), ("udp1", "throughput_mbps"), ("udp1", "loss_pct"),
            ("tcp1", "goodput_mbps"), ("tcp1", "rtt_ms")} <= metrics
    kinds = {s["kind"] for s in read_jsonl(run_dir / "state.jsonl")}
    assert {"ospf_neighbors", "routes", "qdisc", "links"} <= kinds
    assert (run_dir / "report" / "index.html").exists() and (run_dir / "raw" / "frr-r2.log").exists()
    assert live_lab.check_baselines() == []
    for host in ("h1", "h2"):
        assert live_lab.exec(host, "pgrep", "iperf3").stdout == ""


TIMING = {
    "name": "timing", "seed": 1, "ospf_profile": "tuned", "baseline": "2s", "duration": "12s", "cooldown": "2s",
    "bandwidth_notification": True,
    "traffic": [{"id": "probe", "type": "ping", "src": "h1", "dst": "h2", "interval": "10ms"}],
    "events": [
        {"id": "cut", "at": "1s", "action": "link_down", "target": "r2-r4", "duration": "8s"},
        # r1 reroutes to r3 when r2-r4 goes down; then the microwave fades in steps.
        {"id": "fade", "when": "route_changed(r1)", "after": "cut", "action": "link_quality", "target": "r1-r3",
         "model": {"name": "step", "field": "rate_mbit", "steps": [[0, 300], [1.5, 150], [3, 50]]},
         "update": "500ms", "duration": "5s"},
        {"id": "loss", "when": "ospf_neighbor_down(r2, r4)", "action": "link_quality", "target": "r2-r3",
         "params": {"loss_pct": 1}, "duration": "2s"},
        {"id": "back", "when": "link_state(r2-r4, up)", "after": "cut", "action": "link_quality",
         "target": "r3-r4", "params": {"delay_ms": 5}, "duration": "1s"},
    ],
}


def test_timing_conditions_models_and_bandwidth_notification(tmp_path, live_lab):
    """Every apply, update and revert within 50 ms of its planned time; conditions fire
    within a poll interval (+ detection) of the change they wait for."""
    f = tmp_path / "timing.yaml"
    f.write_text(yaml.safe_dump(TIMING))
    (run_dir,) = run_profile(f, out_dir=tmp_path / "runs", keep=True, topology=live_lab.topology_file,
                             echo=lambda _: None)
    assert json.loads((run_dir / "meta.json").read_text())["status"] == "ok"
    recs = list(read_jsonl(run_dir / "events.jsonl"))
    faults = [r for r in recs if r["action"] != "scheduler"]
    assert all(r["ok"] for r in recs if r["phase"] != "skip"), [r for r in recs if not r["ok"]]
    lags = {(r["event_id"], r["action"], r["phase"]): (r["ts_actual"] - r["ts_planned"]) * 1000 for r in faults}
    assert max(lags.values()) < 50, lags
    trig = {r["event_id"]: r for r in recs if r["phase"] == "trigger"}
    assert set(trig) == {"cut", "fade", "loss", "back"}
    cut_ts = next(r["ts_actual"] for r in faults if r["event_id"] == "cut" and r["phase"] == "apply")
    revert_ts = next(r["ts_actual"] for r in faults if r["event_id"] == "cut" and r["phase"] == "revert")
    assert 0 < trig["fade"]["params"]["observed_ts"] - cut_ts < 1.0       # SPF + one routes poll
    assert 0 < trig["loss"]["params"]["observed_ts"] - cut_ts < 1.0       # carrier loss: at once
    assert 0 < trig["back"]["params"]["observed_ts"] - revert_ts < 1.5    # one links poll
    fade = [(r["phase"], r["action"], r["params"].get("rate_mbit", r["params"].get("cost")))
            for r in faults if r["event_id"] == "fade"]
    assert fade == [("apply", "link_quality", 300), ("apply", "ospf_cost", 27),
                    ("update", "link_quality", 150), ("update", "ospf_cost", 53),
                    ("update", "link_quality", 50), ("update", "ospf_cost", 160),
                    ("revert", "link_quality", 50), ("revert", "ospf_cost", 160)]
    assert live_lab.check_baselines() == []
    out = live_lab.exec("r1", "vtysh", "-c", "show running-config").stdout
    assert "ip ospf cost 20" in out


OVERLOAD = {
    "name": "overload", "seed": 1, "ospf_profile": "tuned", "baseline": "3s", "duration": "26s", "cooldown": "2s",
    "traffic": [{"id": "probe", "type": "ping", "src": "h1", "dst": "h2", "interval": "10ms"},
                {"id": "flood", "type": "iperf3-udp", "src": "h1", "dst": "h2", "rate": "60M",
                 "start": "9s", "duration": "16s"}],
    "events": [{"id": "cut-fiber", "at": "1s", "action": "link_down", "target": "r1-r2", "duration": "24s"},
               {"id": "cut-microwave", "at": "1s", "action": "link_down", "target": "r1-r3", "duration": "24s"}],
}


@pytest.mark.parametrize("priority", [True, False])
def test_control_priority_keeps_ospf_alive_under_overload(tmp_path, live_lab, priority):
    """60 Mbit/s of UDP into the 20 Mbit/s LTE path for 16 s. With the control band the r1-r5
    adjacency survives; in one shared FIFO the hellos drown and it drops (MODELS §2)."""
    from labctl.report.frrlog import read_log, significant
    f = tmp_path / "overload.yaml"
    f.write_text(yaml.safe_dump(dict(OVERLOAD, control_priority=priority)))
    (run_dir,) = run_profile(f, out_dir=tmp_path / "runs", keep=True, topology=live_lab.topology_file,
                             echo=lambda _: None)
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["status"] == "ok" and meta["control_priority"] is priority
    lo, hi = meta["traffic_start"] + 9, meta["traffic_start"] + 25
    drops = [c for r in ("r1", "r5") for c in significant(read_log(run_dir / "raw" / f"frr-{r}.log", r)[0])
             if lo <= c.ts <= hi and {c.router, c.neighbor} == {"r1", "r5"} and c.old.startswith("Full")]
    if priority:
        assert drops == []
    else:
        assert drops, "expected the r1-r5 adjacency to drop without control priority"
