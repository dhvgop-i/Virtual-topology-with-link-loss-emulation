"""FaultInjector: async apply / update / revert with event logging and rollback.

API and log format: docs/CONTRACTS.md, sections 4 and 6.
"""
from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field
from typing import Protocol

from ..topology import Lab
from .actions import PLANNERS, UPDATERS, Cmd, FaultError, Plan


class EventLog(Protocol):
    def write(self, record: dict) -> None: ...


class NullLog:
    def write(self, record: dict) -> None:
        pass


@dataclass
class Handle:
    id: str
    event_id: str
    action: str
    target: str
    params: dict
    ts_applied: float
    plan: Plan = field(repr=False)
    active: bool = True
    # Set once the fault is reverted, by revert() or, for background actions
    # (link_flap, node_reboot), when they complete by themselves.
    finished: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _task: asyncio.Task | None = field(default=None, repr=False)
    _stop: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


class FaultInjector:
    def __init__(self, lab: Lab, event_log: EventLog | None = None):
        self.lab = lab
        self.log = event_log or NullLog()
        self._ids = itertools.count(1)
        self._active: dict[str, Handle] = {}            # handle id -> handle, in apply order
        self._locks: dict[tuple[str, str], str] = {}     # (target, mechanism) -> handle id

    @property
    def active(self) -> list[Handle]:
        return list(self._active.values())

    # --- public API ------------------------------------------------------------
    async def apply(self, action: str, target: str, params: dict | None = None, *,
                    event_id: str = "manual", ts_planned: float | None = None) -> Handle:
        """Apply a fault. Background actions return at once; their body runs as a task."""
        ts = time.time()
        try:
            planner = PLANNERS.get(action)
            if planner is None:
                raise FaultError(f"unknown action {action!r} (known: {', '.join(PLANNERS)})")
            plan = planner(self.lab, target, params)
            for lock in plan.locks:
                if lock in self._locks:
                    holder = self._active[self._locks[lock]]
                    raise FaultError(f"{lock[0]} already has an active {lock[1]} fault "
                                     f"({holder.action}, handle {holder.id}); update or revert it first")
        except FaultError as e:
            self._write(ts, ts_planned, event_id, None, action, target, params or {}, "apply",
                        ok=False, error=str(e), exec_ms=0.0, commands=[])
            raise

        hid = f"h{next(self._ids)}"
        done: list[Cmd] = []
        try:
            for cmd in plan.apply:
                await self._run(cmd)
                done.append(cmd)
        except FaultError as e:
            # Roll back what was already changed, newest first.
            await self._run_all_quietly(list(reversed(plan.revert[:len(done)])))
            self._write(ts, ts_planned, event_id, hid, action, plan.target, plan.params, "apply",
                        ok=False, error=f"{e} (rolled back)", exec_ms=_ms(ts),
                        commands=[c.render(self.lab) for c in plan.apply])
            raise

        h = Handle(hid, event_id, action, plan.target, plan.params, ts, plan)
        self._active[hid] = h
        for lock in plan.locks:
            self._locks[lock] = hid
        self._write(ts, ts_planned, event_id, hid, action, plan.target, plan.params, "apply",
                    ok=True, error=None, exec_ms=_ms(ts), commands=[c.render(self.lab) for c in plan.apply])
        if plan.body is not None:
            h._task = asyncio.create_task(self._background(h, ts_planned or ts), name=f"fault-{hid}")
        return h

    async def update(self, handle: Handle, params: dict, *, ts_planned: float | None = None) -> None:
        ts = time.time()
        cmds: list[Cmd] = []
        try:
            if not handle.active:
                raise FaultError(f"handle {handle.id} is no longer active")
            updater = UPDATERS.get(handle.action)
            if updater is None:
                raise FaultError(f"action {handle.action} does not support update()")
            new_given, new_params, cmds = updater(self.lab, handle.plan, params)
            for cmd in cmds:
                await self._run(cmd)
        except FaultError as e:
            self._write(ts, ts_planned, handle.event_id, handle.id, handle.action, handle.target,
                        {**handle.params, **params}, "update", ok=False, error=str(e),
                        exec_ms=_ms(ts), commands=[c.render(self.lab) for c in cmds])
            raise
        handle.plan.given = new_given
        handle.params = handle.plan.params = new_params
        self._write(ts, ts_planned, handle.event_id, handle.id, handle.action, handle.target,
                    new_params, "update", ok=True, error=None, exec_ms=_ms(ts),
                    commands=[c.render(self.lab) for c in cmds])

    async def revert(self, handle: Handle, *, ts_planned: float | None = None,
                     event_id: str | None = None) -> None:
        """Undo a fault. Reverting an already reverted handle is a no-op.
        For a background action, stops its task first (after its current step)."""
        if not handle.active:
            return
        task = handle._task
        if task is not None and not task.done() and task is not asyncio.current_task():
            handle._stop.set()
            await task                  # the body returns at its next hold()
            if not handle.active:       # it completed and reverted meanwhile
                return
        ts = time.time()
        errors = []
        cmds = list(reversed(handle.plan.revert))
        for cmd in cmds:                # undo stack; try every command even if one fails
            try:
                await self._run(cmd)
            except FaultError as e:
                errors.append(str(e))
        handle.active = False
        self._active.pop(handle.id, None)
        for lock in handle.plan.locks:
            if self._locks.get(lock) == handle.id:
                del self._locks[lock]
        handle.finished.set()
        self._write(ts, ts_planned, event_id or handle.event_id, handle.id, handle.action, handle.target,
                    handle.params, "revert", ok=not errors, error="; ".join(errors) or None,
                    exec_ms=_ms(ts), commands=[c.render(self.lab) for c in cmds])
        if errors:
            raise FaultError(f"revert of {handle.id} incomplete: {'; '.join(errors)}")

    async def revert_all(self) -> None:
        """Cleanup on crash / Ctrl+C: revert every active handle, newest first."""
        for h in reversed(list(self._active.values())):
            try:
                await self.revert(h, event_id="cleanup")
            except FaultError:
                pass

    # --- background actions ----------------------------------------------------
    async def _background(self, h: Handle, t0: float) -> None:
        steps = _Steps(self, h, t0)
        try:
            await h.plan.body(steps)
        except FaultError:
            pass                        # the failed step is already logged; revert below
        except Exception as e:          # a bug in a body must not leave the fault applied
            self._write(time.time(), None, h.event_id, h.id, h.action, h.target, h.params, "update",
                        ok=False, error=f"background task crashed: {e!r}", exec_ms=0.0, commands=[])
        if not h._stop.is_set():        # completed by itself: revert now (else revert() does it)
            try:
                await self.revert(h, ts_planned=steps.planned)
            except FaultError:
                pass

    # --- internals -------------------------------------------------------------
    async def _run(self, cmd: Cmd) -> None:
        proc = await asyncio.create_subprocess_exec(
            *cmd.full_argv(self.lab), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), cmd.timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise FaultError(f"{cmd.node}: {' '.join(cmd.argv)} timed out after {cmd.timeout_s:g}s") from None
        stderr = err.decode(errors="replace").strip()
        if proc.returncode != 0 and not any(s in stderr for s in cmd.ignore_errors):
            raise FaultError(f"{cmd.node}: {' '.join(cmd.argv)} failed: {stderr or f'exit {proc.returncode}'}")

    async def _run_all_quietly(self, cmds: list[Cmd]) -> None:
        for cmd in cmds:
            try:
                await self._run(cmd)
            except FaultError:
                pass

    def _write(self, ts_actual, ts_planned, event_id, handle, action, target, params, phase, *,
               ok, error, exec_ms, commands) -> None:
        self.log.write({
            "ts_actual": ts_actual, "ts_planned": ts_planned, "event_id": event_id, "handle": handle,
            "action": action, "target": target, "params": params, "phase": phase,
            "ok": ok, "error": error, "exec_ms": round(exec_ms, 1), "commands": commands,
        })


class _Steps:
    """The injector side of actions.Steps: runs and logs a body's steps on a schedule
    that starts at the apply's planned time (so lag is measurable, as for the engine)."""

    def __init__(self, inj: FaultInjector, h: Handle, t0: float):
        self.inj, self.h, self.planned = inj, h, t0

    async def step(self, cmds: list[Cmd], params: dict) -> None:
        ts, h = time.time(), self.h
        try:
            for cmd in cmds:
                await self.inj._run(cmd)
        except FaultError as e:
            self.inj._write(ts, self.planned, h.event_id, h.id, h.action, h.target, params, "update",
                            ok=False, error=str(e), exec_ms=_ms(ts),
                            commands=[c.render(self.inj.lab) for c in cmds])
            raise
        self.inj._write(ts, self.planned, h.event_id, h.id, h.action, h.target, params, "update",
                        ok=True, error=None, exec_ms=_ms(ts), commands=[c.render(self.inj.lab) for c in cmds])

    async def hold(self, seconds: float) -> bool:
        self.planned += seconds
        remaining = self.planned - time.time()
        if remaining > 0:
            try:
                await asyncio.wait_for(self.h._stop.wait(), remaining)
            except TimeoutError:
                pass
        return not self.h._stop.is_set()


def _ms(t0: float) -> float:
    return (time.time() - t0) * 1000
