"""Minimal JSONL event log for manual use and tests. The orchestrator (Person B)
may pass its own writer instead; anything with .write(dict) works."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TextIO


class JsonlLog:
    def __init__(self, path: str | Path | None = None, echo: TextIO | None = None):
        self._fh = open(path, "a", buffering=1) if path else None
        self._echo = echo
        self.records: list[dict] = []

    def write(self, record: dict) -> None:
        line = json.dumps(record, separators=(",", ":"))
        self.records.append(record)
        if self._fh:
            self._fh.write(line + "\n")
        if self._echo:
            print(line, file=self._echo, flush=True)

    def close(self) -> None:
        if self._fh:
            self._fh.close()


def stderr_log() -> JsonlLog:
    return JsonlLog(echo=sys.stderr)
