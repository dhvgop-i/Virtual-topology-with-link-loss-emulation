"""Manual fault injection against the running lab.

  python -m labctl.faults ACTION TARGET [key=value ...] [--for SECONDS] [--log FILE]

Applies the fault, keeps it for --for seconds (default: until Ctrl+C), then reverts it.
Background faults (link_flap with a count, node_reboot) also end when they complete.
Values are parsed as JSON where possible, e.g.:

  python -m labctl.faults link_down r2-r4 --for 20
  python -m labctl.faults link_quality r1-r2 delay_ms=50 loss_pct=2 --for 30
  python -m labctl.faults link_quality r1-r2 'ge={"p_pct":2,"r_pct":30}' --for 30
  python -m labctl.faults link_silent r2-r4 --for 60
  python -m labctl.faults link_flap r2-r3 down_s=1 'up_s=[2,6]' count=5 speedup=0.8
  python -m labctl.faults daemon_freeze r2 daemon=ospfd --for 20
  python -m labctl.faults node_freeze r2 --for 20
  python -m labctl.faults node_reboot r2 down_s=10
  python -m labctl.faults ospf_cost r1-r2 cost=200 --for 30
"""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys

from ..topology import Lab
from . import ACTIONS, FaultError, FaultInjector, JsonlLog


def _parse_kv(items: list[str]) -> dict:
    out = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            raise SystemExit(f"params must be key=value, got {item!r}")
        try:
            out[key] = json.loads(value)
        except json.JSONDecodeError:
            out[key] = value
    return out


async def _main(args: argparse.Namespace) -> int:
    lab = Lab.load(args.topology)
    log = JsonlLog(args.log, echo=sys.stdout)
    inj = FaultInjector(lab, log)
    try:
        h = await inj.apply(args.action, args.target, _parse_kv(args.params))
    except FaultError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    print(f"# {h.action} on {h.target} active as {h.id}; "
          f"{'reverting in %gs' % args.duration if args.duration else 'Ctrl+C to revert'}", file=sys.stderr)
    waits = [asyncio.create_task(stop.wait()), asyncio.create_task(h.finished.wait())]
    await asyncio.wait(waits, timeout=args.duration, return_when=asyncio.FIRST_COMPLETED)
    for w in waits:
        w.cancel()
    await inj.revert_all()
    log.close()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="python -m labctl.faults", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=ACTIONS)
    p.add_argument("target", help="link (r2-r4 or r2:eth2<->r4:eth1) or router (r3)")
    p.add_argument("params", nargs="*", help="key=value action parameters")
    p.add_argument("--for", dest="duration", type=float, default=None, help="seconds before reverting")
    p.add_argument("--log", default=None, help="append events to this JSONL file")
    p.add_argument("--topology", default="lab/topology.yaml")
    return asyncio.run(_main(p.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
