"""Offline tests for labctl.faults: planners on a temp copy of the lab, and the injector with a
fake command runner (no Docker)."""
from __future__ import annotations

import asyncio

import pytest

from labctl.faults import FaultError, FaultInjector
from labctl.faults.actions import PLANNERS, UPDATERS, Cmd


def argv(cmds):
    return [" ".join(c.argv) for c in cmds]


# --- planners ---------------------------------------------------------------------------------
def test_link_quality_is_absolute_and_baseline_relative(lab):
    plan = PLANNERS["link_quality"](lab, "r1-r3", {"loss_pct": 2, "delay_ms": 10})
    assert plan.params == {"delay_ms": 10, "jitter_ms": 0, "rate_mbit": 400, "buffer_ms": 50,
                           "loss_pct": 2, "direction": "both"}
    # One `sh -c` per link end sets both bands: data (full parameters) and control (no rate).
    data, ctrl = plan.apply[0].argv[2].split(" && ")
    assert plan.apply[0].argv[:2] == ("sh", "-c")
    assert data.startswith("tc qdisc change dev eth2 parent 1:2 handle 20: netem delay 10ms loss 2% rate 400mbit")
    assert ctrl.startswith("tc qdisc change dev eth2 parent 1:1 handle 10: netem delay 10ms loss 2%")
    assert "400mbit" not in ctrl and "limit" not in ctrl
    base = " ".join(lab.baseline_args("r1-r3"))
    assert [c.argv[2].split(" && ")[0] for c in plan.revert] == [
        f"tc qdisc change dev {i} parent 1:2 handle 20: netem {base}" for i in ("eth2", "eth1")]
    one_way = PLANNERS["link_quality"](lab, "r1-r3", {"loss_pct": 2, "direction": "a2b"})
    assert [c.node for c in one_way.apply] == ["r1"]


@pytest.mark.parametrize("params", [{"loss_pct": 101}, {"rate_mbit": 0}, {"nope": 1},
                                    {"loss_pct": 1, "ge": {"p_pct": 1, "r_pct": 10}},
                                    {"direction": "sideways"}])
def test_link_quality_rejects_bad_params(lab, params):
    with pytest.raises(FaultError):
        PLANNERS["link_quality"](lab, "r1-r3", params)


def test_unknown_targets(lab):
    with pytest.raises(FaultError):
        PLANNERS["link_down"](lab, "r1-r4", None)
    for action in ("node_freeze", "node_reboot", "daemon_freeze"):
        with pytest.raises(FaultError):
            PLANNERS[action](lab, "h1", None)


def test_update_link_quality_merges_and_resets(lab):
    plan = PLANNERS["link_quality"](lab, "r1-r2", {"loss_pct": 2, "delay_ms": 10})
    given, eff, cmds = UPDATERS["link_quality"](lab, plan, {"delay_ms": None, "rate_mbit": 100})
    assert given == {"loss_pct": 2, "rate_mbit": 100, "direction": "both"}
    assert eff["delay_ms"] == 0.2 and eff["rate_mbit"] == 100 and eff["loss_pct"] == 2
    assert all("tc qdisc change" in c.argv[2] and "rate 100mbit" in c.argv[2] for c in cmds)
    plan.given = given
    given, eff, _ = UPDATERS["link_quality"](lab, plan, {"ge": {"p_pct": 1, "r_pct": 20}})
    assert "loss_pct" not in given and eff["ge"]["p_pct"] == 1          # ge replaces loss_pct
    with pytest.raises(FaultError):
        UPDATERS["link_quality"](lab, plan, {"direction": "a2b"})


def test_link_silent_keeps_the_baseline(lab):
    plan = PLANNERS["link_silent"](lab, "r1-r5", None)
    assert plan.params["loss_pct"] == 100 and plan.params["delay_ms"] == 30 and plan.params["rate_mbit"] == 20
    assert "loss 100%" in argv(plan.apply)[0]


def test_ospf_cost(lab):
    plan = PLANNERS["ospf_cost"](lab, "r1-r3", {"cost": 200})
    assert argv(plan.apply)[0] == "vtysh -d ospfd -c configure terminal -c interface eth2 -c ip ospf cost 200"
    assert all(a.endswith("ip ospf cost 20") for a in argv(plan.revert))     # configured cost
    _, eff, cmds = UPDATERS["ospf_cost"](lab, plan, {"cost": 30})
    assert eff["cost"] == 30 and len(cmds) == 2
    with pytest.raises(FaultError):
        PLANNERS["ospf_cost"](lab, "r1-r3", {"cost": 0})


def test_node_and_daemon_plans(lab):
    freeze = PLANNERS["node_freeze"](lab, "r1", None)
    assert freeze.apply[-1].host and freeze.apply[-1].argv == ("docker", "pause", "clab-netlab-r1")
    assert len(freeze.apply) == len(freeze.revert) == 5                     # 4 data ifaces + pause
    daemons = PLANNERS["daemon_freeze"](lab, "r2", {"daemon": ["ospfd", "bfdd", "ospfd"]})
    assert daemons.params == {"daemon": ["ospfd", "bfdd"]}
    assert "watchfrr" in argv(daemons.apply)[0]                             # frozen first
    with pytest.raises(FaultError):
        PLANNERS["daemon_freeze"](lab, "r2", {"daemon": "staticd"})
    reboot = PLANNERS["node_reboot"](lab, "r2", {"down_s": 3})
    assert reboot.body is not None and ("r2", "node") in reboot.locks
    assert {l for l, m in reboot.locks if m == "admin"} == {l.canonical for l in lab.topo.links_of("r2")}


# --- injector with a fake runner --------------------------------------------------------------
class Log:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class FakeInjector(FaultInjector):
    """Records commands instead of running them; fails any command containing `fail_on`."""

    def __init__(self, lab, fail_on=None):
        self.ran, self.fail_on = [], fail_on
        super().__init__(lab, Log())

    async def _run(self, cmd: Cmd) -> None:
        self.ran.append(" ".join(cmd.argv))
        if self.fail_on and self.fail_on in " ".join(cmd.argv):
            raise FaultError(f"{cmd.node}: failed on purpose")


def run(coro):
    return asyncio.run(coro)


def test_apply_revert_and_logging(lab):
    async def go():
        inj = FakeInjector(lab)
        h = await inj.apply("link_down", "r2-r4", event_id="cut", ts_planned=123.0)
        assert h.target == "r2:eth2<->r4:eth1" and inj.ran == ["ip link set eth2 down"]
        await inj.revert(h)
        await inj.revert(h)                                  # idempotent
        assert inj.ran[-1] == "ip link set eth2 up" and len(inj.ran) == 2
        phases = [(r["phase"], r["ok"], r["event_id"]) for r in inj.log.records]
        assert phases == [("apply", True, "cut"), ("revert", True, "cut")]
        assert inj.log.records[0]["ts_planned"] == 123.0
        assert inj.log.records[0]["commands"] == ["docker exec clab-netlab-r2 ip link set eth2 down"]
        assert h.finished.is_set()
    run(go())


def test_locks(lab):
    async def go():
        inj = FakeInjector(lab)
        h = await inj.apply("link_quality", "r1-r2", {"loss_pct": 1})
        with pytest.raises(FaultError, match="already has an active netem fault"):
            await inj.apply("link_silent", "r2-r1")
        await inj.apply("link_down", "r1-r2")                # other mechanism: allowed
        with pytest.raises(FaultError, match="admin"):
            await inj.apply("node_reboot", "r2")             # takes r1-r2 down too
        await inj.revert_all()
        assert inj.active == []
        await inj.apply("link_silent", "r1-r2")              # free again
        assert inj.log.records[1]["ok"] is False
    run(go())


def test_rollback_undoes_in_reverse_order(lab):
    async def go():
        inj = FakeInjector(lab, fail_on="eth3 ingress")      # third interface of node_freeze fails
        with pytest.raises(FaultError, match="failed on purpose"):
            await inj.apply("node_freeze", "r1")
        assert "(rolled back)" in inj.log.records[-1]["error"] and not inj.log.records[-1]["ok"]
        undone = inj.ran[3:]
        assert undone == ["tc qdisc del dev eth2 ingress", "tc qdisc del dev eth1 ingress"]
        assert inj.active == []
    run(go())


def test_revert_is_an_undo_stack(lab):
    async def go():
        inj = FakeInjector(lab)
        h = await inj.apply("node_freeze", "r2")
        inj.ran.clear()
        await inj.revert(h)
        assert inj.ran[0] == "docker unpause clab-netlab-r2"   # before anything is exec'd inside
        assert inj.ran[1:] == [f"tc qdisc del dev eth{i} ingress" for i in (3, 2, 1)]
    run(go())


def test_update_rules(lab):
    async def go():
        inj = FakeInjector(lab)
        h = await inj.apply("link_down", "r1-r2")
        with pytest.raises(FaultError, match="does not support update"):
            await inj.update(h, {})
        q = await inj.apply("link_quality", "r1-r3", {"loss_pct": 1})
        await inj.update(q, {"loss_pct": 3})
        assert q.params["loss_pct"] == 3 and inj.log.records[-1]["phase"] == "update"
        await inj.revert(q)
        with pytest.raises(FaultError, match="no longer active"):
            await inj.update(q, {"loss_pct": 4})
    run(go())


def test_link_flap_runs_and_completes(lab):
    async def go():
        inj = FakeInjector(lab)
        h = await inj.apply("link_flap", "r2-r3", {"down_s": 0.1, "up_s": [0.1, 0.2], "count": 2, "seed": 5})
        await asyncio.wait_for(h.finished.wait(), 5)
        assert inj.ran == ["ip link set eth3 down", "ip link set eth3 up"] * 2 + ["ip link set eth3 up"]
        steps = [r["params"] for r in inj.log.records if r["phase"] == "update"]
        assert [s["link"] for s in steps] == ["down", "up", "down", "up"] and steps[-1]["hold_s"] is None
        assert inj.log.records[-1]["phase"] == "revert" and not h.active
        return [s["hold_s"] for s in steps]

    assert run(go()) == run(go())                            # same seed, same schedule


def test_link_flap_stops_on_revert(lab):
    async def go():
        inj = FakeInjector(lab)
        h = await inj.apply("link_flap", "r2-r3", {"down_s": 0.3, "up_s": 0.3})
        await asyncio.sleep(0.45)
        await inj.revert(h)
        n = len(inj.ran)
        await asyncio.sleep(0.4)
        assert len(inj.ran) == n and inj.ran[-1] == "ip link set eth3 up"
        assert [r["phase"] for r in inj.log.records].count("revert") == 1
    run(go())


def test_node_reboot_boots_by_itself(lab):
    async def go():
        inj = FakeInjector(lab)
        h = await inj.apply("node_reboot", "r2", {"down_s": 0.2})
        assert inj.ran[-1].startswith("sh -c kill -TERM")
        await asyncio.wait_for(h.finished.wait(), 5)
        boot = inj.ran[6:]
        assert boot[1].endswith("kill -CONT $pids") and boot[2:5] == [f"ip link set eth{i} up" for i in (3, 2, 1)]
        assert "vtysh -d ospfd" in boot[-1]                   # waits for ospfd, re-enables SPF logging
    run(go())


def test_real_runner_times_out():
    async def go():
        inj = FaultInjector.__new__(FaultInjector)
        inj.lab = None
        with pytest.raises(FaultError, match="timed out"):
            await inj._run(Cmd("host", ("sleep", "5"), host=True, timeout_s=0.2))
    run(go())
