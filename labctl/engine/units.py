"""Units in profiles: durations as "500ms", "20s", "2m";
rates as "500K", "50M", "1G" (bits per second)."""
from __future__ import annotations

import re

_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)\s*$")
_DURATION_FACTOR = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
_RATE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMG]?)\s*$")
_RATE_FACTOR = {"": 1, "K": 1e3, "M": 1e6, "G": 1e9}


def parse_duration(value: str | int | float) -> float:
    """'500ms' -> 0.5, '20s' -> 20.0, '2m' -> 120.0. A bare 0 is accepted as 0 s."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == 0:
            return 0.0
        raise ValueError(f"duration {value!r} needs a unit (ms, s, m, h), e.g. '{value}s'")
    m = _DURATION.match(str(value))
    if not m:
        raise ValueError(f"bad duration {value!r}: use a number with ms, s, m or h, e.g. '500ms', '20s'")
    return float(m.group(1)) * _DURATION_FACTOR[m.group(2)]


def parse_rate(value: str | int | float) -> float:
    """'50M' -> 50e6 bits/s. A bare number is bits/s."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    m = _RATE.match(str(value).upper())
    if not m:
        raise ValueError(f"bad rate {value!r}: use bits/s with an optional K, M or G suffix, e.g. '50M'")
    return float(m.group(1)) * _RATE_FACTOR[m.group(2)]


def format_duration(seconds: float) -> str:
    if seconds < 1 and seconds != 0:
        return f"{seconds * 1000:g}ms"
    return f"{seconds:g}s"
