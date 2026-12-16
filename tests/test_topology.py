"""Offline tests for labctl.topology: validation, names, media, netem arguments, rendering."""
from __future__ import annotations

import copy
import json
import math

import pytest
from pydantic import ValidationError

from labctl.topology import LabError, Topology, netem_args
from labctl.topology.netem import is_shaped, limit_packets


# --- validation -----------------------------------------------------------------------------
def test_reference_topology_is_valid(topo_dict):
    t = Topology.model_validate(topo_dict)
    assert len(t.routers) == 5 and len(t.links) == 7 and set(t.hosts) == {"h1", "h2"}
    assert {l.medium for l in t.links} == {"fiber", "microwave", "copper", "lte"}


def _broken(topo_dict, change):
    d = copy.deepcopy(topo_dict)
    change(d)
    with pytest.raises(ValidationError):
        Topology.model_validate(d)


@pytest.mark.parametrize("what,change", [
    ("unknown medium", lambda d: d["links"][0].update(medium="carrier-pigeon")),
    ("eth0 is management", lambda d: d["links"][0].update(a="r1:eth0")),
    ("interface used twice", lambda d: d["links"][1].update(a="r1:eth1")),
    ("self link", lambda d: d["links"][0].update(b="r1:eth9")),
    ("duplicate link", lambda d: d["links"].append({**d["links"][0], "a": "r1:eth8", "b": "r2:eth8",
                                                     "subnet": "10.9.9.0/24"})),
    ("host behind unknown router", lambda d: d["hosts"]["h1"].update(router="r9")),
    ("no default OSPF profile", lambda d: d["ospf_profiles"].pop("default")),
    ("dead <= hello", lambda d: d["ospf_profiles"]["tuned"].update(dead_s=1)),
    ("jitter without delay", lambda d: d["media"]["fiber"].update(delay_ms=0, jitter_ms=1)),
    ("bad router name", lambda d: d["routers"].append("core1")),
    ("unknown medium field", lambda d: d["media"]["fiber"].update(colour="yellow")),
])
def test_invalid_topologies_are_rejected(topo_dict, what, change):
    _broken(topo_dict, change)


# --- names ------------------------------------------------------------------------------------
def test_resolve_link_and_router(lab):
    link = lab.resolve_link("r2-r4")
    assert link.canonical == "r2:eth2<->r4:eth1"
    for name in ("r4-r2", "r2:eth2<->r4:eth1", "r4:eth1<->r2:eth2"):
        assert lab.resolve_link(name) == link
    for bad in ("r1-r4", "r1-r1", "r2:eth9<->r4:eth1"):
        with pytest.raises(KeyError):
            lab.resolve_link(bad)
    assert lab.resolve_router("r3") == "r3"
    with pytest.raises(KeyError):
        lab.resolve_router("h1")
    assert lab.container("h1") == "clab-netlab-h1"


def test_data_ifaces(lab):
    assert lab.data_ifaces("r1") == ["eth1", "eth2", "eth3", "eth4"]   # 3 links + h1's LAN
    assert lab.data_ifaces("r2") == ["eth1", "eth2", "eth3"]
    assert lab.data_ifaces("r5") == ["eth1", "eth2"]


# --- media and baselines ----------------------------------------------------------------------
def test_baselines(lab):
    assert lab.medium("r1-r2") == "fiber"
    assert lab.baseline("r1-r2") == {"delay_ms": 0.2, "jitter_ms": 0, "rate_mbit": 1000, "buffer_ms": 50}
    assert lab.baseline("r1-r5") == {"delay_ms": 30, "jitter_ms": 5, "rate_mbit": 20, "buffer_ms": 300}
    assert lab.ospf_cost("r1-r3") == 20


def test_medium_overrides(lab):
    lab.render("default", medium_overrides={"r3-r1": "wifi"})
    assert lab.medium("r1-r3") == "wifi" and lab.baseline("r1-r3")["jitter_ms"] == 1
    media = json.loads((lab.build_dir / "media.json").read_text())
    assert media["r1:eth2<->r3:eth1"] == {"alias": "r1-r3", "medium": "wifi", "overridden": True,
                                          "baseline": lab.baseline("r1-r3")}
    for bad in ({"r1-r4": "wifi"}, {"r1-r3": "plasma"}):
        with pytest.raises(LabError):
            lab.render("default", medium_overrides=bad)


def test_load_picks_up_the_deployed_state(lab_dir, lab):
    from labctl.topology import Lab
    (lab_dir / "build").mkdir(exist_ok=True)
    (lab_dir / "build" / "deployed.json").write_text(
        json.dumps({"ospf_profile": "bfd", "medium_overrides": {"r1:eth2<->r3:eth1": "wifi"}}))
    again = Lab.load(lab_dir / "topology.yaml")
    assert again.ospf_profile == "bfd" and again.medium("r1-r3") == "wifi"
    (lab_dir / "build" / "deployed.json").write_text("{not json")
    assert Lab.load(lab_dir / "topology.yaml").medium("r1-r3") == "microwave"   # stale file: ignored


# --- netem arguments --------------------------------------------------------------------------
def test_limit_packets():
    # 1000 Mbit/s x (0.2 + 50) ms / (8 x 1500 B)
    assert limit_packets(1000, 0.2, 0, 50) == math.ceil(1e9 * 0.0502 / 12000)
    assert limit_packets(None, 1, 0, 50) == 1000 and limit_packets(10, 0, 0, None) == 1000
    assert limit_packets(0.1, 0, 0, 1) == 10                     # never below 10 packets


def test_netem_args_baseline_and_explicit_resets(lab):
    args = lab.baseline_args("r1-r2")
    assert args == ["delay", "0.2ms", "rate", "1000mbit", "corrupt", "0%", "reorder", "0%", "limit", "4184"]
    # replace/change keep corrupt, reorder and rate when unmentioned, so they are always written.
    bare = netem_args(delay_ms=5)
    assert bare == ["delay", "5ms", "corrupt", "0%", "reorder", "0%", "rate", "0bit"]


def test_netem_args_faults():
    ge = netem_args(delay_ms=2, jitter_ms=1, ge={"p_pct": 2, "r_pct": 30}, rate_mbit=50, buffer_ms=100)
    assert ge[:9] == ["delay", "2ms", "1ms", "loss", "gemodel", "2%", "30%", "100%", "0%"]
    loss = netem_args(loss_pct=5, loss_corr_pct=25, corrupt_pct=1, reorder_pct=2, duplicate_pct=3, delay_ms=1)
    assert "loss 5% 25%" in " ".join(loss) and "corrupt 1%" in " ".join(loss)
    assert "reorder 2%" in " ".join(loss) and "duplicate 3%" in " ".join(loss)
    assert not is_shaped(delay_ms=0, jitter_ms=0) and is_shaped(loss_pct=1)


# --- rendering --------------------------------------------------------------------------------
@pytest.mark.parametrize("profile,hello,dead,bfd", [("default", 10, 40, False), ("tuned", 1, 3, False),
                                                     ("bfd", 1, 3, True)])
def test_render_frr_config(lab, profile, hello, dead, bfd):
    out = lab.render(profile)
    conf = (out / "r1" / "frr.conf").read_text()
    assert f"ip ospf hello-interval {hello}" in conf and f"ip ospf dead-interval {dead}" in conf
    assert ("ip ospf bfd" in conf) == bfd
    assert "ip ospf cost 10" in conf and "ip ospf cost 20" in conf and "ip ospf cost 50" in conf
    assert "description to r2 (primary, fiber, r1-r2)" in conf
    assert "interface eth4" in conf and "ip ospf passive" in conf          # h1's LAN
    assert "log file /var/log/frr/frr.log debugging" in conf
    clab = (out / "netlab.clab.yml").read_text()
    assert all(f"r{n}:" in clab for n in range(1, 6))
    assert clab.count("mtu: 1500") == 9                                   # 7 links + 2 host LANs
    assert (lab.frr_log("r1")).exists()


def test_qdisc_tree_puts_control_traffic_in_its_own_band():
    from labctl.topology.netem import CONTROL_FILTERS, build_bands
    on = build_bands("eth1", {"rate_mbit": 20, "delay_ms": 30, "jitter_ms": 5, "buffer_ms": 300}, True)
    steps = on.split(" && ")
    assert "prio bands 2 priomap " + " ".join(["1"] * 16) in steps[1]
    assert steps[2].startswith("tc qdisc add dev eth1 parent 1:1 handle 10: netem delay 30ms 5ms")
    assert "rate 0bit" in steps[2] and "limit" not in steps[2]               # no shared queue
    assert "rate 20mbit" in steps[3] and "limit" in steps[3]
    assert sum("filter add" in s for s in steps) == len(CONTROL_FILTERS)
    assert "protocol 89" in on and "dport 3784" in on and "protocol arp" in on
    off = build_bands("eth1", {"rate_mbit": 20}, False)
    assert "filter" not in off                                              # one shared FIFO
