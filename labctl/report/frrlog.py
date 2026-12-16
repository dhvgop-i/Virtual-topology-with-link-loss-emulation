"""FRR log lines: UTC wall-clock timestamps -> epoch, OSPF
adjacency changes and SPF runs. Lines are matched by FRR message id, not by text."""
from __future__ import annotations

import re
from calendar import timegm
from dataclasses import dataclass
from pathlib import Path

_LINE = re.compile(r"^(\d{4})/(\d\d)/(\d\d) (\d\d):(\d\d):(\d\d)\.(\d{3}) (\w+): \[([A-Z0-9]{5}-[A-Z0-9]{5})\] (.*)$")
ADJ_CHANGE = "Y05P2-YJVXY"
SPF_START = "P43T9-HM2M6"
SPF_REASON = "GWR1S-5R9KH"
SPF_END = "HRX11-4AW3M"
_ADJ = re.compile(r"AdjChg: Nbr (\S+), NbrIP (\S+) \(\S+\) on (\w+):\S+: (\S+) -> (\S+) \(([^)]*)\)")


@dataclass(frozen=True)
class LogLine:
    ts: float
    daemon: str
    msgid: str
    text: str


def parse_line(line: str) -> LogLine | None:
    m = _LINE.match(line)
    if not m:
        return None
    y, mo, d, h, mi, s, ms = (int(x) for x in m.groups()[:7])
    ts = timegm((y, mo, d, h, mi, s, 0, 0, 0)) + ms / 1000
    return LogLine(ts, m.group(8), m.group(9), m.group(10))


@dataclass(frozen=True)
class AdjChange:
    ts: float
    router: str
    neighbor: str        # router name when the router id is 10.255.0.X, else the id
    iface: str
    old: str
    new: str
    reason: str


@dataclass(frozen=True)
class SpfRun:
    ts: float            # the SPF timer fired
    router: str
    usecs: int | None
    reason: str | None


def _router_name(router_id: str) -> str:
    m = re.fullmatch(r"10\.255\.0\.(\d+)", router_id)
    return f"r{m.group(1)}" if m else router_id


def read_log(path: str | Path, router: str) -> tuple[list[AdjChange], list[SpfRun]]:
    adj, spf = [], []
    open_spf: dict | None = None
    with open(path, errors="replace") as fh:
        for raw in fh:
            ln = parse_line(raw.rstrip("\n"))
            if ln is None:
                continue
            if ln.msgid == ADJ_CHANGE:
                m = _ADJ.search(ln.text)
                if m:
                    adj.append(AdjChange(ln.ts, router, _router_name(m.group(1)), m.group(3),
                                         m.group(4), m.group(5), m.group(6)))
            elif ln.msgid == SPF_START:
                if open_spf is not None:
                    spf.append(SpfRun(open_spf["ts"], router, open_spf.get("usecs"), open_spf.get("reason")))
                open_spf = {"ts": ln.ts}
            elif ln.msgid == SPF_END and open_spf is not None:
                m = re.search(r"(\d+)\s*$", ln.text)
                open_spf["usecs"] = int(m.group(1)) if m else None
            elif ln.msgid == SPF_REASON and open_spf is not None:
                open_spf["reason"] = ln.text.split(":", 1)[-1].strip()
    if open_spf is not None:
        spf.append(SpfRun(open_spf["ts"], router, open_spf.get("usecs"), open_spf.get("reason")))
    return adj, spf


def significant(changes: list[AdjChange]) -> list[AdjChange]:
    """Changes into or out of Full (the ones that move routes), not the intermediate steps."""
    return [c for c in changes if "Full" in (c.old, c.new) or c.new in ("Deleted", "Down")]
