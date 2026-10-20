"""Fault primitive API (docs/CONTRACTS.md, section 4)."""
from .actions import PLANNERS, FaultError
from .injector import EventLog, FaultInjector, Handle, NullLog
from .jsonl import JsonlLog

ACTIONS = tuple(PLANNERS)

__all__ = ["ACTIONS", "EventLog", "FaultError", "FaultInjector", "Handle", "JsonlLog", "NullLog"]
