"""State collectors: poll every router and append to state.jsonl.

One long-lived `docker exec -i <router> sh` per (router, kind) runs the poll command each
time the host sends it a newline, so there is no `docker exec` start-up cost per poll and
the host keeps the schedule. Each poll runs under `timeout 2` inside the container. A tick
is skipped while the previous poll of that (router, kind) is still running, so a frozen
daemon or a paused container produces a gap, not a burst afterwards. The gap is the record.

Each record's ts is the moment the poll's output was complete.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
import time
from dataclasses import dataclass

from ..engine.logs import JsonlWriter
from ..topology import Lab
from ..traffic import proc

POLL_TIMEOUT_S = 2


@dataclass(frozen=True)
class Poll:
    kind: str
    argv: tuple[str, ...]
    interval_s: float
    bfd_only: bool = False


POLLS = (
    Poll("ospf_neighbors", ("vtysh", "-d", "ospfd", "-c", "show ip ospf neighbor json"), 0.5),
    Poll("routes", ("vtysh", "-d", "zebra", "-c", "show ip route ospf json"), 0.5),
    Poll("bfd_peers", ("vtysh", "-d", "bfdd", "-c", "show bfd peers json"), 0.5, bfd_only=True),
    Poll("qdisc", ("tc", "-s", "-j", "qdisc", "show"), 1.0),
    Poll("links", ("ip", "-j", "-s", "link"), 1.0),
)

BEGIN, END = "@@labctl-begin", "@@labctl-end"


def poll_script(argv: tuple[str, ...], timeout_s: int = POLL_TIMEOUT_S) -> str:
    """The shell loop run inside the container: one poll per line read from stdin."""
    cmd = shlex.join(argv)
    return (f"while read -r _; do echo {BEGIN}; timeout {timeout_s} {cmd} 2>/dev/null; rc=$?; "
            f"echo; echo \"{END} $rc\"; done")


class Framer:
    """Splits the loop's output into (exit code, body) per poll."""

    def __init__(self):
        self.body: list[str] | None = None

    def feed(self, line: str) -> tuple[int, str] | None:
        if line == BEGIN:
            self.body = []
            return None
        if line.startswith(END):
            body, self.body = self.body, None
            if body is None:
                return None
            try:
                rc = int(line.split()[1])
            except (IndexError, ValueError):
                rc = -1
            return rc, "\n".join(body)
        if self.body is not None:
            self.body.append(line)
        return None


class _Poller:
    def __init__(self, collector: Collector, node: str, poll: Poll):
        self.c, self.node, self.poll = collector, node, poll
        self.outstanding = asyncio.Event()     # set while a poll runs
        self.proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self.samples = 0
        self.skipped = 0

    async def run(self, start: float) -> None:
        tick = 0
        while not self.c.stopping:
            if self.proc is None or self.proc.returncode is not None:
                await self._spawn()
            due = start + tick * self.poll.interval_s
            await proc.sleep_until(due)
            tick += 1
            if time.time() - due > self.poll.interval_s:      # fell behind: realign, don't burst
                tick = int((time.time() - start) / self.poll.interval_s) + 1
            if self.outstanding.is_set():
                self.skipped += 1
                continue
            try:
                self.proc.stdin.write(b"\n")
                await self.proc.stdin.drain()
                self.outstanding.set()
            except (BrokenPipeError, ConnectionResetError, AttributeError):
                self.proc = None
                await asyncio.sleep(0.5)

    async def _spawn(self) -> None:
        self.outstanding.clear()
        self.proc = await proc.start(self.c.lab, self.node, ["sh", "-c", poll_script(self.poll.argv)], stdin=True)
        self._reader = asyncio.create_task(self._read(self.proc))

    async def _read(self, p: asyncio.subprocess.Process) -> None:
        framer = Framer()

        def on_line(line: str, ts: float) -> None:
            got = framer.feed(line)
            if got is None:
                return
            self.outstanding.clear()
            rc, body = got
            if rc != 0:
                return
            try:
                data = json.loads(body) if body.strip() else None
            except json.JSONDecodeError:
                return
            if data is None:
                return
            self.samples += 1
            self.c.record(ts, self.node, self.poll.kind, data)

        with contextlib.suppress(Exception):
            await proc.stream_lines(p, on_line)
        self.outstanding.clear()

    async def close(self) -> None:
        p = self.proc
        if p is None:
            return
        with contextlib.suppress(Exception):
            p.stdin.close()                    # the loop ends at EOF
        try:
            await asyncio.wait_for(p.wait(), 3)
        except TimeoutError:
            await proc.kill(p)
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)


class Collector:
    """Polls every router; keeps the latest sample of each (node, kind) in `latest` (for the
    scheduler's `when:` conditions)."""

    def __init__(self, lab: Lab, sink: JsonlWriter, bfd: bool = False, routers: list[str] | None = None):
        self.lab, self.sink = lab, sink
        self.stopping = False
        self.latest: dict[tuple[str, str], tuple[float, object]] = {}
        polls = [p for p in POLLS if bfd or not p.bfd_only]
        self.pollers = [_Poller(self, r, p) for r in (routers or lab.routers) for p in polls]
        self._tasks: list[asyncio.Task] = []
        self._new = asyncio.Event()

    def record(self, ts: float, node: str, kind: str, data) -> None:
        self.latest[(node, kind)] = (ts, data)
        self.sink.write({"ts": round(ts, 6), "node": node, "kind": kind, "data": data})
        self._new.set()                        # wake whoever waits for the next sample
        self._new = asyncio.Event()

    def sample_event(self) -> asyncio.Event:
        """Set by the next record() (for `when:` conditions)."""
        return self._new

    async def start(self) -> None:
        start = time.time() + 0.5
        self._tasks = [asyncio.create_task(p.run(start), name=f"poll-{p.node}-{p.poll.kind}")
                       for p in self.pollers]

    async def stop(self) -> None:
        self.stopping = True
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await asyncio.gather(*(p.close() for p in self.pollers), return_exceptions=True)

    def stats(self) -> dict[str, dict[str, int]]:
        return {f"{p.node}/{p.poll.kind}": {"samples": p.samples, "skipped": p.skipped} for p in self.pollers}
