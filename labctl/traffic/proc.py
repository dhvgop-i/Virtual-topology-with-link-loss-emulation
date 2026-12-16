"""Streaming `docker exec` processes for the traffic runners and collectors.

Processes start in their own session, so a Ctrl+C in the terminal reaches only labctl,
which then stops them in order. Killing the host-side `docker exec` does not stop the
process inside the container, so stopping also runs `pkill` there.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable

from ..topology import Lab


async def start(lab: Lab, node: str, argv: list[str], *, stdin: bool = False) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        "docker", "exec", *(["-i"] if stdin else []), lab.container(node), *argv,
        stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True, limit=1 << 24)


async def stream_lines(proc: asyncio.subprocess.Process, on_line: Callable[[str, float], None]) -> None:
    """Call on_line(line, arrival_time) for every stdout line until EOF."""
    assert proc.stdout is not None
    while True:
        raw = await proc.stdout.readline()
        if not raw:
            return
        on_line(raw.decode(errors="replace").rstrip("\n"), time.time())


async def kill(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), 5)


async def pkill(lab: Lab, node: str, pattern: str, signal: str = "TERM") -> None:
    """pkill -f inside a container; quiet and bounded (a paused container just fails)."""
    proc = await asyncio.create_subprocess_exec(
        "docker", "exec", lab.container(node), "pkill", f"-{signal}", "-f", pattern,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    try:
        await asyncio.wait_for(proc.wait(), 5)
    except TimeoutError:
        await kill(proc)


async def sleep_until(ts: float) -> None:
    remaining = ts - time.time()
    if remaining > 0:
        await asyncio.sleep(remaining)
