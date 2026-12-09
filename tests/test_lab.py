"""Integration tests against the deployed lab. Not run by default:

    python -m labctl.topology deploy --ospf tuned
    .venv/bin/python -m pytest -m lab

Every test leaves the lab as it found it (baselines in force, converged).
"""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from labctl.faults import FaultInjector

pytestmark = pytest.mark.lab


class Log:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


def with_injector(lab, scenario):
    """Run `scenario(inj)`; whatever happens, revert everything and check the lab is clean."""
    async def go():
        inj = FaultInjector(lab, Log())
        try:
            return await scenario(inj)
        finally:
            await inj.revert_all()
    result = asyncio.run(go())
    assert lab.check_baselines() == []
    return result


def ospf_cost(lab, router, iface):
    out = lab.exec(router, "vtysh", "-d", "ospfd", "-c", f"show ip ospf interface {iface}").stdout
    return int(re.search(r"Cost: (\d+)", out).group(1))


def test_lab_is_clean_and_converged(live_lab):
    assert live_lab.check_baselines() == []
    live_lab.wait_converged(60)
    assert live_lab.ping("h1", "h2")


def test_link_quality_update_and_revert(live_lab):
    async def scenario(inj):
        h = await inj.apply("link_quality", "r1-r3", {"loss_pct": 3, "delay_ms": 7})
        q = live_lab.link_qdisc("r1", "eth2")["options"]
        assert q["loss-random"]["loss"] == pytest.approx(0.03, abs=1e-3)
        assert q["delay"]["delay"] == pytest.approx(0.007)
        await inj.update(h, {"loss_pct": None, "corrupt_pct": 1})
        q = live_lab.link_qdisc("r3", "eth1")["options"]
        assert not (q.get("loss-random") or {}).get("loss") and q["corrupt"]["corrupt"] == pytest.approx(0.01, abs=1e-3)
        await inj.revert(h)
        assert live_lab.check_baselines() == []
    with_injector(live_lab, scenario)


def test_link_silent_keeps_carrier(live_lab):
    async def scenario(inj):
        await inj.apply("link_silent", "r2-r3")
        state = json.loads(live_lab.exec("r2", "ip", "-j", "link", "show", "eth3").stdout)[0]
        assert "LOWER_UP" in state["flags"]
        assert not live_lab.ping("r2", "10.0.23.3")
    with_injector(live_lab, scenario)


def test_ospf_cost_and_revert(live_lab):
    async def scenario(inj):
        h = await inj.apply("ospf_cost", "r1-r2", {"cost": 200})
        assert ospf_cost(live_lab, "r1", "eth1") == ospf_cost(live_lab, "r2", "eth1") == 200
        await inj.update(h, {"cost": 30})
        assert ospf_cost(live_lab, "r2", "eth1") == 30
        await inj.revert(h)
        assert ospf_cost(live_lab, "r1", "eth1") == 10
    with_injector(live_lab, scenario)


def test_daemon_freeze_resumes_the_same_process(live_lab):
    pid = live_lab.exec("r3", "pidof", "ospfd").stdout.strip()

    async def scenario(inj):
        h = await inj.apply("daemon_freeze", "r3", {"daemon": "ospfd"})
        state = live_lab.exec("r3", "sh", "-c", f"grep State /proc/{pid}/status").stdout
        assert "stopped" in state
        await inj.revert(h)
    with_injector(live_lab, scenario)
    assert live_lab.exec("r3", "pidof", "ospfd").stdout.strip() == pid
    live_lab.wait_converged(60)


def test_node_freeze_is_a_black_hole(live_lab):
    async def scenario(inj):
        await inj.apply("node_freeze", "r5")
        assert not live_lab.ping("r1", "10.0.15.5")
    with_injector(live_lab, scenario)
    assert "ingress" not in live_lab.exec("r5", "tc", "qdisc", "show").stdout
    live_lab.wait_converged(60)


def test_link_flap_ends_with_the_link_up(live_lab):
    async def scenario(inj):
        h = await inj.apply("link_flap", "r2-r3", {"down_s": 0.3, "up_s": 0.3, "count": 2})
        await asyncio.wait_for(h.finished.wait(), 10)
        assert sum(r["phase"] == "update" and r["ok"] for r in inj.log.records) == 4
    with_injector(live_lab, scenario)
    assert live_lab.exec("r2", "cat", "/sys/class/net/eth3/operstate").stdout.strip() == "up"
    live_lab.wait_converged(60)


def test_bbr_is_available(live_lab):
    live_lab.ensure_congestion_control("bbr")
    live_lab.exec("h2", "sh", "-c", "iperf3 -s -1 -D")
    out = live_lab.exec("h1", "iperf3", "-c", str(live_lab.hosts["h2"].address.ip), "-t", "1", "-C", "bbr", "-J",
                        timeout=30).stdout
    assert json.loads(out)["end"]["sender_tcp_congestion"] == "bbr"
