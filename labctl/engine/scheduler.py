"""Plays a profile's events against the fault injector (docs/CONTRACTS.md, sections 5, 6 and 9).

Every time is planned from one t0 (the profile start) and logged as `ts_planned`, so the lag
of every apply, update and revert is measurable. Events run concurrently.

An event starts at `at`, `after` (+ `delay`) or `when` (optionally gated by `after`); a `when`
condition is evaluated on the collectors' latest samples (engine.conditions). Then:
- a plain event: one apply, and a revert after `duration`;
- a `model` event: the model is sampled every `update` and at every `next_change()`; the first
  sample applies link_quality, later ones update it with the fields that changed; the model's
  `link: down` applies a separate link_down, `link: up` reverts it;
- with `bandwidth_notification`, every link_quality event (model or params) also sets the
  link's OSPF cost from its current rate (models.notified_cost) through an ospf_cost handle.
At the profile's end everything still active is reverted. The scheduler writes its own lines
(`action: "scheduler"`, phases start / trigger / skip / end) to the same log as the injector.
"""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field
from typing import Protocol

from ..faults import FaultError, FaultInjector, Handle
from ..faults.actions import PLANNERS
from ..models import Model, build_model, notified_cost
from .conditions import Latest, Watch, parse_condition
from .schema import Event, Profile


class StateSource(Protocol):
    """What `when:` needs from the collectors (labctl.collect.Collector)."""
    latest: Latest

    def sample_event(self) -> asyncio.Event: ...


@dataclass
class _Outcome:
    """What dependants of an event (`after`) wait for."""
    done: asyncio.Event = field(default_factory=asyncio.Event)
    ok: bool = False
    ts: float | None = None          # when the (first) apply returned successfully


class Scheduler:
    def __init__(self, profile: Profile, inj: FaultInjector, log, t0: float, state: StateSource | None = None):
        self.profile, self.inj, self.log, self.t0, self.state = profile, inj, log, t0, state
        if state is None and any(e.when is not None for e in profile.events):
            raise ValueError("`when:` conditions need the collectors' state")
        self.t_end = t0 + profile.duration
        self._stop = asyncio.Event()
        self._outcomes = {e.id: _Outcome() for e in profile.events}
        self._triggered: set[str] = set()
        self.handles: dict[str, Handle] = {}

    # --- public -------------------------------------------------------------------------------
    async def run(self) -> None:
        """Play the profile from t0 to t0 + duration, then revert what is still active."""
        await self._sleep_until(self.t0)
        self._write("start", "profile", "", self.t0, {
            "duration_s": self.profile.duration, "events": len(self.profile.events)})
        tasks = [asyncio.create_task(self._play(e), name=f"event-{e.id}") for e in self.profile.events]
        try:
            await self._sleep_until(self.t_end)
            self._stop.set()
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                t.cancel()
            raise
        for e in self.profile.events:
            if e.id not in self._triggered:
                why = (f"condition {e.when} never held" if e.when is not None
                       else "the profile ended before the event started")
                self._write("skip", e.id, e.target, None, {}, ok=False, error=why)
        for h in reversed(self.inj.active):      # effects without a duration end with the profile
            try:
                await self.inj.revert(h, ts_planned=self.t_end)
            except FaultError:
                pass
        self._write("end", "profile", "", self.t_end, {})

    # --- one event ----------------------------------------------------------------------------
    async def _play(self, e: Event) -> None:
        out = self._outcomes[e.id]
        try:
            planned = await self._start(e)
            if planned is None:
                return
            if e.action == "link_quality" and (e.model is not None or self.profile.bandwidth_notification):
                await self._drive(e, planned, out)
            else:
                await self._plain(e, planned, out)
        finally:
            out.done.set()

    async def _start(self, e: Event) -> float | None:
        """Wait for the event's anchor; log the trigger. Returns the planned start, or None."""
        armed = self.t0
        if e.after is not None:
            dep = self._outcomes[e.after]
            if not await self._wait_event(dep.done):
                return None
            if not dep.ok:
                self._triggered.add(e.id)
                self._write("skip", e.id, e.target, None, {"after": e.after}, ok=False,
                            error=f"`after: {e.after}` did not apply")
                return None
            armed = dep.ts
        info: dict = {"anchor": e.anchor}
        if e.when is not None:
            got = await self._wait_condition(e, armed)
            if got is None:
                return None
            planned = time.time()
            info.update(condition=e.when, armed_ts=armed, observed_ts=got[0], detail=got[1])
        else:
            planned = self.t0 + e.at if e.at is not None else armed + e.delay
            if not await self._sleep_until(planned):
                return None
        self._triggered.add(e.id)
        self._write("trigger", e.id, self._canonical(e), planned, info)
        return planned

    async def _wait_condition(self, e: Event, armed: float) -> tuple[float, str] | None:
        watch = Watch(parse_condition(e.when), self.inj.lab, armed, self.state.latest)
        while True:
            got = watch.check(self.state.latest)
            if got is not None:
                return got
            if not await self._wait_event(self.state.sample_event()):
                return None

    async def _plain(self, e: Event, planned: float, out: _Outcome) -> None:
        params = dict(e.params or {})
        if e.action == "link_flap" and "seed" not in params:
            params["seed"] = self.profile.event_seed(e.id)
        try:
            h = await self.inj.apply(e.action, e.target, params, event_id=e.id, ts_planned=planned)
        except FaultError:
            return                                    # the injector logged the failed apply
        out.ok, out.ts = True, time.time()
        out.done.set()
        self.handles[e.id] = h
        if e.duration is not None:
            revert_at = planned + e.duration
            if await self._sleep_until(revert_at, also=h.finished):
                try:
                    await self.inj.revert(h, ts_planned=revert_at)
                except FaultError:
                    pass

    async def _drive(self, e: Event, planned: float, out: _Outcome) -> None:
        """A link_quality event sampled over time: a model, or fixed params (with bandwidth
        notification on, so the OSPF cost follows the rate)."""
        lab = self.inj.lab
        link = lab.resolve_link(e.target)
        if e.model is not None:
            model = build_model(e.model, seed=self.profile.event_seed(e.id), baseline=lab.baseline(link.canonical))
            period = e.update
        else:
            model, period = _Fixed(e.params or {}), math.inf
        ends = [d for d in (model.duration, e.duration) if d is not None]
        end_t = min(ends) if ends else None
        drv = _LinkDriver(self.inj, e, link.canonical, self.profile.bandwidth_notification)
        t = 0.0
        while True:
            if not await drv.sample(model.params_at(t), planned + t):
                return                                # the first apply failed (logged)
            if not out.ok:
                out.ok, out.ts = True, time.time()
                out.done.set()
                self.handles[e.id] = drv.quality
            if drv.quality.finished.is_set():         # reverted from outside (cleanup)
                return
            nxt = (math.floor(t / period + 1e-9) + 1) * period if period != math.inf else math.inf
            change = model.next_change(t)
            if change is not None and t < change < nxt:
                nxt = change
            if end_t is not None and nxt >= end_t:
                if await self._sleep_until(planned + end_t, also=drv.quality.finished):
                    await drv.close(planned + end_t)
                return
            late = time.time() - (planned + nxt)
            if late > period:                         # fell behind: sample the present, don't replay
                nxt = time.time() - planned
            if not await self._sleep_until(planned + nxt, also=drv.quality.finished):
                return                                # the profile ended: run() reverts what is active
            t = nxt

    # --- helpers ------------------------------------------------------------------------------
    async def _sleep_until(self, ts: float, also: asyncio.Event | None = None) -> bool:
        """Sleep until `ts`. False if the profile ended (or `also` was set) first."""
        waits = [self._stop] + ([also] if also is not None else [])
        while True:
            if any(w.is_set() for w in waits):
                return False
            remaining = ts - time.time()
            if remaining <= 0:
                return True
            tasks = [asyncio.create_task(w.wait()) for w in waits]
            try:
                await asyncio.wait(tasks, timeout=None if math.isinf(remaining) else remaining,
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()

    async def _wait_event(self, ev: asyncio.Event) -> bool:
        stop = asyncio.create_task(self._stop.wait())
        done = asyncio.create_task(ev.wait())
        try:
            await asyncio.wait([stop, done], return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            done.cancel()
        return ev.is_set()

    def _canonical(self, e: Event) -> str:
        try:
            return PLANNERS[e.action](self.inj.lab, e.target, e.params).target
        except (FaultError, KeyError):
            return e.target

    def _write(self, phase: str, event_id: str, target: str, ts_planned: float | None, params: dict,
               *, ok: bool = True, error: str | None = None) -> None:
        self.log.write({
            "ts_actual": time.time(), "ts_planned": ts_planned, "event_id": event_id, "handle": None,
            "action": "scheduler", "target": target, "params": params, "phase": phase,
            "ok": ok, "error": error, "exec_ms": 0.0, "commands": [],
        })


class _Fixed(Model):
    """A link_quality event's fixed params, driven like a model that never changes."""

    name = "fixed"

    def __init__(self, params: dict):
        super().__init__(None, 0, {})
        self.params = dict(params)

    def params_at(self, t: float) -> dict:
        return {**self.params, "link": "up"}


def _norm(v):
    """Values as sent: 4 significant digits, so a sample that changes nothing measurable is skipped."""
    if isinstance(v, float):
        return float(f"{v:.4g}")
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    return v


class _LinkDriver:
    """The handles of one sampled link_quality event: link_quality (always), link_down (while
    the model says the link is down) and ospf_cost (bandwidth notification)."""

    def __init__(self, inj: FaultInjector, e: Event, target: str, notify: bool):
        self.inj, self.e, self.target, self.notify = inj, e, target, notify
        self.quality: Handle | None = None
        self.down: Handle | None = None
        self.cost: Handle | None = None
        self.sent: dict = {}
        self._down_failed = self._cost_failed = False

    async def sample(self, params: dict, planned: float) -> bool:
        """Bring the link to this sample. False only if the first apply failed."""
        params = dict(params)
        link_state = params.pop("link", "up")
        fields = {k: _norm(v) for k, v in params.items()}
        if self.quality is None:
            try:
                self.quality = await self.inj.apply("link_quality", self.target,
                                                    {k: v for k, v in fields.items() if v is not None},
                                                    event_id=self.e.id, ts_planned=planned)
            except FaultError:
                return False
            self.sent = fields
            await self._link(link_state, planned)
        else:
            # netem and the carrier are separate handles: change them at the same time, so a
            # link going down is not delayed by the netem change (~50 ms, two docker exec).
            await asyncio.gather(self._quality(fields, planned), self._link(link_state, planned))
        if self.notify:
            # The cost follows the rate change it reports, so it is planned from when that
            # change was done (vtysh takes ~25 ms per router, far slower than tc).
            await self._cost(time.time())
        return True

    async def _quality(self, fields: dict, planned: float) -> None:
        changed = {k: v for k, v in fields.items() if self.sent.get(k) != v}
        changed.update({k: None for k in self.sent if k not in fields and self.sent[k] is not None})
        if changed:
            try:
                await self.inj.update(self.quality, changed, ts_planned=planned)
                self.sent = {**self.sent, **changed}
            except FaultError:
                pass                                   # logged; the next sample tries again

    async def _link(self, state: str, planned: float) -> None:
        if state == "down" and self.down is None and not self._down_failed:
            try:
                self.down = await self.inj.apply("link_down", self.target, {}, event_id=self.e.id,
                                                 ts_planned=planned)
            except FaultError:
                self._down_failed = True               # e.g. another event holds the link down
        elif state == "up":
            self._down_failed = False
            if self.down is not None:
                h, self.down = self.down, None
                try:
                    await self.inj.revert(h, ts_planned=planned)
                except FaultError:
                    pass

    async def _cost(self, planned: float) -> None:
        lab = self.inj.lab
        base = lab.baseline(self.target)
        rate = self.quality.params.get("rate_mbit") or base.get("rate_mbit")
        if rate is None or self._cost_failed:
            return
        configured = lab.ospf_cost(self.target)
        cost = notified_cost(rate, configured, base.get("rate_mbit"))
        direction = self.quality.params.get("direction", "both")
        if self.cost is None:
            if cost == configured:
                return
            try:
                self.cost = await self.inj.apply("ospf_cost", self.target, {"cost": cost, "direction": direction},
                                                 event_id=self.e.id, ts_planned=planned)
            except FaultError:
                self._cost_failed = True               # e.g. an ospf_cost event on the same link
        elif self.cost.active and self.cost.params["cost"] != cost:
            try:
                await self.inj.update(self.cost, {"cost": cost}, ts_planned=planned)
            except FaultError:
                pass

    async def close(self, planned: float) -> None:
        """The event ended: revert link_down and link_quality, then the cost (planned, as on
        the way in, from when the rate change was done)."""
        for h in (self.down, self.quality, self.cost):
            if h is not None and h.active:
                try:
                    await self.inj.revert(h, ts_planned=planned if h is not self.cost else time.time())
                except FaultError:
                    pass
