"""Lifecycle of the emulated network: render, deploy, converge, destroy.

This is the topology API of docs/CONTRACTS.md, section 3.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import jinja2
import yaml

from .model import Endpoint, Host, Link, Medium, Topology, router_id
from .netem import CONTROL, CONTROL_FILTERS, DATA, build_bands, is_shaped, netem_args


# FRR debug categories enabled on every router: 'debug ospf event' logs each
# SPF run (FRR 10 has no 'debug ospf spf'). Start: "SPF: Timer (SPF calculation expire)"
# [P43T9-HM2M6], reason: "Reason(s) for SPF" [GWR1S-5R9KH], end: "SPF Processing Time"
# [HRX11-4AW3M]. About 9 lines/s idle with the tuned timers, ~300 lines per SPF run.
# Set at enable level: in FRR 10.7 the same line in frr.conf does not switch it on, and a
# daemon restart (node_reboot) loses it.
DEBUG_COMMANDS = ("debug ospf event",)
# vtysh connects to every daemon, watchfrr included, and blocks while any of them is
# frozen (daemon_freeze, node_reboot). `vtysh -d ospfd` talks to ospfd alone and fails
# fast ("ospfd is not running", exit 1) when it is down.


class LabError(RuntimeError):
    """Deploying, destroying or inspecting the lab failed."""


@dataclass(frozen=True)
class RouterIface:
    """One configured router interface, as seen by the FRR template."""

    name: str
    address: str
    description: str
    cost: int | None = None
    passive: bool = False


@dataclass(frozen=True)
class RouterView:
    name: str
    loopback: str
    interfaces: list[RouterIface]


@dataclass(frozen=True)
class HostView:
    name: str
    router: str
    router_iface: str
    iface: str
    address: str
    gateway: str


def read_versions(path: Path) -> dict[str, str]:
    """Parse setup/versions.env (plain KEY=value lines)."""
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip().strip('"')
    return out


class Lab:
    """The emulated network described by lab/topology.yaml."""

    def __init__(self, topo: Topology, topology_file: Path, versions: dict[str, str]):
        self.topo = topo
        self.topology_file = topology_file
        self.lab_dir = topology_file.parent
        self.versions = versions
        self.ospf_profile: str | None = None
        self.build_dir: Path | None = None
        self.medium_overrides: dict[str, str] = {}      # canonical link -> medium name
        self.control_priority: bool = topo.control_priority

    # --- construction ----------------------------------------------------------
    @classmethod
    def load(cls, topology_file: str | Path = "lab/topology.yaml") -> Lab:
        """Parse and validate the topology. If a lab is deployed (lab/build/deployed.json),
        pick up its OSPF profile and medium overrides, so every tool sees the same baselines."""
        path = Path(topology_file).resolve()
        topo = Topology.model_validate(yaml.safe_load(path.read_text()))
        versions = read_versions(path.parent.parent / "setup" / "versions.env")
        lab = cls(topo, path, versions)
        state = lab._state_file
        if state.exists():
            try:
                data = json.loads(state.read_text())
                lab.ospf_profile = data["ospf_profile"]
                lab.build_dir = lab.lab_dir / "build" / lab.ospf_profile
                lab.medium_overrides = lab._check_overrides(data.get("medium_overrides", {}))
                lab.control_priority = bool(data.get("control_priority", topo.control_priority))
            except (KeyError, ValueError, LabError):
                pass                      # stale or foreign state file: ignore it
        return lab

    @property
    def _state_file(self) -> Path:
        return self.lab_dir / "build" / "deployed.json"

    # --- names -----------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.topo.name

    @property
    def routers(self) -> list[str]:
        return list(self.topo.routers)

    @property
    def hosts(self) -> dict[str, Host]:
        return dict(self.topo.hosts)

    @property
    def links(self) -> list[Link]:
        return list(self.topo.links)

    def container(self, node: str) -> str:
        if node not in self.topo.routers and node not in self.topo.hosts:
            raise KeyError(f"unknown node {node!r}")
        return f"clab-{self.name}-{node}"

    def resolve_link(self, target: str) -> Link:
        """Accepts the alias ``r2-r4`` (either order) or ``r2:eth2<->r4:eth1`` (either order)."""
        if "<->" in target:
            left, _, right = target.partition("<->")
            eps = {Endpoint.parse(left.strip()), Endpoint.parse(right.strip())}
            for link in self.topo.links:
                if {link.a, link.b} == eps:
                    return link
        else:
            nodes = frozenset(target.split("-"))
            for link in self.topo.links:
                if frozenset((link.a.node, link.b.node)) == nodes and len(nodes) == 2:
                    return link
        raise KeyError(f"no such link {target!r} (known: {', '.join(l.alias for l in self.topo.links)})")

    def resolve_node(self, target: str) -> str:
        self.container(target)
        return target

    def resolve_router(self, target: str) -> str:
        if target not in self.topo.routers:
            raise KeyError(f"no such router {target!r} (known: {', '.join(self.topo.routers)})")
        return target

    def data_ifaces(self, router: str) -> list[str]:
        """A router's data interfaces: its links and host LANs (not lo, not eth0 = management)."""
        ifaces = [link.endpoint_of(router).iface for link in self.topo.links_of(router)]
        ifaces += [h.router_iface for h in self.topo.hosts.values() if h.router == router]
        return sorted(ifaces, key=lambda i: (len(i), i))

    # --- media -----------------------------------------------------------------
    def _check_overrides(self, overrides: dict[str, str] | None) -> dict[str, str]:
        out = {}
        for target, medium in (overrides or {}).items():
            try:
                link = self.resolve_link(target)
            except (KeyError, ValueError) as e:
                raise LabError(f"medium override: {e}") from None
            if medium not in self.topo.media:
                raise LabError(f"medium override for {link.alias}: unknown medium {medium!r} "
                               f"(known: {', '.join(self.topo.media)})")
            out[link.canonical] = medium
        return out

    def medium(self, target: str) -> str:
        """Medium name of a link, after the current overrides."""
        link = self.resolve_link(target)
        return self.medium_overrides.get(link.canonical, link.medium)

    def medium_spec(self, target: str) -> Medium:
        return self.topo.media[self.medium(target)]

    def baseline(self, target: str) -> dict:
        """The link's baseline as link_quality fields, e.g.
        {"rate_mbit": 150, "delay_ms": 2, "jitter_ms": 1, "buffer_ms": 100}."""
        return self.medium_spec(target).baseline()

    def ospf_cost(self, target: str) -> int:
        """The link's OSPF cost as configured in topology.yaml."""
        return self.resolve_link(target).cost

    # --- render ----------------------------------------------------------------
    def _router_views(self) -> list[RouterView]:
        views = []
        for r in self.topo.routers:
            ifaces = []
            for link in self.topo.links_of(r):
                ep, peer = link.endpoint_of(r), link.peer_of(r)
                ifaces.append(RouterIface(
                    name=ep.iface, address=str(link.address_of(r)), cost=link.cost,
                    description=f"to {peer.node} ({link.role}, {self.medium(link.canonical)}, {link.alias})"))
            for hname, h in self.topo.hosts.items():
                if h.router == r:
                    ifaces.append(RouterIface(
                        name=h.router_iface, address=str(h.router_address), passive=True,
                        description=f"LAN of {hname}"))
            ifaces.sort(key=lambda i: (len(i.name), i.name))
            views.append(RouterView(name=r, loopback=router_id(r), interfaces=ifaces))
        return views

    def _host_views(self) -> list[HostView]:
        return [HostView(name=n, router=h.router, router_iface=h.router_iface, iface=h.iface,
                         address=str(h.address), gateway=str(h.gateway))
                for n, h in self.topo.hosts.items()]

    def render(self, ospf_profile: str = "default", medium_overrides: dict[str, str] | None = None,
               control_priority: bool | None = None) -> Path:
        """Write lab/build/<profile>/ (clab topology, frr.conf per router, daemons, log dirs,
        media.json). medium_overrides ({"r1-r3": "wifi"}) apply to this lab until the next render."""
        if ospf_profile not in self.topo.ospf_profiles:
            raise LabError(f"unknown OSPF profile {ospf_profile!r} "
                           f"(known: {', '.join(self.topo.ospf_profiles)})")
        self.medium_overrides = self._check_overrides(medium_overrides)
        self.control_priority = self.topo.control_priority if control_priority is None else control_priority
        out = self.lab_dir / "build" / ospf_profile
        out.mkdir(parents=True, exist_ok=True)
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(self.lab_dir / "templates"),
            trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True,
            undefined=jinja2.StrictUndefined)
        profile = self.topo.ospf_profiles[ospf_profile]
        routers = self._router_views()
        ctx = dict(topo=self.topo, routers=routers, hosts=self._host_views(),
                   profile=profile, profile_name=ospf_profile,
                   frr_image=self.versions["FRR_IMAGE"], host_image=self.versions["HOST_IMAGE"])

        (out / f"{self.name}.clab.yml").write_text(env.get_template("netlab.clab.yml.j2").render(ctx))
        (out / "daemons").write_text(env.get_template("daemons.j2").render(ctx))
        (out / "vtysh.conf").write_text("service integrated-vtysh-config\n")
        for r in routers:
            (out / r.name).mkdir(exist_ok=True)
            (out / r.name / "frr.conf").write_text(env.get_template("frr.conf.j2").render(ctx, r=r))
        (out / "media.json").write_text(json.dumps(self.effective_media(), indent=2) + "\n")
        self.ospf_profile, self.build_dir = ospf_profile, out
        # Log dirs are only created here, never emptied: a running lab has them
        # bind-mounted. deploy() starts them fresh.
        self._prepare_logs(fresh=False)
        return out

    def _prepare_logs(self, fresh: bool) -> None:
        assert self.build_dir is not None
        for r in self.topo.routers:
            logdir = self.build_dir / "logs" / r
            if fresh and logdir.exists():
                shutil.rmtree(logdir)
            logdir.mkdir(parents=True, exist_ok=True)
            # FRR runs as uid 100 in the container and must be able to write here.
            os.chmod(logdir, 0o777)
            # Pre-create the log: FRR would create it 0600 as its own uid, unreadable
            # from the host. An existing file keeps its mode when FRR appends to it.
            logfile = logdir / "frr.log"
            logfile.touch()
            os.chmod(logfile, 0o666)

    @property
    def clab_file(self) -> Path:
        if self.build_dir is None:
            raise LabError("render() the lab first")
        return self.build_dir / f"{self.name}.clab.yml"

    def frr_log(self, router: str) -> Path:
        """Host path of a router's FRR log (bind-mounted /var/log/frr/frr.log)."""
        if self.build_dir is None:
            raise LabError("render() the lab first")
        return self.build_dir / "logs" / router / "frr.log"

    def effective_media(self) -> dict[str, dict]:
        """Per link: medium name, whether it is overridden, and the baseline (for the run record)."""
        return {link.canonical: {"alias": link.alias, "medium": self.medium(link.canonical),
                                 "overridden": link.canonical in self.medium_overrides,
                                 "baseline": self.baseline(link.canonical)}
                for link in self.topo.links}

    def baseline_args(self, target: str) -> list[str]:
        """netem arguments of the link's baseline ([] = unshaped: no qdisc at all)."""
        base = self.baseline(target)
        return netem_args(**base) if is_shaped(**base) else []

    # --- deploy / destroy ------------------------------------------------------
    def deploy(self) -> None:
        """Deploy (or redeploy) the lab from the rendered build dir, then apply every
        link's baseline (both ends) and check it is in force. FRR logs start empty."""
        if self.build_dir is None:
            self.render()
        self._prepare_logs(fresh=True)   # --reconfigure recreates the containers and their mounts
        res = _run(["containerlab", "deploy", "-t", str(self.clab_file), "--reconfigure"], timeout=300)
        if res.returncode != 0:
            raise LabError(f"containerlab deploy failed:\n{res.stdout}{res.stderr}")
        self._state_file.write_text(json.dumps(
            {"ospf_profile": self.ospf_profile, "medium_overrides": self.medium_overrides,
             "control_priority": self.control_priority}) + "\n")
        self.apply_baselines()
        for r in self.topo.routers:
            self.enable_debug_logging(r)
        problems = self.check_baselines()
        if problems:
            raise LabError("link baselines not in force after deploy:\n  " + "\n  ".join(problems))

    def enable_debug_logging(self, router: str) -> None:
        """Switch on DEBUG_COMMANDS (SPF runs in frr.log) on a running router."""
        args = [a for c in DEBUG_COMMANDS for a in ("-c", c)]
        res = self.exec(router, "vtysh", "-d", "ospfd", *args)
        if res.returncode != 0:
            raise LabError(f"{router}: enabling debug logging failed: {(res.stdout + res.stderr).strip()}")

    def apply_baselines(self) -> None:
        """(Re)build every router link end's qdisc tree with the link's baseline: a prio root
        with a control band and a data band (netem.build_bands)."""
        for link in self.topo.links:
            base = self.baseline(link.canonical)
            for ep in (link.a, link.b):
                script = build_bands(ep.iface, base, self.control_priority)
                res = self.exec(ep.node, "sh", "-c", script)
                if res.returncode != 0:
                    raise LabError(f"{ep}: building the qdisc tree failed: {res.stderr.strip()}")

    def link_qdiscs(self, node: str, iface: str) -> dict[str, dict]:
        """An interface's qdiscs by handle ("1:", "10:", "20:") as parsed `tc -j qdisc show`."""
        res = self.exec(node, "tc", "-j", "qdisc", "show", "dev", iface)
        try:
            return {q.get("handle"): q for q in json.loads(res.stdout or "[]")}
        except json.JSONDecodeError:
            return {}

    def link_qdisc(self, node: str, iface: str) -> dict | None:
        """The data band's netem of a link end (None if missing)."""
        q = self.link_qdiscs(node, iface).get(DATA[1])
        return q if q is not None and q.get("kind") == "netem" else None

    def check_baselines(self) -> list[str]:
        """Compare every router link end's qdisc tree with its baseline: the prio root, the
        data netem (rate, delay, jitter, limit, no impairment), the control netem (delay,
        jitter, no impairment) and the control filters. Returns the problems; empty = in force."""
        problems = []
        for link in self.topo.links:
            want = self.baseline(link.canonical)
            args = netem_args(**want)
            for ep in (link.a, link.b):
                qs = self.link_qdiscs(ep.node, ep.iface)
                if (qs.get("1:") or {}).get("kind") != "prio":
                    problems.append(f"{ep}: no prio root qdisc")
                    continue
                for band, handle in (("data", DATA[1]), ("control", CONTROL[1])):
                    q = qs.get(handle)
                    if q is None or q.get("kind") != "netem":
                        problems.append(f"{ep}: no {band} netem")
                        continue
                    opts = q.get("options", {})
                    delay_s = (opts.get("delay") or {}).get("delay", 0)
                    jitter_s = (opts.get("delay") or {}).get("jitter", 0)
                    if abs(delay_s * 1000 - want.get("delay_ms", 0)) > 0.01:
                        problems.append(f"{ep} {band}: delay {delay_s * 1000:g} ms, expected {want.get('delay_ms', 0):g}")
                    if abs(jitter_s * 1000 - want.get("jitter_ms", 0)) > 0.01:
                        problems.append(f"{ep} {band}: jitter {jitter_s * 1000:g} ms, expected {want.get('jitter_ms', 0):g}")
                    extra = [k for k in ("loss-gemodel", "loss-state") if k in opts]
                    extra += [k for k, field in (("loss-random", "loss"), ("corrupt", "corrupt"),
                                                 ("reorder", "reorder"), ("duplicate", "duplicate"))
                              if (opts.get(k) or {}).get(field, 0)]
                    if extra:
                        problems.append(f"{ep} {band}: unexpected {', '.join(extra)} (a fault is still active?)")
                    if band == "data":
                        rate_bps = (opts.get("rate") or {}).get("rate", 0) * 8
                        if "rate_mbit" in want and abs(rate_bps / 1e6 - want["rate_mbit"]) > 0.01 * want["rate_mbit"]:
                            problems.append(f"{ep}: rate {rate_bps / 1e6:g} Mbit/s, expected {want['rate_mbit']:g}")
                        if "limit" in args and opts.get("limit") != int(args[args.index("limit") + 1]):
                            problems.append(f"{ep}: limit {opts.get('limit')}, expected {args[args.index('limit') + 1]}")
                n = self._control_filters(ep.node, ep.iface)
                if n != (len(CONTROL_FILTERS) if self.control_priority else 0):
                    problems.append(f"{ep}: {n} control filters, expected "
                                    f"{len(CONTROL_FILTERS) if self.control_priority else 0}")
        return problems

    def _control_filters(self, node: str, iface: str) -> int:
        res = self.exec(node, "tc", "-j", "filter", "show", "dev", iface, "parent", "1:")
        try:
            return len({(f.get("protocol"), f.get("pref")) for f in json.loads(res.stdout or "[]")})
        except json.JSONDecodeError:
            return -1

    def destroy(self) -> None:
        """Remove the lab; safe to call when nothing is deployed."""
        if self.build_dir is not None and self.clab_file.exists():
            cmd = ["containerlab", "destroy", "-t", str(self.clab_file), "--cleanup"]
        else:
            cmd = ["containerlab", "destroy", "--name", self.name, "--cleanup"]
        res = _run(cmd, timeout=180)
        if res.returncode != 0 and "no containers found" not in (res.stdout + res.stderr).lower():
            raise LabError(f"containerlab destroy failed:\n{res.stdout}{res.stderr}")
        self._state_file.unlink(missing_ok=True)

    def deployed_config(self) -> tuple[str, dict[str, str], bool] | None:
        """(OSPF profile, canonical medium overrides, control priority) of the running lab,
        from lab/build/deployed.json; None when nothing is deployed."""
        if not self._state_file.exists() or not self.is_deployed():
            return None
        try:
            data = json.loads(self._state_file.read_text())
            return (data["ospf_profile"], dict(data.get("medium_overrides", {})),
                    bool(data.get("control_priority", self.topo.control_priority)))
        except (KeyError, ValueError):
            return None

    def is_deployed(self) -> bool:
        res = _run(["docker", "ps", "-q", "--filter", f"label=containerlab={self.name}"])
        return bool(res.stdout.strip())

    # --- runtime ---------------------------------------------------------------
    def exec(self, node: str, *cmd: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
        return _run(["docker", "exec", self.container(node), *cmd], timeout=timeout)

    def vtysh_json(self, router: str, command: str, daemon: str, timeout: float = 10) -> dict:
        """Run a `show ... json` command against ONE daemon (vtysh -d): plain vtysh blocks
        while any daemon of the router, watchfrr included, is frozen."""
        try:
            res = self.exec(router, "vtysh", "-d", daemon, "-c", command, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise LabError(f"{router}: vtysh -d {daemon} -c {command!r} timed out ({daemon} frozen?)") from None
        if res.returncode != 0:
            raise LabError(f"{router}: vtysh -d {daemon} -c {command!r} failed: "
                           f"{(res.stdout + res.stderr).strip()}")
        return json.loads(res.stdout or "{}")

    def ospf_full_neighbors(self, router: str) -> int:
        data = self.vtysh_json(router, "show ip ospf neighbor json", "ospfd")
        return sum(1 for entries in data.get("neighbors", {}).values() for e in entries
                   if str(e.get("nbrState", "")).startswith("Full"))

    def ping(self, src: str, dst: str, count: int = 1, timeout_s: int = 1) -> bool:
        dst_ip = str(self.topo.hosts[dst].address.ip) if dst in self.topo.hosts else dst
        res = self.exec(src, "ping", "-n", "-q", "-c", str(count), "-W", str(timeout_s), dst_ip,
                        timeout=count * timeout_s + 5)
        return res.returncode == 0

    def congestion_controls(self, node: str) -> list[str]:
        """TCP congestion control algorithms the kernel offers (it is shared by all containers)."""
        res = self.exec(node, "cat", "/proc/sys/net/ipv4/tcp_available_congestion_control")
        return res.stdout.split()

    def ensure_congestion_control(self, name: str, node: str | None = None) -> None:
        """Make sure TCP congestion control `name` (e.g. "bbr") is available before a run uses
        it. The lab's containers are privileged, so the kernel autoloads tcp_<name> when a
        process asks for it (measured: `iperf3 -C bbr` loaded tcp_bbr). If it isn't loaded
        yet, trigger that by setting the node's default to it and back."""
        node = node or next(iter(self.topo.hosts))
        if name in self.congestion_controls(node):
            return
        key = "net.ipv4.tcp_congestion_control"
        current = self.exec(node, "sysctl", "-n", key).stdout.strip() or "cubic"
        self.exec(node, "sysctl", "-w", f"{key}={name}")
        self.exec(node, "sysctl", "-w", f"{key}={current}")
        if name not in self.congestion_controls(node):
            raise LabError(f"TCP congestion control {name!r} is not available: is the kernel module "
                           f"tcp_{name} installed? (setup/verify.sh checks it)")

    def ospf_routes(self, router: str) -> dict[str, list[str]]:
        """OSPF routes in the RIB: prefix -> sorted next-hop interfaces."""
        data = self.vtysh_json(router, "show ip route ospf json", "zebra")
        return {prefix: sorted(nh.get("interfaceName", "") for e in entries if e.get("selected")
                               for nh in e.get("nexthops", []) if nh.get("active"))
                for prefix, entries in data.items()}

    def wait_converged(self, timeout: float = 90, settle_s: float = 3.0, poll_s: float = 0.5) -> float:
        """Block until (1) every router has all its OSPF neighbors Full, (2) every host
        pair can ping, and (3) no router's OSPF routes changed for settle_s seconds
        (Full adjacencies alone don't mean SPF has finished). Returns the seconds it
        took; raises LabError on timeout."""
        t0 = time.monotonic()
        expected = {r: len(self.topo.links_of(r)) for r in self.topo.routers}
        hosts = list(self.topo.hosts)
        pending = "OSPF adjacencies"
        last_rib, stable_since = None, None
        while time.monotonic() - t0 < timeout:
            try:
                missing = {r: n for r, n in expected.items() if self.ospf_full_neighbors(r) < n}
                if missing:
                    pending, last_rib = f"OSPF adjacencies on {', '.join(sorted(missing))}", None
                elif not all(self.ping(a, b) for a in hosts for b in hosts if a != b):
                    pending, last_rib = "host-to-host reachability", None
                else:
                    rib = {r: self.ospf_routes(r) for r in self.topo.routers}
                    now = time.monotonic()
                    if rib != last_rib:
                        last_rib, stable_since = rib, now
                    elif now - stable_since >= settle_s:
                        return now - t0
                    pending = f"routing tables to stay unchanged for {settle_s:g}s"
            except (LabError, json.JSONDecodeError, subprocess.TimeoutExpired):
                pending, last_rib = "FRR to start", None
            time.sleep(poll_s)
        raise LabError(f"not converged after {timeout:.0f}s: still waiting for {pending}")

    def copy_config_to(self, run_dir: str | Path) -> Path:
        """Copy topology.yaml and the rendered configs (without runtime files) into <run_dir>/lab/."""
        if self.build_dir is None:
            raise LabError("render() the lab first")
        dest = Path(run_dir) / "lab"
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.topology_file, dest / "topology.yaml")
        shutil.copytree(self.build_dir, dest / "build", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("logs", f"clab-{self.name}", "*.bak"))
        return dest


def _run(cmd: list[str], timeout: float = 60) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise LabError(f"{cmd[0]} not found; run setup/install.sh") from e
