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
        ts = time.time()
        try:
            planner = PLANNERS.get(action)
            if planner is None:
                raise FaultError(f"unknown action {action!r} (known: {', '.join(PLANNERS)})")
            plan = planner(self.lab, target, params)
            if plan.lock in self._locks:
                raise FaultError(f"{plan.lock[0]} already has an active {plan.lock[1]} fault "
                                 f"(handle {self._locks[plan.lock]}); update or revert it first")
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
            # Roll back: revert the ends that were already changed.
            await self._run_all_quietly(plan.revert[:len(done)])
            self._write(ts, ts_planned, event_id, hid, action, plan.target, plan.params, "apply",
                        ok=False, error=f"{e} (rolled back)", exec_ms=_ms(ts),
                        commands=[c.render(self.lab) for c in plan.apply])
            raise

        h = Handle(hid, event_id, action, plan.target, plan.params, ts, plan)
        self._active[hid] = h
        self._locks[plan.lock] = hid
        self._write(ts, ts_planned, event_id, hid, action, plan.target, plan.params, "apply",
                    ok=True, error=None, exec_ms=_ms(ts), commands=[c.render(self.lab) for c in plan.apply])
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
            new_params, cmds = updater(self.lab, handle.plan, params)
            for cmd in cmds:
                await self._run(cmd)
        except FaultError as e:
            self._write(ts, ts_planned, handle.event_id, handle.id, handle.action, handle.target,
                        {**handle.params, **params}, "update", ok=False, error=str(e),
                        exec_ms=_ms(ts), commands=[c.render(self.lab) for c in cmds])
            raise
        handle.params = handle.plan.params = new_params
        self._write(ts, ts_planned, handle.event_id, handle.id, handle.action, handle.target,
                    new_params, "update", ok=True, error=None, exec_ms=_ms(ts),
                    commands=[c.render(self.lab) for c in cmds])

    async def revert(self, handle: Handle, *, ts_planned: float | None = None,
                     event_id: str | None = None) -> None:
        """Undo a fault. Reverting an already reverted handle is a no-op."""
        if not handle.active:
            return
        ts = time.time()
        errors = []
        for cmd in handle.plan.revert:          # try every end even if one fails
            try:
                await self._run(cmd)
            except FaultError as e:
                errors.append(str(e))
        handle.active = False
        self._active.pop(handle.id, None)
        self._locks.pop(handle.plan.lock, None)
        self._write(ts, ts_planned, event_id or handle.event_id, handle.id, handle.action, handle.target,
                    handle.params, "revert", ok=not errors, error="; ".join(errors) or None,
                    exec_ms=_ms(ts), commands=[c.render(self.lab) for c in handle.plan.revert])
        if errors:
            raise FaultError(f"revert of {handle.id} incomplete: {'; '.join(errors)}")

    async def revert_all(self) -> None:
        """Cleanup on crash / Ctrl+C: revert every active handle, newest first."""
        for h in reversed(list(self._active.values())):
            try:
                await self.revert(h, event_id="cleanup")
            except FaultError:
                pass

    # --- internals -------------------------------------------------------------
    async def _run(self, cmd: Cmd) -> None:
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", self.lab.container(cmd.node), *cmd.argv,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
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


def _ms(t0: float) -> float:
    return (time.time() - t0) * 1000
