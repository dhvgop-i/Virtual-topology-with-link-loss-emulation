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
