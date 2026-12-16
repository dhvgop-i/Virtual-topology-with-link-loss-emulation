"""Check a profile against the topology: OSPF profile, media overrides, hosts, actions,
targets, params, model specs and `when:` conditions. Needs only lab/topology.yaml, not a
deployed lab."""
from __future__ import annotations

from ..faults import ACTIONS, FaultError
from ..faults.actions import PLANNERS
from ..models import build_model
from ..topology import Lab, LabError
from .conditions import check_condition, parse_condition
from .schema import Profile


def check_against_lab(profile: Profile, lab: Lab, ospf_profile: str | None = None) -> list[str]:
    """Problems found (empty = fine). Sets lab.medium_overrides to the profile's overrides,
    so baselines are the ones the run will have; it renders nothing."""
    problems: list[str] = []
    ospf = ospf_profile or profile.ospf_profile or "default"
    if ospf not in lab.topo.ospf_profiles:
        problems.append(f"unknown OSPF profile {ospf!r} (known: {', '.join(lab.topo.ospf_profiles)})")
    try:
        lab.medium_overrides = lab._check_overrides(profile.medium_overrides)
    except LabError as e:
        problems.append(str(e))
        lab.medium_overrides = {}

    for t in profile.traffic:
        for end in ("src", "dst"):
            node = getattr(t, end)
            if node not in lab.hosts:
                problems.append(f"traffic {t.id}: {end} {node!r} is not a host "
                                f"(known: {', '.join(lab.hosts)})")

    for e in profile.events:
        if e.when is not None:
            problems += [f"event {e.id}: when: {p}" for p in check_condition(parse_condition(e.when), lab)]
        if e.action not in ACTIONS:
            problems.append(f"event {e.id}: unknown action {e.action!r} (known: {', '.join(ACTIONS)})")
            continue
        try:
            plan = PLANNERS[e.action](lab, e.target, e.params)
        except FaultError as err:
            problems.append(f"event {e.id}: {err}")
            continue
        if e.model is not None:
            try:
                build_model(e.model, seed=profile.event_seed(e.id), baseline=lab.baseline(plan.target))
            except (ValueError, TypeError) as err:
                problems.append(f"event {e.id}: model: {err}")
    problems += _overlaps(profile, lab)
    return problems


def _overlaps(profile: Profile, lab: Lab) -> list[str]:
    """Two `at` events with a duration that hold the same lock (e.g. two link_quality on one
    link) at the same time: the second apply would fail at run time."""
    out, spans = [], []
    for e in profile.events:
        if e.at is None:
            continue
        try:
            locks = PLANNERS[e.action](lab, e.target, e.params).locks
        except (FaultError, KeyError):
            continue
        end = e.at + (e.duration if e.duration is not None else _flap_length(e) or profile.duration - e.at)
        for other, o_locks, o_start, o_end in spans:
            shared = set(locks) & set(o_locks)
            if shared and e.at < o_end and o_start < end:
                target, kind = sorted(shared)[0]
                out.append(f"events {other} and {e.id} overlap on {target} ({kind}): "
                           f"the second apply would fail")
        spans.append((e.id, locks, e.at, end))
    return out


def _flap_length(e) -> float | None:
    """The longest a link_flap with a `count` can last: every down and every up but the last
    (it ends up), at the top of their ranges, each cycle `speedup` times the previous."""
    p = e.params or {}
    if e.action != "link_flap" or not p.get("count"):
        return None
    def top(v):
        return max(v) if isinstance(v, list) else float(v)
    k, f = int(p["count"]), float(p.get("speedup", 1.0))
    scale = [f ** i for i in range(k)]
    return top(p["down_s"]) * sum(scale) + top(p["up_s"]) * sum(scale[:-1])
