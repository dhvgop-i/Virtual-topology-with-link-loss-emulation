"""Append-only JSONL writers for a run's state.jsonl and metrics.jsonl.
events.jsonl uses labctl.faults.JsonlLog, which the injector and the scheduler share."""
from __future__ import annotations

import json
from pathlib import Path


class JsonlWriter:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._fh = open(self.path, "a", buffering=1 << 16)
        self.lines = 0

    def write(self, record: dict) -> None:
        self._fh.write(json.dumps(record, separators=(",", ":")) + "\n")
        self.lines += 1

    def flush(self) -> None:
        self._fh.flush()

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


class MetricsLog(JsonlWriter):
    """metrics.jsonl: {"ts", "source", "flow", "metric", "value"} per sample."""

    def sample(self, ts: float, source: str, flow: str, metric: str, value: float) -> None:
        self.write({"ts": round(ts, 6), "source": source, "flow": flow, "metric": metric,
                    "value": round(float(value), 6)})


def read_jsonl(path: str | Path):
    """Yield the records of a JSONL file, skipping a torn last line (a run that was killed)."""
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue
