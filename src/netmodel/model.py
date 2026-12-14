"""
The network in neutral terms
============================
Nodes, links and services, whoever made the equipment: kinds and media, no drivers of ours.
reader.py fills it from TeraFlowSDN, changes.py tries a change on a copy, scenario.py writes it for
NS-3. Every value says in `origin` where it came from; what nobody said is in `assumptions`.
"""
from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

KINDS = ("site", "router", "switch", "radio", "optical", "olt", "ont", "firewall", "controller", "other")
RADIO_MEDIA = ("microwave", "millimetre-wave")
SHARED_MEDIA = ("pon", "coax")      # one medium for all ends behind a port, slower towards the network
MEDIA = ("fibre", "copper", *SHARED_MEDIA, *RADIO_MEDIA, "satellite", "virtual", "unknown")


class NotInNetwork(ValueError):
    """A node, link or service the network does not have."""


def safe_name(name: Any) -> str:
    """A name the scenario file can carry."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(name))


def unique_names(names: List[str]) -> List[str]:
    """A safe name for each: one that is safe as it is keeps it, and what would collide gets a number."""
    taken = {n for n in names if safe_name(n) == n}
    used: Set[str] = set()
    out = []
    for name in names:
        safe = safe_name(name)
        candidate, number = safe, 2
        while candidate in used or (candidate in taken and candidate != name):
            candidate, number = f"{safe}-{number}", number + 1
        used.add(candidate)
        out.append(candidate)
    return out


@dataclass
class Assumption:
    """Something nobody said: what it is about, what the twin took, and where to say otherwise."""
    about: str
    assumed: str
    set: str


@dataclass
class Node:
    name: str                                   # TeraFlowSDN's name, made safe for the scenario file
    uuid: str = ""
    kind: str = "other"
    tfs_type: Optional[str] = None
    drivers: List[str] = field(default_factory=list)
    vendor: Optional[str] = None
    model: Optional[str] = None
    profile: Optional[str] = None               # the equipment profile it is simulated with
    params: Dict[str, Any] = field(default_factory=dict)    # forwarding_us, buffer_ms
    origin: Dict[str, str] = field(default_factory=dict)
    tfs_name: str = ""                          # as TeraFlowSDN writes it
    product: Optional[str] = None               # its name in the NS-3 module's portfolio, when it is one of those
    ports: Dict[str, str] = field(default_factory=dict, repr=False)     # port uuid to port name
    synced: Dict[str, Any] = field(default_factory=dict, repr=False)    # the record of the twin's sync


@dataclass
class Link:
    name: str
    a: str
    b: str
    a_port: Optional[str] = None
    b_port: Optional[str] = None
    uuid: str = ""
    medium: str = "unknown"
    rate_ab_mbps: Optional[float] = None        # None on a radio link: its modulation decides
    rate_ba_mbps: Optional[float] = None
    length_m: Optional[float] = None
    delay_us: Optional[float] = None
    loss_pct: float = 0.0
    radio: Dict[str, Any] = field(default_factory=dict)     # empty where it is simulated as a wire
    buffer_ms: float = 0.0                      # a radio link between devices that are no radios: what its radios hold
    profile: Optional[str] = None
    origin: Dict[str, str] = field(default_factory=dict)
    up: bool = True
    head: Optional[str] = None                  # shared media: the end towards the network, "a" or "b"
    grant_delay_us: float = 0.0                 # shared media: the wait for a turn, upstream only
    floor: Optional[str] = None                 # lowest modulation a radio link may use
    synced: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def is_radio(self) -> bool:
        return self.medium in RADIO_MEDIA and bool(self.radio)

    @property
    def reverse(self) -> Dict[str, Any]:
        """TeraFlowSDN's link for the way back, where it holds the cable as two links: name, uuid, capacity, ports."""
        return self.synced.get("reverse") or {}

    @property
    def names_back(self) -> Tuple[str, ...]:
        return tuple(str(self.reverse[key]) for key in ("name", "uuid") if self.reverse.get(key))

    def other(self, node: str) -> str:
        return self.b if node == self.a else self.a

    def joins(self, u: str, out: str, v: str, into: str) -> bool:
        """Whether this link leaves u by the port `out` and arrives at v by the port `into`."""
        back = (self.reverse.get("src_endpoint") or self.b_port, self.reverse.get("dst_endpoint") or self.a_port)
        return (u, out, v, into) in ((self.a, self.a_port, self.b, self.b_port), (self.b, back[0], self.a, back[1]))


@dataclass
class Service:
    name: str
    src: str
    dst: str
    uuid: str = ""
    kind: str = ""                              # TeraFlowSDN's service type
    path: List[str] = field(default_factory=list)       # nodes
    links: List[str] = field(default_factory=list)      # the link of every step
    rate_mbps: Optional[float] = None
    dscp: int = 0
    slos: Dict[str, float] = field(default_factory=dict)
    state: str = ""
    origin: Dict[str, str] = field(default_factory=dict)
    tfs_name: str = ""
    down: Optional[str] = None                  # why it has no way now

    @property
    def routed(self) -> bool:
        """Nobody gave its path: it takes the shortest way there is, and another one when a link fails."""
        return self.origin.get("path") == "assumed"


@dataclass
class Network:
    nodes: Dict[str, Node] = field(default_factory=dict)
    links: Dict[str, Link] = field(default_factory=dict)
    services: Dict[str, Service] = field(default_factory=dict)
    origin: Optional[str] = None                # where the topology came from
    synced_at: Optional[float] = None
    assumptions: List[Assumption] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)      # what was left out or could not be used
    left_out: List[Dict[str, str]] = field(default_factory=list)    # services that are no traffic, and why

    def assume(self, about: str, assumed: str, where: str) -> None:
        self.assumptions.append(Assumption(about, assumed, where))

    # ── finding parts by the names people and TeraFlowSDN use ────────────────

    def node(self, ref: Any) -> Node:
        """By its name in the model, TeraFlowSDN's name or its uuid."""
        ref = str(ref)
        found = self.nodes.get(ref) or _first(self.nodes, lambda n: ref in (n.tfs_name, n.uuid))
        if found is None:
            raise NotInNetwork(f"no device '{ref}' in the network")
        return found

    def link(self, ref: Any) -> Link:
        """By its name, its uuid, those of TeraFlowSDN's link for the way back, or its two ends: "a|b"."""
        ref = str(ref)
        found = self.links.get(ref) or _first(self.links, lambda lk: ref == lk.uuid or ref in lk.names_back)
        if found is not None:
            return found
        ends = ref.split("|")
        if len(ends) == 2:
            between = self.between(self.node(ends[0]).name, self.node(ends[1]).name)
            if len(between) > 1:
                raise NotInNetwork(f"{len(between)} links join {ends[0]} and {ends[1]}, name one of them: "
                                   + ", ".join(lk.name for lk in between))
            if between:
                return between[0]
        raise NotInNetwork(f"no link '{ref}' in the network")

    def named_from_b(self, ref: Any, link: Link) -> bool:
        """Whether a name of a link runs from its second end to its first: "b|a", or TeraFlowSDN's link for the way back."""
        ref = str(ref)
        if ref in (link.name, link.uuid, *link.names_back):
            return ref in link.names_back
        return self.node(ref.split("|")[0]).name == link.b

    def is_splitter(self, node: str) -> bool:
        """The glass in the middle of a PON, where TeraFlowSDN shows it as a device of its own."""
        return "splitter" in str(self.nodes[node].tfs_type or "")

    def service(self, ref: Any) -> Service:
        ref = str(ref)
        found = self.services.get(ref) or _first(self.services, lambda s: ref in (s.tfs_name, s.uuid))
        if found is None:
            raise NotInNetwork(f"no service '{ref}' in the network")
        return found

    def between(self, a: str, b: str) -> List[Link]:
        return [lk for lk in self.links.values() if {lk.a, lk.b} == {a, b}]

    # ── ways through the network ─────────────────────────────────────────────

    def shortest(self, src: str, dst: str, without: Tuple[str, ...] = ()) -> Optional[List[str]]:
        """
        The links of the way with the fewest links, over links that are up. A site is no transit
        node, so a way through one is taken only when there is no other.
        """
        found = self._search(src, dst, without, through_sites=False)
        return found if found is not None else self._search(src, dst, without, through_sites=True)

    def _search(self, src: str, dst: str, without: Tuple[str, ...], through_sites: bool) -> Optional[List[str]]:
        links_of = collections.defaultdict(list)
        for lk in self.links.values():
            if lk.up and lk.name not in without:
                links_of[lk.a].append((lk.b, lk.name))
                links_of[lk.b].append((lk.a, lk.name))
        came: Dict[str, Tuple[str, str]] = {}
        queue, seen = collections.deque([src]), {src}
        while queue:
            at = queue.popleft()
            if at == dst:
                break
            if at != src and not through_sites and self.nodes[at].kind == "site":
                continue
            for to, name in sorted(links_of[at], key=lambda x: x[0]):
                if to not in seen:
                    seen.add(to)
                    came[to] = (at, name)
                    queue.append(to)
        if dst not in seen:
            return None
        way = []
        at = dst
        while at != src:
            at, name = came[at]
            way.append(name)
        return way[::-1]

    def walk(self, src: str, links: List[str]) -> List[str]:
        """The nodes a way passes."""
        nodes = [src]
        for name in links:
            nodes.append(self.links[name].other(nodes[-1]))
        return nodes

    def only_way(self, src: str, links: List[str]) -> bool:
        """Whether nothing else leads to the end of this way."""
        dst = self.walk(src, links)[-1]
        return all(self.shortest(src, dst, without=(name,)) is None for name in links)


def _first(items: Dict[str, Any], fits: Callable[[Any], bool]) -> Optional[Any]:
    return next((x for x in items.values() if fits(x)), None)
