"""Manual helper: python -m labctl.topology {render,deploy,destroy,status} [--ospf PROFILE]."""
from __future__ import annotations

import argparse
import sys

from .lab import Lab, LabError


def main() -> int:
    p = argparse.ArgumentParser(prog="python -m labctl.topology", description=__doc__)
    p.add_argument("command", choices=["render", "deploy", "destroy", "status"])
    p.add_argument("--ospf", default="default", help="OSPF profile from topology.yaml (default: %(default)s)")
    p.add_argument("--topology", default="lab/topology.yaml")
    p.add_argument("--timeout", type=float, default=90, help="convergence timeout for deploy (s)")
    args = p.parse_args()

    lab = Lab.load(args.topology)
    try:
        if args.command == "render":
            print(f"rendered {lab.render(args.ospf)}")
        elif args.command == "deploy":
            lab.render(args.ospf)
            print(f"deploying {lab.name} (OSPF profile {args.ospf}) ...")
            lab.deploy()
            print(f"converged in {lab.wait_converged(args.timeout):.1f}s")
        elif args.command == "destroy":
            lab.render(args.ospf)
            lab.destroy()
            print(f"destroyed {lab.name}")
        elif args.command == "status":
            if not lab.is_deployed():
                print(f"{lab.name} is not deployed")
                return 1
            print(f"OSPF profile: {lab.ospf_profile}")
            for link in lab.links:
                tag = " (override)" if link.canonical in lab.medium_overrides else ""
                print(f"{link.alias:6} {lab.medium(link.alias):9}{tag} netem {' '.join(lab.baseline_args(link.alias)) or '-'}")
            problems = lab.check_baselines()
            print("baselines: all in force" if not problems else "baselines NOT in force:\n  " + "\n  ".join(problems))
            for r in lab.routers:
                print(f"{r}: {lab.ospf_full_neighbors(r)}/{len(lab.topo.links_of(r))} OSPF neighbors Full")
            for a in lab.hosts:
                for b in lab.hosts:
                    if a != b:
                        print(f"{a} -> {b}: {'ok' if lab.ping(a, b) else 'UNREACHABLE'}")
    except LabError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
