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

from .model import Endpoint, Host, Link, Topology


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

    # --- construction ----------------------------------------------------------
    @classmethod
    def load(cls, topology_file: str | Path = "lab/topology.yaml") -> Lab:
        path = Path(topology_file).resolve()
        topo = Topology.model_validate(yaml.safe_load(path.read_text()))
        versions = read_versions(path.parent.parent / "setup" / "versions.env")
        return cls(topo, path, versions)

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

    # --- render ----------------------------------------------------------------
    def _router_views(self) -> list[RouterView]:
        views = []
        for r in self.topo.routers:
            ifaces = []
            for link in self.topo.links_of(r):
                ep, peer = link.endpoint_of(r), link.peer_of(r)
                ifaces.append(RouterIface(
                    name=ep.iface, address=str(link.address_of(r)), cost=link.cost,
                    description=f"to {peer.node} ({link.role}, {link.alias})"))
            for hname, h in self.topo.hosts.items():
                if h.router == r:
                    ifaces.append(RouterIface(
                        name=h.router_iface, address=str(h.router_address), passive=True,
                        description=f"LAN of {hname}"))
            ifaces.sort(key=lambda i: (len(i.name), i.name))
            n = int(r[1:])
            views.append(RouterView(name=r, loopback=f"10.255.0.{n}", interfaces=ifaces))
        return views

    def _host_views(self) -> list[HostView]:
        return [HostView(name=n, router=h.router, router_iface=h.router_iface, iface=h.iface,
                         address=str(h.address), gateway=str(h.gateway))
                for n, h in self.topo.hosts.items()]

    def render(self, ospf_profile: str = "default") -> Path:
        """Write lab/build/<profile>/ (clab topology, frr.conf per router, daemons, log dirs)."""
        if ospf_profile not in self.topo.ospf_profiles:
            raise LabError(f"unknown OSPF profile {ospf_profile!r} "
                           f"(known: {', '.join(self.topo.ospf_profiles)})")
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

    # --- deploy / destroy ------------------------------------------------------
    def deploy(self) -> None:
        """Deploy (or redeploy) the lab from the rendered build dir; FRR logs start empty."""
        if self.build_dir is None:
            self.render()
        self._prepare_logs(fresh=True)   # --reconfigure recreates the containers and their mounts
        res = _run(["containerlab", "deploy", "-t", str(self.clab_file), "--reconfigure"], timeout=300)
        if res.returncode != 0:
            raise LabError(f"containerlab deploy failed:\n{res.stdout}{res.stderr}")

    def destroy(self) -> None:
        """Remove the lab; safe to call when nothing is deployed."""
        if self.build_dir is not None and self.clab_file.exists():
            cmd = ["containerlab", "destroy", "-t", str(self.clab_file), "--cleanup"]
        else:
            cmd = ["containerlab", "destroy", "--name", self.name, "--cleanup"]
        res = _run(cmd, timeout=180)
        if res.returncode != 0 and "no containers found" not in (res.stdout + res.stderr).lower():
            raise LabError(f"containerlab destroy failed:\n{res.stdout}{res.stderr}")

    def is_deployed(self) -> bool:
        res = _run(["docker", "ps", "-q", "--filter", f"label=containerlab={self.name}"])
        return bool(res.stdout.strip())

    # --- runtime ---------------------------------------------------------------
    def exec(self, node: str, *cmd: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
        return _run(["docker", "exec", self.container(node), *cmd], timeout=timeout)

    def vtysh_json(self, router: str, command: str) -> dict:
        res = self.exec(router, "vtysh", "-c", command)
        if res.returncode != 0:
            raise LabError(f"{router}: vtysh -c {command!r} failed: {res.stderr.strip()}")
        return json.loads(res.stdout or "{}")

    def ospf_full_neighbors(self, router: str) -> int:
        data = self.vtysh_json(router, "show ip ospf neighbor json")
        return sum(1 for entries in data.get("neighbors", {}).values() for e in entries
                   if str(e.get("nbrState", "")).startswith("Full"))

    def ping(self, src: str, dst: str, count: int = 1, timeout_s: int = 1) -> bool:
        dst_ip = str(self.topo.hosts[dst].address.ip) if dst in self.topo.hosts else dst
        res = self.exec(src, "ping", "-n", "-q", "-c", str(count), "-W", str(timeout_s), dst_ip,
                        timeout=count * timeout_s + 5)
        return res.returncode == 0

    def ospf_routes(self, router: str) -> dict[str, list[str]]:
        """OSPF routes in the RIB: prefix -> sorted next-hop interfaces."""
        data = self.vtysh_json(router, "show ip route ospf json")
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
