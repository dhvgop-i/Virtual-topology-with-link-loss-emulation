"""Offline tests for labctl.engine: units, the profile schema, validation against the
topology, `when:` conditions, and the scheduler (plain, model and bandwidth-notification
events, conditions) with a recording fake injector (no Docker)."""
from __future__ import annotations

import asyncio
import copy
import time
from pathlib import Path

import pytest
import yaml

from labctl import models
from labctl.engine import ProfileError, check_against_lab, load_profile
from labctl.engine.conditions import Watch, parse_condition
from labctl.engine.scheduler import Scheduler
from labctl.engine.schema import Event, Profile
from pydantic import ValidationError
from labctl.engine.units import parse_duration, parse_rate
from labctl.faults import FaultError, FaultInjector
from labctl.faults.actions import Cmd
from labctl.models import notified_cost
from labctl.models.base import Model, Spec

REPO = Path(__file__).resolve().parent.parent

EXAMPLE = {
    "name": "example", "seed": 3, "duration": "60s", "baseline": "5s", "cooldown": "5s",
    "traffic": [
        {"id": "probe", "type": "ping", "src": "h1", "dst": "h2", "interval": "10ms"},
        {"id": "udp1", "type": "iperf3-udp", "src": "h1", "dst": "h2", "rate": "50M"},
        {"id": "tcp1", "type": "iperf3-tcp", "src": "h1", "dst": "h2", "streams": 2, "congestion": "bbr",
         "start": "5s", "duration": "20s"},
    ],
    "events": [
        {"id": "cut", "at": "10s", "action": "link_down", "target": "r2-r4", "duration": "10s"},
        {"id": "rain", "after": "cut", "delay": "2s", "action": "link_quality", "target": "r1-r3",
         "params": {"rate_mbit": 100}},
        {"id": "flap", "at": "30s", "action": "link_flap", "target": "r2-r3", "params": {"down_s": 1, "up_s": 1, "count": 2}},
    ],
}


def profile(**changes) -> Profile:
    d = copy.deepcopy(EXAMPLE)
    d.update(changes)
    return Profile.model_validate(d)


# --- units --------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,seconds", [("500ms", 0.5), ("20s", 20), ("2m", 120), ("1.5s", 1.5), (0, 0)])
def test_parse_duration(text, seconds):
    assert parse_duration(text) == pytest.approx(seconds)


@pytest.mark.parametrize("bad", ["20", "20 sec", "-1s", 5, "s"])
def test_parse_duration_rejects(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


def test_parse_rate():
    assert parse_rate("50M") == 50e6 and parse_rate("500K") == 5e5 and parse_rate("1G") == 1e9
    assert parse_rate("2.5m") == 2.5e6
    with pytest.raises(ValueError):
        parse_rate("fast")


# --- schema -------------------------------------------------------------------------------------
def test_example_profile():
    p = profile()
    assert p.duration == 60 and p.total_s == 70
    assert p.flow_window(p.traffic[0]) == (0, 70)            # default: the whole run
    assert p.flow_window(p.traffic[2]) == (5, 20)
    assert [e.anchor for e in p.events] == ["at", "after", "at"]
    assert p.event_seed("flap") == profile().event_seed("flap") != p.event_seed("cut")


def test_shipped_profiles_are_valid(lab):
    for path in sorted((REPO / "profiles").glob("*.yaml")):
        p = load_profile(path)
        assert check_against_lab(p, lab) == [], path


@pytest.mark.parametrize("what,change", [
    ("two anchors", lambda d: d["events"][0].update(after="rain")),
    ("no anchor", lambda d: d["events"][0].pop("at")),
    ("unknown after", lambda d: d["events"][1].update(after="nope")),
    ("self after", lambda d: d["events"][1].update(after="rain")),
    ("cycle", lambda d: (d["events"][0].pop("at"), d["events"][0].update(after="rain"))),
    ("delay without after", lambda d: d["events"][0].update(delay="1s")),
    ("params and model", lambda d: d["events"][1].update(model={"name": "ramp"})),
    ("model on another action", lambda d: d["events"][0].update(model={"name": "ramp"})),
    ("at after the end", lambda d: d["events"][0].update(at="60s")),
    ("duplicate event id", lambda d: d["events"].append(dict(d["events"][0]))),
    ("duplicate flow id", lambda d: d["traffic"].append(dict(d["traffic"][0]))),
    ("unknown traffic type", lambda d: d["traffic"][0].update(type="netflix")),
    ("unknown field", lambda d: d.update(colour="red")),
    ("duration without unit", lambda d: d.update(duration=60)),
    ("same src and dst", lambda d: d["traffic"][0].update(dst="h1")),
    ("udp without rate", lambda d: d["traffic"][1].pop("rate")),
    ("bad congestion control", lambda d: d["traffic"][2].update(congestion="vegas")),
])
def test_bad_profiles_are_rejected(tmp_path, what, change):
    d = copy.deepcopy(EXAMPLE)
    change(d)
    f = tmp_path / "p.yaml"
    f.write_text(yaml.safe_dump(d))
    with pytest.raises(ProfileError):
        load_profile(f)


def test_check_against_lab(lab):
    assert check_against_lab(profile(), lab) == []
    p = profile()
    p.events[0].target = "r1-r4"                    # no such link
    p.events[2].params = {"down_s": -1, "up_s": 1}           # bad params, caught by the planner
    p.traffic[0].dst = "r2"                         # traffic only between hosts
    problems = check_against_lab(p, lab, ospf_profile="fast")
    assert len(problems) == 4 and any("OSPF profile" in x for x in problems)


def test_model_events_are_checked_with_the_overridden_medium(lab):
    p = profile(medium_overrides={"r1-r3": "wifi"})
    p.events[1].params = None
    p.events[1].model = {"name": "wifi_distance", "waypoints": [[0, 5], [10, 60]]}
    assert check_against_lab(p, lab) == []
    assert lab.medium("r1-r3") == "wifi"
    p.events[1].model = {"name": "wifi_distance"}       # no waypoints
    assert any("model" in x for x in check_against_lab(p, lab))


def test_overlapping_events_on_one_link_are_rejected(lab):
    p = profile()
    p.events[1].after, p.events[1].delay, p.events[1].at = None, 0.0, 5.0     # rain: at 5s, no end
    assert check_against_lab(p, lab) == []                                    # cut and rain: other links
    p.events[1].target = "r2-r4"                    # link_quality vs link_down: different mechanisms
    assert check_against_lab(p, lab) == []
    p.events[2].target, p.events[2].at = "r2-r4", 15.0                       # flap during the cut
    problems = check_against_lab(p, lab)
    assert len(problems) == 1 and "cut and flap overlap" in problems[0]
    p.events[2].at = 20.0                                                    # right after the cut
    assert check_against_lab(p, lab) == []


# --- conditions ---------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["route_changed(r1)", " ospf_neighbor_down( r1 , r2 ) ", "link_state(r2-r4, up)"])
def test_parse_condition(text):
    assert parse_condition(text).name in text


@pytest.mark.parametrize("bad", ["route_changed", "route_changed()", "route_changed(r1, r2)",
                                 "link_state(r2-r4, flapping)", "bgp_down(r1)", "ospf_neighbor_down(r1)"])
def test_parse_condition_rejects(bad):
    with pytest.raises(ValueError):
        parse_condition(bad)
    with pytest.raises(ValidationError):
        Event.model_validate({"id": "x", "when": bad, "action": "link_down", "target": "r1-r2"})


def test_conditions_are_checked_against_the_lab(lab):
    def problems(when):
        p = profile()
        p.events[2].at, p.events[2].when = None, when
        return check_against_lab(p, lab)
    assert problems("route_changed(r1)") == []
    assert problems("ospf_neighbor_down(r1, r5)") == []
    assert "no such router" in problems("route_changed(r9)")[0]
    assert "share no link" in problems("ospf_neighbor_down(r1, r4)")[0]
    assert "no such link" in problems("link_state(r1-r4, down)")[0]


def routes(*hops):
    """`show ip route ospf json` for 192.168.2.0/24 via the given interfaces."""
    return {"192.168.2.0/24": [{"selected": True, "nexthops": [
        {"interfaceName": i, "ip": f"10.0.0.{n}", "active": True} for n, i in enumerate(hops)]}]}


def neighbors(*rids):
    return {"neighbors": {rid: [{"nbrState": "Full/-"}] for rid in rids}}


def links(**state):
    return [{"ifname": i, "operstate": s} for i, s in state.items()]


def test_route_changed_compares_with_the_last_sample_before_arming(lab):
    latest = {("r1", "routes"): (9.8, routes("eth1"))}
    w = Watch(parse_condition("route_changed(r1)"), lab, 10.0, latest)
    latest[("r1", "routes")] = (10.1, routes("eth2"))       # the reroute, 100 ms after arming
    ts, detail = w.check(latest)
    assert ts == 10.1 and detail == "192.168.2.0/24: eth1 -> eth2"
    # No sample before arming: the first one is the reference.
    latest = {}
    w = Watch(parse_condition("route_changed(r1)"), lab, 10.0, latest)
    latest[("r1", "routes")] = (10.2, routes("eth1"))
    assert w.check(latest) is None
    latest[("r1", "routes")] = (10.7, routes("eth1"))       # same next hops
    assert w.check(latest) is None
    latest[("r1", "routes")] = (11.2, {})                   # route withdrawn
    assert w.check(latest)[1] == "192.168.2.0/24: eth1 -> none"


def test_level_conditions_need_a_sample_after_arming(lab):
    latest = {("r1", "ospf_neighbors"): (9.9, neighbors("10.255.0.3"))}       # r2 already missing
    w = Watch(parse_condition("ospf_neighbor_down(r1, r2)"), lab, 10.0, latest)
    assert w.check(latest) is None                                           # stale sample
    latest[("r1", "ospf_neighbors")] = (10.4, neighbors("10.255.0.2", "10.255.0.3"))
    assert w.check(latest) is None
    latest[("r1", "ospf_neighbors")] = (10.9, {"neighbors": {"10.255.0.2": [{"nbrState": "Init/-"}]}})
    assert w.check(latest) == (10.9, "r1 has no Full adjacency with r2")

    down = Watch(parse_condition("link_state(r2-r4, down)"), lab, 10.0, {})
    up = Watch(parse_condition("link_state(r2-r4, up)"), lab, 10.0, {})
    latest = {("r2", "links"): (10.5, links(eth2="UP"))}
    assert down.check(latest) is None and up.check(latest) is None          # r4 not sampled yet
    latest[("r4", "links")] = (10.6, links(eth1="LOWERLAYERDOWN"))
    assert down.check(latest) == (10.6, "r4:eth1 is not UP") and up.check(latest) is None
    latest[("r4", "links")] = (11.6, links(eth1="UP"))
    assert up.check(latest) == (11.6, "both ends UP")


def test_notified_cost():
    assert notified_cost(400, 20, 400) == 20               # full rate: the configured cost
    assert notified_cost(100, 20, 400) == 80
    assert notified_cost(0.001, 20, 400) == 65535
    assert notified_cost(100, 20, None) == models.cost_for_rate(100) == 100


# --- scheduler ----------------------------------------------------------------------------------
class Log:
    def __init__(self):
        self.records = []

    def write(self, record):
        self.records.append(record)


class FakeInjector(FaultInjector):
    def __init__(self, lab, fail_on=None):
        self.ran, self.fail_on = [], fail_on
        super().__init__(lab, Log())

    async def _run(self, cmd: Cmd) -> None:
        self.ran.append(" ".join(cmd.argv))
        if self.fail_on and self.fail_on in " ".join(cmd.argv):
            raise FaultError("failed on purpose")


def scaled(d: dict, factor: float) -> dict:
    """The same profile with every time divided by `factor` (fast tests)."""
    def conv(v):
        return f"{parse_duration(v) / factor:g}s"
    d = copy.deepcopy(d)
    d["traffic"] = []                             # the scheduler doesn't run traffic
    for k in ("duration", "baseline", "cooldown"):
        d[k] = conv(d[k])
    for e in d["events"]:
        for k in ("at", "delay", "duration"):
            if k in e:
                e[k] = conv(e[k])
    return d


def play(lab, d, fail_on=None, factor=100):
    p = Profile.model_validate(scaled(d, factor))
    inj = FakeInjector(lab, fail_on)

    async def go():
        t0 = time.time() + 0.05
        await Scheduler(p, inj, inj.log, t0).run()
        return t0
    t0 = asyncio.run(go())
    return inj, inj.log.records, t0


def test_scheduler_order_and_timing(lab):
    d = copy.deepcopy(EXAMPLE)
    d["events"] = d["events"][:2]
    inj, recs, t0 = play(lab, d)
    seq = [(r["phase"], r["event_id"]) for r in recs]
    assert seq == [("start", "profile"), ("trigger", "cut"), ("apply", "cut"), ("trigger", "rain"),
                   ("apply", "rain"), ("revert", "cut"), ("revert", "rain"), ("end", "profile")]
    by = {(r["phase"], r["event_id"]): r for r in recs}
    assert by["apply", "cut"]["ts_planned"] == pytest.approx(t0 + 0.1)
    assert by["revert", "cut"]["ts_planned"] == pytest.approx(t0 + 0.2)
    assert by["revert", "rain"]["ts_planned"] == pytest.approx(t0 + 0.6)     # profile end
    # `after`: planned from the moment cut's apply returned, plus the delay.
    assert by["apply", "rain"]["ts_planned"] == pytest.approx(by["apply", "cut"]["ts_actual"] + 0.02, abs=0.01)
    lags = [r["ts_actual"] - r["ts_planned"] for r in recs if r["ts_planned"] is not None]
    assert max(lags) < 0.05
    assert by["trigger", "cut"]["target"] == "r2:eth2<->r4:eth1"
    assert inj.active == []


def test_failed_apply_skips_dependants(lab):
    d = copy.deepcopy(EXAMPLE)
    d["events"] = d["events"][:2]
    inj, recs, _ = play(lab, d, fail_on="eth2 down")
    skip = [r for r in recs if r["phase"] == "skip"]
    assert len(skip) == 1 and skip[0]["event_id"] == "rain" and not skip[0]["ok"]
    assert [r for r in recs if r["phase"] == "apply"][0]["ok"] is False
    assert inj.ran == ["ip link set eth2 down"]


def test_events_after_the_end_are_skipped_and_link_flap_gets_a_seed(lab):
    d = copy.deepcopy(EXAMPLE)
    d["events"] = [{"id": "late", "after": "flap", "delay": "100s", "action": "link_down", "target": "r1-r2"},
                   {"id": "flap", "at": "1s", "action": "link_flap", "target": "r2-r3",
                    "params": {"down_s": 0.2, "up_s": 0.2}}]
    inj, recs, _ = play(lab, d, factor=20)
    flap = next(r for r in recs if r["phase"] == "apply" and r["event_id"] == "flap")
    assert flap["params"]["seed"] == Profile.model_validate(d).event_seed("flap")
    assert any(r["phase"] == "skip" and r["event_id"] == "late" for r in recs)
    assert inj.ran[-1] == "ip link set eth3 up" and inj.active == []


def test_cancelled_scheduler_leaves_cleanup_to_revert_all(lab):
    p = Profile.model_validate(scaled(EXAMPLE, 10))
    inj = FakeInjector(lab)

    async def go():
        task = asyncio.create_task(Scheduler(p, inj, inj.log, time.time()).run())
        await asyncio.sleep(1.1)              # cut applied at 1 s
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert len(inj.active) == 1
        await inj.revert_all()
        assert inj.active == []
    asyncio.run(go())


# --- model events, bandwidth notification, conditions -------------------------------------------
class _BlipSpec(Spec):
    pass


class Blip(Model):
    """rate 100 until 0.15 s, the link down from 0.15 to 0.25 s, then rate 50 until 0.4 s."""

    name = "blip"
    spec_class = _BlipSpec

    def __init__(self, spec, seed, baseline):
        super().__init__(spec, seed, baseline)
        self.duration = 0.4

    def params_at(self, t):
        if t < 0.15:
            return {"rate_mbit": 100.0, "link": "up"}
        return {"rate_mbit": 50.0, "link": "down" if t < 0.25 else "up"}

    def next_change(self, t):
        return next((c for c in (0.15, 0.25) if c > t), None)


def model_profile(**changes) -> dict:
    d = {"name": "m", "duration": "1s", "baseline": "0s", "cooldown": "0s",
         "events": [{"id": "fade", "at": "0.1s", "action": "link_quality", "target": "r1-r3",
                     "model": {"name": "blip"}, "update": "0.1s"}]}
    d.update(changes)
    return d


def run_profile_offline(lab, d, state=None):
    p = Profile.model_validate(d)
    inj = FakeInjector(lab)

    async def go():
        t0 = time.time() + 0.05
        await Scheduler(p, inj, inj.log, t0, state=state).run()
        return t0
    return inj, inj.log.records, asyncio.run(go())


def fault_lines(recs):
    return [(r["phase"], r["action"], r["ts_planned"]) for r in recs if r["action"] != "scheduler"]


def test_model_event_samples_on_the_grid_and_at_every_change(lab, monkeypatch):
    monkeypatch.setitem(models.MODELS, "blip", Blip)
    inj, recs, t0 = run_profile_offline(lab, model_profile())
    got = [(ph, a, round(ts - t0 - 0.1, 3)) for ph, a, ts in fault_lines(recs)]
    assert got == [
        ("apply", "link_quality", 0.0),            # first sample
        ("update", "link_quality", 0.15),          # next_change: rate 50 ...
        ("apply", "link_down", 0.15),              # ... and the link down, as its own handle
        ("revert", "link_down", 0.25),             # next_change: up again
        # 0.1, 0.2, 0.3 on the grid change nothing: no lines
        ("revert", "link_quality", 0.4),           # the model's duration
    ]
    upd = next(r for r in recs if r["phase"] == "update")
    assert upd["params"]["rate_mbit"] == 50 and all(r["ok"] for r in recs)
    lags = [r["ts_actual"] - r["ts_planned"] for r in recs if r["ts_planned"] is not None]
    assert max(lags) < 0.05 and inj.active == []


def test_model_event_without_end_is_reverted_at_the_profile_end(lab, monkeypatch):
    monkeypatch.setitem(models.MODELS, "blip", Blip)
    monkeypatch.setattr(Blip, "__init__", Model.__init__)          # duration None
    d = model_profile(duration="0.5s")
    inj, recs, t0 = run_profile_offline(lab, d)
    assert [l[:2] for l in fault_lines(recs)] == [("apply", "link_quality"), ("update", "link_quality"),
                                                  ("apply", "link_down"), ("revert", "link_down"),
                                                  ("revert", "link_quality")]
    assert fault_lines(recs)[-1][2] == pytest.approx(t0 + 0.5)
    assert inj.active == []


def test_bandwidth_notification_follows_the_rate(lab, monkeypatch):
    monkeypatch.setitem(models.MODELS, "blip", Blip)
    inj, recs, t0 = run_profile_offline(lab, model_profile(bandwidth_notification=True))
    cost = [(r["phase"], r["params"].get("cost")) for r in recs if r["action"] == "ospf_cost"]
    # microwave r1-r3: 400 Mbit/s at cost 20 -> 100 Mbit/s: 80, 50 Mbit/s: 160; reverted at the end
    assert cost == [("apply", 80), ("update", 160), ("revert", 160)]
    assert "vtysh -d ospfd -c configure terminal -c interface eth2 -c ip ospf cost 20" in inj.ran[-4:]
    # A params event gets the same treatment; one at the baseline rate needs no cost change.
    d = model_profile(bandwidth_notification=True)
    d["events"][0].update(model=None, params={"rate_mbit": 200}, duration="0.2s")
    del d["events"][0]["model"], d["events"][0]["update"]
    inj, recs, _ = run_profile_offline(lab, d)
    assert [(r["phase"], r["action"]) for r in recs if r["action"] != "scheduler"] == [
        ("apply", "link_quality"), ("apply", "ospf_cost"), ("revert", "link_quality"), ("revert", "ospf_cost")]
    d["events"][0]["params"] = {"loss_pct": 5}
    inj, recs, _ = run_profile_offline(lab, d)
    assert not any(r["action"] == "ospf_cost" for r in recs)


class FakeState:
    def __init__(self):
        self.latest, self._new = {}, asyncio.Event()

    def record(self, ts, node, kind, data):
        self.latest[(node, kind)] = (ts, data)
        self._new.set()
        self._new = asyncio.Event()

    def sample_event(self):
        return self._new


def test_when_condition_triggers_on_the_sample_that_shows_it(lab):
    d = {"name": "w", "duration": "1s", "baseline": "0s", "cooldown": "0s", "events": [
        {"id": "cut", "at": "0.1s", "action": "link_down", "target": "r2-r4"},
        {"id": "react", "when": "route_changed(r1)", "after": "cut", "action": "node_freeze", "target": "r3",
         "duration": "0.2s"},
        {"id": "never", "when": "ospf_neighbor_down(r1, r5)", "action": "link_down", "target": "r1-r2"}]}
    p = Profile.model_validate(d)
    inj, state = FakeInjector(lab), FakeState()

    async def go():
        t0 = time.time() + 0.05
        state.record(t0, "r1", "routes", routes("eth1"))
        sched = asyncio.create_task(Scheduler(p, inj, inj.log, t0, state=state).run())
        for k in range(1, 8):                                  # polls every 0.1 s
            await asyncio.sleep(max(0.0, t0 + 0.1 * k + 0.02 - time.time()))
            state.record(time.time(), "r1", "routes", routes("eth2" if k >= 3 else "eth1"))
            state.record(time.time(), "r1", "ospf_neighbors", neighbors("10.255.0.2", "10.255.0.5"))
        await sched
        return t0
    t0 = asyncio.run(go())
    recs = inj.log.records
    trig = next(r for r in recs if r["phase"] == "trigger" and r["event_id"] == "react")
    assert trig["params"]["condition"] == "route_changed(r1)"
    assert trig["params"]["observed_ts"] == pytest.approx(t0 + 0.32, abs=0.02)
    assert trig["ts_actual"] - trig["params"]["observed_ts"] < 0.02
    freeze = [(r["phase"], round(r["ts_planned"] - trig["ts_planned"], 3)) for r in recs if r["event_id"] == "react"
              and r["action"] == "node_freeze"]
    assert freeze == [("apply", 0.0), ("revert", 0.2)]
    skip = next(r for r in recs if r["event_id"] == "never")
    assert skip["phase"] == "skip" and "never held" in skip["error"]
    assert inj.active == []


def test_when_needs_state():
    p = Profile.model_validate({"name": "w", "duration": "1s", "events": [
        {"id": "x", "when": "route_changed(r1)", "action": "link_down", "target": "r1-r2"}]})
    with pytest.raises(ValueError):
        Scheduler(p, None, None, 0.0)
