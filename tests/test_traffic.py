"""Offline tests for labctl.traffic and labctl.collect: parsing ping and iperf3 output and
framing the collectors' output (fixtures are real lines captured on the lab)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from labctl.collect.state import BEGIN, END, POLLS, Framer, poll_script
from labctl.engine.schema import Profile
from labctl.traffic.iperf import (IperfFlow, UdpLoss, tcp_client_samples, tcp_server_samples,
                                  udp_client_samples, udp_server_samples)
from labctl.traffic.ping import PingAccounting, Reply, parse_reply, parse_transmitted

DATA = Path(__file__).parent / "data"


def fixture(name: str) -> dict:
    return json.loads((DATA / f"iperf3-{name}-interval.json").read_text())


# --- ping ---------------------------------------------------------------------------------------
def test_parse_ping_lines():
    r = parse_reply("[1796854745.291058] 64 bytes from 192.168.2.10: icmp_seq=17 ttl=61 time=0.908 ms")
    assert r == Reply(1796854745.291058, 17, 0.908) and r.sent == pytest.approx(1796854745.29015)
    assert parse_reply("From 10.0.12.1 icmp_seq=3 Destination Host Unreachable") is None
    assert parse_transmitted("38 packets transmitted, 38 received, 0% packet loss, time 492ms") == 38


def test_ping_accounting_interpolates_lost_probes():
    out = []
    acct = PingAccounting(lambda ts, m, v: out.append((m, round(ts, 4), v)), 0.01, started=100.0)
    acct.reply(Reply(100.002, 1, 2.0))            # sent 100.000
    acct.reply(Reply(100.512, 4, 2.0))            # sent 100.510: seq 2 and 3 lost in between
    acct.reply(Reply(100.512, 4, 2.0))            # duplicate: no new losses
    lost = [ts for m, ts, _ in out if m == "lost"]
    assert lost == [100.17, 100.34]
    assert acct.lost == 2 and acct.replies == 3
    acct.finish(transmitted=200, stopped=102.5)   # probes after the last reply
    late = [ts for m, ts, _ in out if m == "lost"][2:]
    # sent at 100.51 + k*0.01; only those sent more than 1 s before the stop count
    assert late[0] == pytest.approx(100.52) and late[-1] < 101.5 and acct.lost == 2 + len(late)


def test_no_reply_at_all():
    out = []
    acct = PingAccounting(lambda ts, m, v: out.append(m), 0.2, started=10.0)
    acct.finish(transmitted=8, stopped=11.6)
    assert out.count("lost") == 3                 # sent at 10.0, 10.2, 10.4; the rest in flight


# --- iperf3 -------------------------------------------------------------------------------------
def test_udp_samples():
    server = dict(udp_server_samples(fixture("udp1-server")))
    assert set(server) == {"throughput_mbps", "jitter_ms"}
    assert 45 < server["throughput_mbps"] < 55
    assert set(dict(udp_client_samples(fixture("udp1-client")))) == {"sender_mbps"}
    silent = {"event": "interval", "data": {"sum": {"bits_per_second": 0, "packets": 0, "lost_packets": 0}}}
    assert udp_server_samples(silent) == [("throughput_mbps", 0.0)]      # no jitter without packets


def test_udp_loss_pairs_sender_and_receiver_intervals():
    out = []
    loss = UdpLoss(0.5, lambda ts, m, v: out.append((ts, round(v, 2))))
    def iv(start, packets, lost=0):
        return {"event": "interval", "data": {"sum": {"start": start, "packets": packets, "lost_packets": lost}}}
    loss.client(iv(0.0, 100), 1.0)
    loss.server(iv(0.0003, 100), 1.01)                # same interval, server clock slightly off
    loss.server(iv(0.5, 0), 1.51)                     # outage: nothing arrives...
    loss.client(iv(0.5, 100), 1.5)
    loss.client(iv(1.0, 100), 2.0)
    loss.server(iv(1.0, 900, 850), 2.01)              # ...iperf3 books the gap here: 50 received
    assert out == [(1.01, 0.0), (1.51, 100.0), (2.01, 50.0)]
    assert udp_server_samples({"event": "start", "data": {}}) == []


def test_tcp_samples():
    client = dict(tcp_client_samples(fixture("tcp1-client")))
    assert set(client) == {"sender_mbps", "retransmits", "cwnd_kb", "rtt_ms"}
    assert 1 < client["rtt_ms"] < 100 and client["cwnd_kb"] > 10
    assert set(dict(tcp_server_samples(fixture("tcp1-server")))) == {"goodput_mbps"}
    two = fixture("tcp1-client")
    two["data"]["streams"] = [dict(two["data"]["streams"][0], snd_cwnd=1024, rtt=1000),
                              dict(two["data"]["streams"][0], snd_cwnd=3072, rtt=3000)]
    s = dict(tcp_client_samples(two))
    assert s["cwnd_kb"] == 4 and s["rtt_ms"] == 2


def test_iperf_commands(lab):
    p = Profile.model_validate({"name": "x", "duration": "10s", "traffic": [
        {"id": "u", "type": "iperf3-udp", "src": "h1", "dst": "h2", "rate": "50M", "length": 1200},
        {"id": "t", "type": "iperf3-tcp", "src": "h1", "dst": "h2", "streams": 4, "congestion": "bbr"}]})
    u = IperfFlow(p.traffic[0], lab, None, Path("/tmp"), 0, 10, 5201)
    assert " ".join(u.client_argv(9.5)).endswith("-u -b 50000000 -l 1200")
    assert "-t 9.5" in " ".join(u.client_argv(9.5)) and "--json-stream" in u.client_argv(9.5)
    t = IperfFlow(p.traffic[1], lab, None, Path("/tmp"), 0, 10, 5202)
    assert " ".join(t.client_argv(5)).endswith("-P 4 -C bbr")
    assert t.server_argv()[:5] == ["iperf3", "-s", "-1", "-p", "5202"]


# --- collector framing --------------------------------------------------------------------------
def test_framer():
    f = Framer()
    lines = ["noise", BEGIN, "{", '  "a": 1', "}", "", f"{END} 0", BEGIN, f"{END} 124"]
    got = [r for line in lines if (r := f.feed(line)) is not None]
    assert got[0][0] == 0 and json.loads(got[0][1]) == {"a": 1}
    assert got[1] == (124, "")                    # timed out (busybox timeout: 124/143)


def test_poll_script_quotes_and_reports_the_command_status():
    s = poll_script(POLLS[0].argv)
    assert "timeout 2 vtysh -d ospfd -c 'show ip ospf neighbor json'" in s
    assert "rc=$?" in s and '$rc"' in s
