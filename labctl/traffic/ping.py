"""The ping probe: marks outage boundaries, not a load.

Runs `timeout -s INT <secs> ping -D -n -i <interval> -W 1 <dst>` inside the source host
(never `ping -w`: it exits early on ICMP errors during silent failures). Every reply line is
kept in raw/ping-<flow>.txt and becomes an `rtt_ms` sample at its `-D` timestamp; every
missing icmp_seq becomes a `lost` sample at its estimated send time.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from pathlib import Path

from ..engine.logs import MetricsLog
from ..engine.schema import PingTraffic
from ..topology import Lab
from . import proc

SOURCE = "ping"
REPLY_WAIT_S = 1.0          # ping -W 1: a reply later than this counts as lost
_REPLY = re.compile(r"^\[(\d+\.\d+)\] \d+ bytes from [^:]+: icmp_seq=(\d+) ttl=\d+ time=([\d.]+) ms")
_SUMMARY = re.compile(r"^(\d+) packets transmitted, (\d+) received")


@dataclass(frozen=True)
class Reply:
    ts: float          # receive time (ping -D)
    seq: int
    rtt_ms: float

    @property
    def sent(self) -> float:
        return self.ts - self.rtt_ms / 1000


def parse_reply(line: str) -> Reply | None:
    m = _REPLY.match(line)
    return Reply(float(m.group(1)), int(m.group(2)), float(m.group(3))) if m else None


def parse_transmitted(line: str) -> int | None:
    m = _SUMMARY.match(line)
    return int(m.group(1)) if m else None


def read_replies(path: str | Path) -> tuple[list[Reply], int | None]:
    """All replies of a raw ping file and the 'packets transmitted' count (None if missing)."""
    replies, sent = [], None
    for line in Path(path).read_text().splitlines():
        r = parse_reply(line)
        if r is not None:
            replies.append(r)
        elif (n := parse_transmitted(line)) is not None:
            sent = n
    return replies, sent


class PingAccounting:
    """Turns reply lines into rtt_ms / lost samples. Lost probes get send times interpolated
    between the neighbouring replies' send times (ping slows down while replies are missing,
    so lost × interval would be wrong)."""

    def __init__(self, emit, interval_s: float, started: float):
        self.emit, self.interval, self.started = emit, interval_s, started
        self.last: Reply | None = None
        self.replies = 0
        self.lost = 0

    def reply(self, r: Reply) -> None:
        self.replies += 1
        self.emit(r.ts, "rtt_ms", r.rtt_ms)
        if self.last is not None and r.seq <= self.last.seq:
            return                                       # duplicate or late reply
        prev_seq = self.last.seq if self.last else 0
        prev_sent = self.last.sent if self.last else self.started - self.interval
        missing = r.seq - prev_seq - 1
        for k in range(1, missing + 1):
            self.emit(prev_sent + (r.sent - prev_sent) * k / (missing + 1), "lost", 1)
        self.lost += max(0, missing)
        self.last = r

    def finish(self, transmitted: int | None, stopped: float) -> None:
        """Probes sent after the last reply that never came back. Probes sent in the last
        REPLY_WAIT_S before ping was stopped were still in flight, not lost."""
        if transmitted is None:
            return
        last_seq = self.last.seq if self.last else 0
        base = self.last.sent if self.last else self.started - self.interval
        for k in range(1, transmitted - last_seq + 1):
            sent = base + k * self.interval
            if sent < stopped - REPLY_WAIT_S:
                self.emit(sent, "lost", 1)
                self.lost += 1


class PingProbe:
    def __init__(self, flow: PingTraffic, lab: Lab, metrics: MetricsLog, raw_dir: Path,
                 start_at: float, length_s: float):
        self.flow, self.lab, self.metrics = flow, lab, metrics
        self.raw = raw_dir / f"ping-{flow.id}.txt"
        self.start_at, self.length_s = start_at, length_s
        self.dst_ip = str(lab.hosts[flow.dst].address.ip)
        self.acct: PingAccounting | None = None

    def argv(self) -> list[str]:
        return ["timeout", "-s", "INT", f"{self.length_s:.3f}",
                "ping", "-D", "-n", "-i", f"{self.flow.interval:g}", "-W", "1", self.dst_ip]

    async def run(self) -> None:
        await proc.sleep_until(self.start_at)
        emit = lambda ts, metric, value: self.metrics.sample(ts, SOURCE, self.flow.id, metric, value)
        acct = self.acct = PingAccounting(emit, self.flow.interval, self.start_at)
        transmitted: list[int] = []
        with open(self.raw, "a", buffering=1) as raw:
            def on_line(line: str, _ts: float) -> None:
                raw.write(line + "\n")
                if (r := parse_reply(line)) is not None:
                    acct.reply(r)
                elif (n := parse_transmitted(line)) is not None:
                    transmitted.append(n)

            p = await proc.start(self.lab, self.flow.src, self.argv())
            try:
                await asyncio.wait_for(proc.stream_lines(p, on_line), self.length_s + 15)
                await p.wait()
            except TimeoutError:
                pass
            finally:
                if p.returncode is None:
                    await proc.pkill(self.lab, self.flow.src, f"ping -D -n -i .* {self.dst_ip}", "INT")
                    await proc.kill(p)
        acct.finish(transmitted[-1] if transmitted else None, time.time())
