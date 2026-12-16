"""Validated model of lab/topology.yaml."""
from __future__ import annotations

import re
from ipaddress import IPv4Address, IPv4Interface, IPv4Network

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ROUTER_RE = re.compile(r"^r(\d+)$")


class Endpoint(BaseModel):
    """One end of a link: ``<node>:<iface>``."""

    model_config = ConfigDict(frozen=True)

    node: str
    iface: str

    @classmethod
    def parse(cls, text: str) -> Endpoint:
        node, sep, iface = text.partition(":")
        if not sep or not node or not iface:
            raise ValueError(f"endpoint must look like 'r1:eth1', got {text!r}")
        return cls(node=node, iface=iface)

    def __str__(self) -> str:
        return f"{self.node}:{self.iface}"


def router_number(name: str) -> int:
    m = ROUTER_RE.match(name)
    if not m:
        raise ValueError(f"router names must look like 'r<number>', got {name!r}")
    return int(m.group(1))


def router_id(name: str) -> str:
    """OSPF router id of a router = its loopback, 10.255.0.<number>."""
    return f"10.255.0.{router_number(name)}"


class Medium(BaseModel):
    """Physical medium of a link: its baseline netem state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rate_mbit: float | None = Field(None, gt=0)      # None = not rate-limited
    delay_ms: float = Field(0, ge=0)
    jitter_ms: float = Field(0, ge=0)
    buffer_ms: float | None = Field(None, gt=0)      # queue depth at the link rate
    description: str = ""

    @model_validator(mode="after")
    def _check(self) -> Medium:
        if self.jitter_ms and not self.delay_ms:
            raise ValueError("jitter_ms needs delay_ms > 0")
        return self

    def baseline(self) -> dict:
        """The link_quality fields this medium sets (rate omitted when unlimited)."""
        out = {"delay_ms": self.delay_ms, "jitter_ms": self.jitter_ms}
        if self.rate_mbit is not None:
            out["rate_mbit"] = self.rate_mbit
        if self.buffer_ms is not None:
            out["buffer_ms"] = self.buffer_ms
        return out


class Link(BaseModel):
    """A point-to-point router link."""

    model_config = ConfigDict(frozen=True)

    a: Endpoint
    b: Endpoint
    subnet: IPv4Network
    cost: int = Field(gt=0, lt=65536)
    medium: str
    role: str = ""

    @field_validator("a", "b", mode="before")
    @classmethod
    def _parse_endpoint(cls, v: object) -> object:
        return Endpoint.parse(v) if isinstance(v, str) else v

    @property
    def alias(self) -> str:
        """Short name, e.g. ``r2-r4``."""
        return f"{self.a.node}-{self.b.node}"

    @property
    def canonical(self) -> str:
        """Canonical name used in logs, e.g. ``r2:eth2<->r4:eth1``."""
        return f"{self.a}<->{self.b}"

    def endpoint_of(self, node: str) -> Endpoint:
        for ep in (self.a, self.b):
            if ep.node == node:
                return ep
        raise KeyError(f"{node} is not on link {self.canonical}")

    def peer_of(self, node: str) -> Endpoint:
        return self.b if self.endpoint_of(node) == self.a else self.a

    def address_of(self, node: str) -> IPv4Interface:
        """Router rX owns host .X of the link subnet."""
        self.endpoint_of(node)
        return IPv4Interface(f"{self.subnet.network_address + router_number(node)}/{self.subnet.prefixlen}")

    def __str__(self) -> str:
        return self.canonical


class Host(BaseModel):
    """An end host on its own LAN behind one router (router .1, host .10)."""

    model_config = ConfigDict(frozen=True)

    router: str
    router_iface: str
    iface: str
    subnet: IPv4Network
    medium: str = "lan"

    @property
    def gateway(self) -> IPv4Address:
        return self.subnet.network_address + 1

    @property
    def address(self) -> IPv4Interface:
        return IPv4Interface(f"{self.subnet.network_address + 10}/{self.subnet.prefixlen}")

    @property
    def router_address(self) -> IPv4Interface:
        return IPv4Interface(f"{self.gateway}/{self.subnet.prefixlen}")


class BfdSettings(BaseModel):
    interval_ms: int = Field(ge=10)
    multiplier: int = Field(ge=2, le=255)


class OspfProfile(BaseModel):
    hello_s: int = Field(ge=1, le=65535)
    dead_s: int = Field(ge=1, le=65535)
    bfd: BfdSettings | None = None

    @model_validator(mode="after")
    def _dead_above_hello(self) -> OspfProfile:
        if self.dead_s <= self.hello_s:
            raise ValueError("dead_s must be greater than hello_s")
        return self


class Topology(BaseModel):
    name: str
    # MTU of every lab link (Containerlab's default is 9500). Real WAN links carry 1500-byte
    # frames, and the netem queue limits are sized for 1500-byte packets (netem.limit_packets).
    mtu: int = Field(default=1500, ge=576, le=9500)
    # OSPF, BFD and ARP get their own netem band on every link end, ahead of the data queue
    # (real routers prioritise their control traffic). False = one shared FIFO (netem.build_bands).
    control_priority: bool = True
    routers: list[str]
    media: dict[str, Medium]
    links: list[Link]
    hosts: dict[str, Host]
    ospf_profiles: dict[str, OspfProfile]

    @model_validator(mode="after")
    def _check_consistency(self) -> Topology:
        for r in self.routers:
            router_number(r)
        if len(set(self.routers)) != len(self.routers):
            raise ValueError("duplicate router name")
        used: set[tuple[str, str]] = set()

        def claim(node: str, iface: str, what: str) -> None:
            if iface == "eth0":
                raise ValueError(f"{what}: eth0 is reserved for Containerlab management")
            if (node, iface) in used:
                raise ValueError(f"{what}: {node}:{iface} is used twice")
            used.add((node, iface))

        aliases: set[frozenset[str]] = set()
        for link in self.links:
            if link.medium not in self.media:
                raise ValueError(f"link {link.canonical}: unknown medium {link.medium!r} "
                                 f"(known: {', '.join(self.media)})")
            for ep in (link.a, link.b):
                if ep.node not in self.routers:
                    raise ValueError(f"link {link.canonical}: {ep.node} is not a router")
                claim(ep.node, ep.iface, f"link {link.canonical}")
            pair = frozenset((link.a.node, link.b.node))
            if len(pair) != 2 or pair in aliases:
                raise ValueError(f"link {link.canonical}: duplicate or self link {link.alias}")
            aliases.add(pair)
        for name, h in self.hosts.items():
            if h.router not in self.routers:
                raise ValueError(f"host {name}: {h.router} is not a router")
            if h.medium not in self.media:
                raise ValueError(f"host {name}: unknown medium {h.medium!r}")
            claim(h.router, h.router_iface, f"host {name}")
            claim(name, h.iface, f"host {name}")
        if "default" not in self.ospf_profiles:
            raise ValueError("an OSPF profile named 'default' is required")
        return self

    def links_of(self, router: str) -> list[Link]:
        return [l for l in self.links if router in (l.a.node, l.b.node)]
