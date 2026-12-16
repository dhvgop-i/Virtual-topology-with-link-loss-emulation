"""netem argument building, shared by link baselines (topology) and faults.

One place decides how link parameters become `tc qdisc ... netem` arguments,
so a fault reverted to the baseline produces exactly the baseline's qdisc.
"""
from __future__ import annotations

import math

MTU_BYTES = 1500
DEFAULT_LIMIT = 1000          # netem's own default queue limit, in packets


def limit_packets(rate_mbit: float | None, delay_ms: float, jitter_ms: float,
                  buffer_ms: float | None) -> int:
    """Queue limit in packets. netem's limit covers the delay line too, so it is
    sized for (delay + jitter + buffer) at the link rate, in full-size packets."""
    if not rate_mbit or buffer_ms is None:
        return DEFAULT_LIMIT
    seconds = (delay_ms + jitter_ms + buffer_ms) / 1000
    return max(10, math.ceil(rate_mbit * 1e6 * seconds / (8 * MTU_BYTES)))


def netem_args(*, rate_mbit: float | None = None, delay_ms: float = 0, jitter_ms: float = 0,
               buffer_ms: float | None = None, loss_pct: float = 0, loss_corr_pct: float = 0,
               ge: dict | None = None, corrupt_pct: float = 0, reorder_pct: float = 0,
               duplicate_pct: float = 0) -> list[str]:
    """Arguments after `netem` (callers use is_shaped() to decide whether a link needs netem at all)."""
    args: list[str] = []
    if delay_ms:
        args += ["delay", f"{delay_ms:g}ms"]
        if jitter_ms:
            args += [f"{jitter_ms:g}ms"]
    if ge:
        args += ["loss", "gemodel", f"{ge['p_pct']:g}%", f"{ge['r_pct']:g}%",
                 f"{ge.get('bad_loss_pct', 100):g}%", f"{ge.get('good_loss_pct', 0):g}%"]
    elif loss_pct:
        args += ["loss", f"{loss_pct:g}%"]
        if loss_corr_pct:
            args += [f"{loss_corr_pct:g}%"]
    if rate_mbit:
        args += ["rate", f"{rate_mbit:g}mbit"]
    if corrupt_pct:
        args += ["corrupt", f"{corrupt_pct:g}%"]
    if reorder_pct:
        args += ["reorder", f"{reorder_pct:g}%"]
    if duplicate_pct:
        args += ["duplicate", f"{duplicate_pct:g}%"]
    # `tc qdisc replace` / `change` on an existing netem keep corrupt, reorder and rate
    # when they are not mentioned (verified on kernel 6.16), so a revert would leave
    # them behind. Reset them explicitly whenever we write a netem qdisc.
    if not corrupt_pct:
        args += ["corrupt", "0%"]
    if not reorder_pct:
        args += ["reorder", "0%"]
    if not rate_mbit:
        args += ["rate", "0bit"]
    limit = limit_packets(rate_mbit, delay_ms, jitter_ms, buffer_ms)
    if limit != DEFAULT_LIMIT:
        args += ["limit", str(limit)]
    return args


def is_shaped(**params) -> bool:
    """True if these parameters need a netem qdisc at all (False = leave the link unshaped)."""
    return any(params.get(k) for k in ("rate_mbit", "delay_ms", "jitter_ms", "loss_pct", "ge",
                                        "corrupt_pct", "reorder_pct", "duplicate_pct"))


# --- per link end: a control band and a data band ---------------------------------------------
# Every router link end has
#   root 1: prio (2 bands; the priomap sends everything to band 2 = class 1:2)
#     1:1 -> 10: netem   control: OSPF, BFD, ARP. The link's delay, jitter and loss, no rate and
#                        no shared queue: real routers send their own control traffic ahead of
#                        the data (IP precedence 6), so overload delays it but doesn't drop it.
#     1:2 -> 20: netem   data: the full link parameters (rate, queue, impairments).
# With control priority off there are no filters: everything shares the data band's FIFO (the
# behaviour of a router without control-plane protection).
CONTROL, DATA = ("1:1", "10:"), ("1:2", "20:")
PRIOMAP = " ".join(["1"] * 16)
CONTROL_FILTERS = (
    "protocol ip prio 1 u32 match ip protocol 89 0xff flowid 1:1",                       # OSPF
    "protocol ip prio 2 u32 match ip protocol 17 0xff match ip dport 3784 0xffff flowid 1:1",  # BFD
    "protocol ip prio 3 u32 match ip protocol 17 0xff match ip dport 3785 0xffff flowid 1:1",  # BFD echo
    "protocol arp prio 4 matchall classid 1:1",                                          # ARP
)


def control_args(**params) -> list[str]:
    """The control band's netem: the same delay, jitter and loss as the link, no rate or queue."""
    return netem_args(**{**params, "rate_mbit": None, "buffer_ms": None})


def set_bands(iface: str, params: dict, verb: str = "change") -> str:
    """Shell command that sets both bands of one link end to `params` (link_quality fields)."""
    data = " ".join(netem_args(**params))
    ctrl = " ".join(control_args(**params))
    return (f"tc qdisc {verb} dev {iface} parent {DATA[0]} handle {DATA[1]} netem {data} && "
            f"tc qdisc {verb} dev {iface} parent {CONTROL[0]} handle {CONTROL[1]} netem {ctrl}")


def build_bands(iface: str, params: dict, control_priority: bool) -> str:
    """Shell command that (re)builds a link end's qdisc tree with `params` as the baseline."""
    data = " ".join(netem_args(**params))
    ctrl = " ".join(control_args(**params))
    cmds = [f"tc qdisc del dev {iface} root 2>/dev/null; true",
            f"tc qdisc add dev {iface} root handle 1: prio bands 2 priomap {PRIOMAP}",
            f"tc qdisc add dev {iface} parent {CONTROL[0]} handle {CONTROL[1]} netem {ctrl}",
            f"tc qdisc add dev {iface} parent {DATA[0]} handle {DATA[1]} netem {data}"]
    if control_priority:
        cmds += [f"tc filter add dev {iface} parent 1: {f}" for f in CONTROL_FILTERS]
    return cmds[0] + " && " + " && ".join(cmds[1:])
