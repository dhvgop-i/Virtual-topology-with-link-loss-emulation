"""iperf3 flows, UDP and TCP: the main load.

A server (`iperf3 -s -1 -p <port>`) on the destination host and a client on the source,
both with `--json-stream`, so every reporting interval arrives while the test runs. The
receiver's intervals give what was delivered (UDP throughput, loss, jitter; TCP goodput),
the sender's what was sent (rate, TCP retransmissions, congestion window, RTT).
Each sample's ts is the moment its interval line arrived: the end of the interval.

A test that dies early (a TCP connection that gave up during an outage, a client that could
not connect) is restarted for the rest of the flow's time, so an outage never ends a flow;
each restart is a `restart` sample. Raw output: raw/iperf3-<flow>-{client,server}.jsonl.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from ..engine.logs import MetricsLog
from ..engine.schema import TcpTraffic, UdpTraffic
from ..topology import Lab
from . import proc

SERVER_START_S = 0.4          # iperf3 -s prints nothing until a client connects: give it this long
MIN_ATTEMPT_S = 1.5           # don't start a test for less than this
RETRY_PAUSE_S = 0.5


def udp_server_samples(event: dict) -> list[tuple[str, float]]:
    """Metrics from one receiver (server) interval of a UDP test. Loss is not taken from
    here: see UdpLoss."""
    if event.get("event") != "interval":
        return []
    s = event["data"]["sum"]
    out = [("throughput_mbps", s["bits_per_second"] / 1e6)]
    if s.get("packets", 0) > s.get("lost_packets", 0):
        out.append(("jitter_ms", s.get("jitter_ms", 0.0)))
    return out


class UdpLoss:
    """loss_pct per interval = 1 − received / sent, pairing the receiver's and the sender's
    reports of the same interval (by its start time). iperf3's own lost_percent counts a
    datagram as lost only when a later one arrives, so all the losses of an outage land in
    the interval in which traffic resumes, and the outage itself shows no loss at all."""

    def __init__(self, interval_s: float, emit):
        self.interval, self.emit = interval_s, emit
        self.sent: dict[int, int] = {}
        self.received: dict[int, tuple[int, float]] = {}

    def _key(self, event: dict) -> int | None:
        if event.get("event") != "interval":
            return None
        return round(event["data"]["sum"]["start"] / self.interval)

    def client(self, event: dict, ts: float) -> None:
        k = self._key(event)
        if k is not None:
            self.sent[k] = event["data"]["sum"].get("packets", 0)
            self._pair(k)

    def server(self, event: dict, ts: float) -> None:
        k = self._key(event)
        if k is not None:
            s = event["data"]["sum"]
            self.received[k] = (s.get("packets", 0) - s.get("lost_packets", 0), ts)
            self._pair(k)

    def _pair(self, k: int) -> None:
        if k in self.sent and k in self.received:
            sent = self.sent.pop(k)
            got, ts = self.received.pop(k)
            if sent > 0:
                self.emit(ts, "loss_pct", max(0.0, min(100.0, 100.0 * (1 - got / sent))))


def udp_client_samples(event: dict) -> list[tuple[str, float]]:
    if event.get("event") != "interval":
        return []
    return [("sender_mbps", event["data"]["sum"]["bits_per_second"] / 1e6)]


def tcp_server_samples(event: dict) -> list[tuple[str, float]]:
    if event.get("event") != "interval":
        return []
    return [("goodput_mbps", event["data"]["sum"]["bits_per_second"] / 1e6)]


def tcp_client_samples(event: dict) -> list[tuple[str, float]]:
    """Sender side: rate (retransmissions included), retransmits, the congestion window
    summed over the streams, and the smoothed RTT averaged over them."""
    if event.get("event") != "interval":
        return []
    data = event["data"]
    streams = [st for st in data.get("streams", []) if "snd_cwnd" in st]
    out = [("sender_mbps", data["sum"]["bits_per_second"] / 1e6),
           ("retransmits", data["sum"].get("retransmits", 0))]
    if streams:
        out.append(("cwnd_kb", sum(st["snd_cwnd"] for st in streams) / 1024))
        out.append(("rtt_ms", sum(st["rtt"] for st in streams) / len(streams) / 1000))
    return out


class IperfFlow:
    def __init__(self, flow: UdpTraffic | TcpTraffic, lab: Lab, metrics: MetricsLog, raw_dir: Path,
                 start_at: float, length_s: float, port: int):
        self.flow, self.lab, self.metrics, self.port = flow, lab, metrics, port
        self.start_at, self.end_at = start_at, start_at + length_s
        self.dst_ip = str(lab.hosts[flow.dst].address.ip)
        self.raw_client = raw_dir / f"iperf3-{flow.id}-client.jsonl"
        self.raw_server = raw_dir / f"iperf3-{flow.id}-server.jsonl"
        self.udp = flow.type == "iperf3-udp"
        self.source = flow.type
        self.attempts = 0
        self.errors: list[str] = []

    # --- commands ---------------------------------------------------------------------------
    def server_argv(self) -> list[str]:
        return ["iperf3", "-s", "-1", "-p", str(self.port), "--json-stream", "-i", f"{self.flow.interval:g}"]

    def client_argv(self, seconds: float) -> list[str]:
        f = self.flow
        argv = ["iperf3", "-c", self.dst_ip, "-p", str(self.port), "-t", f"{seconds:.1f}",
                "-i", f"{f.interval:g}", "--json-stream", "--connect-timeout", "3000"]
        if self.udp:
            argv += ["-u", "-b", f"{f.rate:.0f}"]
            if f.length:
                argv += ["-l", str(f.length)]
        else:
            argv += ["-P", str(f.streams)]
            if f.congestion:
                argv += ["-C", f.congestion]
        return argv

    # --- running ----------------------------------------------------------------------------
    async def run(self) -> None:
        await proc.sleep_until(self.start_at)
        try:
            while self.end_at - time.time() >= MIN_ATTEMPT_S:
                if self.attempts:
                    self.metrics.sample(time.time(), self.source, self.flow.id, "restart", 1)
                self.attempts += 1
                started = time.time()
                await self._attempt(self.end_at - started)
                if self.end_at - time.time() >= MIN_ATTEMPT_S:
                    await asyncio.sleep(RETRY_PAUSE_S)    # it ended early: retry after a pause
        finally:
            await self._stop_processes()

    async def _attempt(self, seconds: float) -> None:
        server_parse = udp_server_samples if self.udp else tcp_server_samples
        client_parse = udp_client_samples if self.udp else tcp_client_samples
        loss = UdpLoss(self.flow.interval, lambda ts, m, v: self.metrics.sample(ts, self.source, self.flow.id, m, v))
        server = await proc.start(self.lab, self.flow.dst, self.server_argv())
        server_task = asyncio.create_task(
            self._pump(server, self.raw_server, server_parse, loss.server if self.udp else None))
        await asyncio.sleep(SERVER_START_S)
        client = await proc.start(self.lab, self.flow.src, self.client_argv(seconds))
        client_task = asyncio.create_task(
            self._pump(client, self.raw_client, client_parse, loss.client if self.udp else None))
        try:
            # The client ends by itself after `seconds`; a hung control connection must not
            # hold the flow forever.
            await asyncio.wait_for(asyncio.shield(client_task), seconds + 20)
        except TimeoutError:
            self.errors.append(f"attempt {self.attempts}: client did not finish; killed")
        try:
            # After a normal end the server finishes by itself; after a failed client it
            # never will, so don't wait for it.
            if client.returncode == 0:
                await asyncio.wait_for(asyncio.shield(server_task), 3)
        except TimeoutError:
            pass
        finally:
            for p, pattern in ((client, f"iperf3 -c {self.dst_ip} -p {self.port} "),
                               (server, f"iperf3 -s -1 -p {self.port} ")):
                if p.returncode is None:
                    await proc.pkill(self.lab, self.flow.src if p is client else self.flow.dst, pattern)
                    await proc.kill(p)
            for t in (client_task, server_task):
                t.cancel()
            await asyncio.gather(client_task, server_task, return_exceptions=True)
        if client.returncode not in (0, None):
            err = (await client.stderr.read()).decode(errors="replace").strip() if client.stderr else ""
            self.errors.append(f"attempt {self.attempts}: client exit {client.returncode} {err}".strip())

    async def _pump(self, p: asyncio.subprocess.Process, raw_path: Path, parse, also=None) -> None:
        with open(raw_path, "a", buffering=1) as raw:
            def on_line(line: str, ts: float) -> None:
                raw.write(line + "\n")
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    return
                if event.get("event") == "error" and "terminated by signal" not in str(event.get("data")):
                    self.errors.append(f"attempt {self.attempts}: {event.get('data')}")     # not our own kill
                for metric, value in parse(event):
                    self.metrics.sample(ts, self.source, self.flow.id, metric, value)
                if also is not None:
                    also(event, ts)
            await proc.stream_lines(p, on_line)
            await p.wait()

    async def _stop_processes(self) -> None:
        await proc.pkill(self.lab, self.flow.src, f"iperf3 -c {self.dst_ip} -p {self.port} ")
        await proc.pkill(self.lab, self.flow.dst, f"iperf3 -s -1 -p {self.port} ")
