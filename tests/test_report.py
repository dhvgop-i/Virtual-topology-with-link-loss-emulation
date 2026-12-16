"""Offline tests for labctl.report: fault windows, outages, the active path, FRR log parsing,
per-event metrics, link parameter series, the summary of repeats, and a full report built
from a synthetic run directory."""
from __future__ import annotations

import json
import shutil
from calendar import timegm
from pathlib import Path

import pandas as pd
import pytest
import yaml

from labctl.report import build_report
from labctl.report.analysis import (Outage, fault_windows, link_params, outages, outages_for, path_timeline,
                                    trace_path)
from labctl.report.frrlog import AdjChange, SpfRun, parse_line, read_log, significant
from labctl.report.metrics import Inputs, event_metrics, event_spans, path_uses
from labctl.report.summary import build_summary
from labctl.topology import Topology
from labctl.traffic.ping import Reply

REPO = Path(__file__).resolve().parent.parent


def route(iface: str) -> dict:
    return {"192.168.2.0/24": [{"selected": True, "nexthops": [{"interfaceName": iface, "active": True}]}]}


def topo() -> Topology:
    return Topology.model_validate(yaml.safe_load((REPO / "lab" / "topology.yaml").read_text()))


def event(phase, handle, ts, planned=None, ok=True, action="link_down", eid="cut"):
    return {"ts_actual": ts, "ts_planned": planned, "event_id": eid, "handle": handle, "action": action,
            "target": "r2:eth2<->r4:eth1", "params": {}, "phase": phase, "ok": ok, "error": None,
            "exec_ms": 40.0, "commands": []}


def test_fault_windows():
    evs = [event("trigger", None, 9.9, action="scheduler"), event("apply", "h1", 10.002, 10.0),
           event("update", "h1", 12.0), event("revert", "h1", 20.001, 20.0),
           event("apply", None, 30.0, 30.0, ok=False, eid="bad")]
    (w,) = fault_windows(evs)
    assert (w.apply_ts, w.revert_ts, w.updates) == (10.002, 20.001, 1)
    assert round(w.apply_lag_ms, 3) == 2 and round(w.revert_lag_ms, 3) == 1 and w.apply_exec_ms == 40


def test_outages_use_reply_timestamps():
    rs = [Reply(1.00, 1, 1), Reply(1.01, 2, 1), Reply(3.20, 40, 1), Reply(3.21, 41, 1)]
    (o,) = outages(rs)
    assert (o.start, o.end, o.lost) == (1.01, 3.20, 37) and round(o.duration, 2) == 2.19
    assert outages(rs, transmitted=43, in_flight=2) == [o]           # 2 in flight at the end: no outage
    tail = outages(rs, transmitted=60, in_flight=2)[-1]
    assert tail.end is None and tail.lost == 19
    w = fault_windows([event("apply", "h1", 1.0, 1.0), event("revert", "h1", 2.0, 2.0)])[0]
    assert outages_for(w, [o], end_ts=9).during == [o]
    w2 = fault_windows([event("apply", "h1", 0.0, 0.0), event("revert", "h1", 0.5, 0.5)])[0]
    assert outages_for(w2, [o], end_ts=9).failback == [o]


def test_trace_path():
    t = topo()
    routes = {"r1": route("eth1"), "r2": route("eth2"), "r3": route("eth2"), "r4": {}, "r5": route("eth2")}
    assert trace_path(t, routes, "r1", "r4", "192.168.2.0/24") == "r1-r2-r4"
    routes["r2"] = route("eth3")                                     # r2 -> r3 over the cross link
    assert trace_path(t, routes, "r1", "r4", "192.168.2.0/24") == "r1-r2-r3-r4"
    routes["r3"] = {}
    assert trace_path(t, routes, "r1", "r4", "192.168.2.0/24") == "r1-r2-r3 x"


def test_path_timeline():
    t = topo()
    recs = [{"ts": 1.0 + i * 0.01, "node": r, "data": route(i_f)}
            for i, (r, i_f) in enumerate([("r1", "eth1"), ("r2", "eth2"), ("r3", "eth2"), ("r4", "x"), ("r5", "eth2")])]
    recs.append({"ts": 2.0, "node": "r1", "data": route("eth2")})
    recs.append({"ts": 2.5, "node": "r1", "data": route("eth2")})
    assert path_timeline(t, recs, "h1", "h2") == [(1.04, "r1-r2-r4"), (2.0, "r1-r3-r4")]


FRR_LOG = """\
2026/12/09 22:27:02.588 OSPF: [Y05P2-YJVXY] AdjChg: Nbr 10.255.0.4, NbrIP 10.0.24.4 (default) on eth2:10.0.24.2: Full -> Deleted (KillNbr)
2026/12/09 22:27:02.600 OSPF: [P43T9-HM2M6] SPF: Timer (SPF calculation expire)
2026/12/09 22:27:02.601 OSPF: [HRX11-4AW3M] SPF Processing Time(usecs): 469
2026/12/09 22:27:02.601 OSPF: [GWR1S-5R9KH] Reason(s) for SPF: R
2026/12/09 22:27:12.588 OSPF: [Y05P2-YJVXY] AdjChg: Nbr 10.255.0.4, NbrIP 10.0.24.4 (default) on eth2:10.0.24.2: Init -> ExStart (2-WayReceived)
2026/12/09 22:27:12.589 OSPF: [Y05P2-YJVXY] AdjChg: Nbr 10.255.0.4, NbrIP 10.0.24.4 (default) on eth2:10.0.24.2: Exchange -> Full (ExchangeDone)
not a log line
"""


def test_frr_log(tmp_path):
    ln = parse_line("2026/12/09 22:27:12.590 OSPF: [P43T9-HM2M6] SPF: Timer (SPF calculation expire)")
    assert ln.ts == timegm((2026, 12, 9, 22, 27, 12, 0, 0, 0)) + 0.59 and ln.msgid == "P43T9-HM2M6"
    f = tmp_path / "frr-r2.log"
    f.write_text(FRR_LOG)
    adj, spf = read_log(f, "r2")
    assert len(adj) == 3 and [c.new for c in significant(adj)] == ["Deleted", "Full"]
    assert adj[0].neighbor == "r4" and adj[0].iface == "eth2" and adj[0].reason == "KillNbr"
    assert len(spf) == 1 and spf[0].usecs == 469 and spf[0].reason == "R"


def test_report_from_a_synthetic_run(tmp_path):
    d = tmp_path / "run"
    (d / "raw").mkdir(parents=True)
    (d / "lab").mkdir()
    shutil.copy(REPO / "lab" / "topology.yaml", d / "lab" / "topology.yaml")
    t0 = 1000.0
    media = {"r1:eth1<->r2:eth1": {"alias": "r1-r2", "medium": "fiber", "overridden": False,
                                    "baseline": {"rate_mbit": 1000, "delay_ms": 0.2, "jitter_ms": 0, "buffer_ms": 50}}}
    meta = {"profile": "synthetic", "description": "test", "seed": 1, "ospf_profile": "tuned", "status": "ok",
            "baseline_s": 2, "duration_s": 6, "cooldown_s": 2, "host": "test", "git": {"commit": None, "dirty": None},
            "media": media, "started": t0 - 5, "traffic_start": t0 - 2, "t0": t0, "t_end": t0 + 6,
            "traffic_end": t0 + 8, "collector": {"r1/routes": {"samples": 10, "skipped": 1}},
            "flows": {"probe": {"type": "ping", "src": "h1", "dst": "h2", "interval": 0.1, "replies": 90, "lost": 5},
                      "udp1": {"type": "iperf3-udp", "src": "h1", "dst": "h2", "rate": 5e7, "attempts": 1, "errors": []},
                      "tcp1": {"type": "iperf3-tcp", "src": "h1", "dst": "h2", "attempts": 2, "errors": ["x"]}}}
    (d / "meta.json").write_text(json.dumps(meta))
    evs = [event("apply", "h1", t0 + 2, t0 + 2), event("revert", "h1", t0 + 4, t0 + 4)]
    (d / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evs))
    lines, seq = [], 0
    for i in range(100):
        ts = t0 - 2 + i * 0.1
        seq += 1
        if not (t0 + 2 <= ts < t0 + 2.5):
            lines.append(f"[{ts:.6f}] 64 bytes from 192.168.2.10: icmp_seq={seq} ttl=61 time=1.0 ms")
    (d / "raw" / "ping-probe.txt").write_text("\n".join(lines) + "\n")
    metrics = []
    for i in range(20):
        ts = t0 - 2 + i * 0.5
        metrics += [{"ts": ts, "source": "iperf3-udp", "flow": "udp1", "metric": m, "value": v}
                    for m, v in (("throughput_mbps", 50), ("sender_mbps", 50), ("loss_pct", 0))]
        metrics += [{"ts": ts, "source": "iperf3-tcp", "flow": "tcp1", "metric": m, "value": v}
                    for m, v in (("goodput_mbps", 900), ("sender_mbps", 910), ("retransmits", i % 3),
                                 ("rtt_ms", 20), ("cwnd_kb", 100))]
    (d / "metrics.jsonl").write_text("".join(json.dumps(m) + "\n" for m in metrics))
    states = [{"ts": t0 - 1 + i * 0.01, "node": r, "kind": "routes", "data": route(f)}
              for i, (r, f) in enumerate([("r1", "eth1"), ("r2", "eth2"), ("r3", "eth2"), ("r4", "x"), ("r5", "eth2")])]
    states.append({"ts": t0 + 2.1, "node": "r1", "kind": "routes", "data": route("eth2")})
    (d / "state.jsonl").write_text("".join(json.dumps(s) + "\n" for s in states))
    (d / "raw" / "frr-r2.log").write_text(FRR_LOG)

    out = build_report(d)
    html = out.read_text()
    assert (d / "report" / "timeline.png").stat().st_size > 10_000
    assert "r1-r3-r4" in html and "synthetic" in html and "link_down" in html
    assert "Outage while active" in html and "probes lost" in html
    assert "Routing reaction per event" in html and "Blind spot" in html
    m = json.loads((d / "report" / "metrics.json").read_text())
    cut = m["events"]["cut"]
    assert cut["outage_max_s"] == pytest.approx(0.6) and cut["tcp_drop_pct"] == 0
    assert m["status"] == "ok" and cut["action"] == "link_down"


def test_path_timeline_dates_a_change_by_the_first_spf_on_the_path():
    t = topo()
    def round_(ts, r1):
        return [{"ts": ts + i * 0.01, "node": r, "data": route(f)} for i, (r, f) in
                enumerate([("r1", r1), ("r2", "eth2"), ("r3", "eth2"), ("r4", "x"), ("r5", "eth2")])]
    recs = round_(1.0, "eth1") + round_(1.5, "eth1") + round_(2.0, "eth2")
    # SPF runs ended at 1.2 (before the previous round: not it), 1.58 on r5 (not on either path),
    # 1.62 on r3 and 1.70 on r1.
    spf = [("r1", 1.2), ("r5", 1.58), ("r3", 1.62), ("r1", 1.70)]
    assert path_timeline(t, recs, "h1", "h2", spf_ends=spf) == [(1.04, "r1-r2-r4"), (1.62, "r1-r3-r4")]
    assert path_timeline(t, recs, "h1", "h2", spf_ends=spf[:2])[-1] == (2.04, "r1-r3-r4")    # none that counts


def test_path_uses():
    assert path_uses("r1-r2*-r4", "r2:eth2<->r4:eth1") and not path_uses("r1-r3-r4", "r2:eth2<->r4:eth1")
    assert path_uses("r1-r3-r4", "r3") and not path_uses("r1-r3 x", "r4:eth2<->r3:eth2")
    assert not path_uses(None, "r3")


def test_event_spans_group_a_model_events_handles():
    evs = [event("apply", "h1", 1.0, 1.0, action="link_quality", eid="rain"),
           event("apply", "h2", 1.1, None, action="ospf_cost", eid="rain"),
           event("apply", "h3", 3.0, 3.0, action="link_down", eid="rain"),
           event("revert", "h3", 4.0, 4.0, action="link_down", eid="rain"),
           event("revert", "h1", 5.0, 5.0, action="link_quality", eid="rain"),
           event("revert", "h2", 5.1, None, action="ospf_cost", eid="rain")]
    (s,) = event_spans(fault_windows(evs))
    assert (s.action, s.apply_ts, s.revert_ts, len(s.windows)) == ("link_quality", 1.0, 5.1, 3)


def silent_failure_inputs() -> Inputs:
    """A link_silent on r2-r4 from t=10 to 60 with default timers: dead interval at 49, reroute,
    TCP back only at 66.5 (RTO backoff), the path back to r2-r4 at 61.5."""
    rows = []
    for k in range(1, 161):                       # 0.5 s intervals ending at 0.5 ... 80
        end = k * 0.5
        rows.append({"ts": end, "flow": "udp1", "metric": "loss_pct", "value": 100.0 if 10 < end <= 49.5 else 0.0})
        rows.append({"ts": end, "flow": "udp1", "metric": "jitter_ms", "value": 0.3})
        good = 900.0 if end <= 10 or end > 68 else (0.0 if end <= 66.5 else 300.0)
        rows.append({"ts": end, "flow": "tcp1", "metric": "goodput_mbps", "value": good})
        rows.append({"ts": end, "flow": "tcp1", "metric": "retransmits", "value": 1.0 if 10 < end <= 67 else 0.0})
    flows = {"probe": {"type": "ping"}, "udp1": {"type": "iperf3-udp", "interval": 0.5},
             "tcp1": {"type": "iperf3-tcp", "interval": 0.5}}
    return Inputs(adjacency=[AdjChange(49.0, "r2", "r4", "eth2", "Full", "Deleted", "InactivityTimer")],
                  spf=[SpfRun(49.01, "r2", 400, "R")],
                  path=[(0.0, "r1-r2-r4"), (49.1, "r1-r3-r4"), (61.5, "r1-r2-r4")],
                  outages=[Outage(10.0, 49.1, 3900)], metrics=pd.DataFrame(rows), flows=flows, end_ts=80.0)


def test_event_metrics_of_a_silent_failure():
    evs = [event("apply", "h1", 10.0, 10.0, action="link_silent"), event("revert", "h1", 60.0, 60.0, action="link_silent")]
    (span,) = event_spans(fault_windows(evs))
    m = event_metrics(span, silent_failure_inputs())
    approx = {"active_s": 50, "adj_down_s": 39, "spf_s": 39.01, "reroute_s": 39.1, "outage_max_s": 39.1,
              "restored_s": 39.1, "lost_probes": 3900, "path_back_s": 1.5, "udp_bad_s": 39.5,
              "blind_udp_s": 39.0,                 # 49.0-49.5 is lost too, but already rerouted
              "tcp_pre_mbps": 900, "tcp_lag_s": 17.4, "tcp_recovered_s": 8.5, "tcp_retransmits": 100}   # while active only
    for k, v in approx.items():
        assert m[k] == pytest.approx(v), k
    assert m["blind_tcp_s"] == pytest.approx(39.0) and m["failback_outage_s"] is None
    assert m["tcp_drop_pct"] == 100 and m["udp_jitter_ms"] == pytest.approx(0.3)


def test_link_params():
    target = "r1:eth2<->r3:eth1"
    def ev(phase, ts, action, **params):
        return {"ts_actual": ts, "action": action, "target": target, "phase": phase, "ok": True, "params": params}
    evs = [ev("apply", 1.0, "link_quality", rate_mbit=100, loss_pct=2), ev("apply", 1.1, "ospf_cost", cost=80),
           ev("update", 2.0, "link_quality", rate_mbit=50, loss_pct=2), ev("apply", 3.0, "link_down"),
           ev("revert", 4.0, "link_down"), ev("revert", 5.0, "link_quality", rate_mbit=50),
           ev("revert", 5.1, "ospf_cost", cost=80), {**ev("apply", 6.0, "link_quality", rate_mbit=1), "ok": False}]
    s = link_params(evs, {target: {"rate_mbit": 400}}, {target: 20}, start_ts=0.0)[target]
    assert [v for _, v in s.rate] == [400, 100, 100, 50, 0, 50, 400, 400]
    assert [v for _, v in s.loss][:3] == [0, 2, 2] and s.loss[-1][1] == 0
    assert s.cost == [(0.0, 20), (1.1, 80), (5.1, 20)]


def test_summary_of_repeats(tmp_path):
    for i, (status, outage) in enumerate([("ok", 0.04), ("ok", 0.05), ("ok", 0.06), ("failed", 9.0)]):
        d = tmp_path / f"run-{i}" / "report"
        d.mkdir(parents=True)
        (d / "metrics.json").write_text(json.dumps({"profile": "p", "ospf_profile": "tuned", "status": status,
            "events": {"cut": {"action": "link_down", "target": "r2-r4", "outage_max_s": outage, "tcp_lag_s": None}}}))
    out = build_summary(sorted(tmp_path.glob("run-*")), tmp_path / "summary")
    data = json.loads((tmp_path / "summary" / "summary.json").read_text())
    s = data["events"]["cut"]["metrics"]["outage_max_s"]
    assert s["n"] == 3 and s["mean"] == pytest.approx(0.05) and s["sd"] == pytest.approx(0.01)
    assert data["events"]["cut"]["metrics"]["tcp_lag_s"]["n"] == 0
    assert data["excluded"] == [["run-3", "failed"]] and data["events"]["cut"]["runs"] == 3
    assert "0.050" in out.read_text() and (tmp_path / "summary" / "boxes.png").exists()
    assert "outage_max_s" in (tmp_path / "summary" / "summary.csv").read_text()
