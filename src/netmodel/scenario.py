"""
The neutral model as an NS-3 scenario
=====================================
Writes the .twin file the NS-3 module reads (ns3_ceragon/contrib/ceragon/README.md):

  radio link         link, with a product of the portfolio or a radio-model of its values, and for each
                     direction the buffer in front of the air
  any other link     wire: its propagation delay and loss, and for each direction its rate and the
                     buffer of the port that sends
  PON, coax          a wire with the shared rates to a splitter, and from there two to every end: there,
                     and back with the wait for a grant. Where TeraFlowSDN shows the splitter as a device,
                     its two links are these two parts
  device             node; the time it takes to forward a packet is added to its links, half to each
  service            flow at its committed rate, pinned to its path by route. Its packets leave at
                     random moments, so that a full link takes the same share from every service

A cable no service uses is not written: its load is 0, and NS-3 would only compute routes over it.

Packets cost run time, not seconds. When the traffic is more packets than the budget allows, the
simulated time gets shorter, and with it the storm and the buffers of the radios in it: a buffer as long
as before would swallow what a shorter storm costs. Networks that are compared get the same time.
"""
from __future__ import annotations

import collections
import math
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .equipment import PRODUCT_SETTINGS
from .model import Link, Network, Service, safe_name
from .radio import clear_sky_mbps

PACKET_BYTES = 1400                     # payload of a simulated packet
HEADER_BYTES = 30                       # IP, UDP and PPP on a wire
DEFAULT_BUDGET = 2_000_000              # packets times the links they cross, per run
SHORTEST = 0.05                         # of the planned time: less shows no queue
SHORTEST_STORM_S = 0.4                  # over radio links: their buffers would swallow much of what a shorter one costs
MOST_OVER_BUDGET = 10                   # times the budget, even in the shortest time: NS-3 would not end in its time limit
DROP_RATE = "100Gbps"                   # from a splitter on: the shared wire has the real rate
LEAST_BUFFER_KB = 30                    # room for some packets
LEAST_RADIO_BUFFER_KB = 143             # 100 packets, where a run is shortened: a nearly full link loses nothing with them

RADIO_OPTIONS = {"band": "band", "frequency_mhz": "freq", "channel_mhz": "bw", "carriers": "carriers",
                 "max_modulation": "maxmod", "min_modulation": "minmod", "tx_power_dbm": "txpower", "antenna_m": "antenna",
                 "noise_figure_db": "nf", "latency_us": "latency", "capacity_mbps": "capacity", "duplex": "duplex"}


@dataclass
class Conditions:
    rain_mmh: float = 0.0
    rain_window_s: Tuple[float, float] = (2.0, 6.0)
    sim_time_s: float = 8.0
    packet_budget: int = DEFAULT_BUDGET


@dataclass
class Timing:
    sim_time_s: float
    start_s: float                      # of the traffic
    stop_s: float
    rain_start_s: float
    rain_s: float
    sample_s: float                     # how often the radios' capacity is read
    most_buffer_ms: float
    planned_s: float
    storm_part: float = 1.0             # what is left of the length of a storm, and of the buffers of the radios in it

    @property
    def shortened(self) -> bool:
        return self.sim_time_s < self.planned_s


@dataclass
class Segment:
    """A line of the scenario that joins two nodes."""
    a: str
    b: str
    line: str
    radio: bool = False
    number: int = 1

    def step(self, to: str) -> str:
        """How a route names it."""
        return to if self.number == 1 else f"{to}:{self.number}"

    def key(self, to: str) -> str:
        """How NS-3's report names its direction towards `to`."""
        return f"{self.a if to == self.b else self.b}->{self.step(to)}"


def packet_budget() -> int:
    return int(float(os.getenv("TWIN_PACKET_BUDGET", "") or DEFAULT_BUDGET))


def traffic_of(network: Network) -> List[Service]:
    return [s for s in network.services.values() if s.rate_mbps and not s.down]


def plan_timing(networks: List[Network], conditions: Conditions) -> Timing:
    """The planned time, or the part of it the packet budget pays for with the busiest of these networks."""
    per_s = max((packets_per_s(network) for network in networks), default=0.0)
    planned = conditions.sim_time_s
    sending = planned * 7 / 8                       # 0.5 to 7.5 of 8 s: what is on its way at the end still arrives
    scale = 1.0
    if per_s * sending > conditions.packet_budget:
        scale = max(_shortest(networks, conditions), math.floor(100 * conditions.packet_budget / (per_s * sending)) / 100)
    longest_buffer_ms = max((n.params.get("buffer_ms", 0.0) for network in networks for n in network.nodes.values()), default=0.0)
    most_buffer_ms = round(min(longest_buffer_ms, sending * scale * 1000 / 20), 3)     # a longer one hides an overload
    slowest_us = max((path_delay_us(network, s) for network in networks for s in traffic_of(network)), default=0.0)
    settle = 1.2 * slowest_us / 1e6 + 2 * most_buffer_ms / 1000
    start, stop = planned / 16 * scale, planned * 15 / 16 * scale
    rain_from, rain_to = (t * scale for t in conditions.rain_window_s)
    sim = round(max(planned * scale, stop + settle), 4)
    return Timing(sim, round(start, 4), round(stop, 4), round(rain_from, 4), round(rain_to - rain_from, 4),
                  sample_s=round(min(0.1, max(0.01, sim / 80)), 4), most_buffer_ms=most_buffer_ms, planned_s=planned,
                  storm_part=scale if conditions.rain_mmh > 0 else 1.0)


def _shortest(networks: List[Network], conditions: Conditions) -> float:
    """The least part of the planned time that is simulated, whatever the traffic."""
    storm_s = conditions.rain_window_s[1] - conditions.rain_window_s[0]
    if conditions.rain_mmh > 0 and any(lk.is_radio for network in networks for lk in network.links.values()):
        return max(SHORTEST, min(1.0, SHORTEST_STORM_S / storm_s))
    return SHORTEST


def too_much_traffic(network: Network, conditions: Conditions) -> Optional[str]:
    """Why a network cannot be simulated packet by packet in a bounded time, or None."""
    shortest_s = conditions.sim_time_s * _shortest([network], conditions)
    packets = packets_per_s(network) * shortest_s * 7 / 8
    if packets <= MOST_OVER_BUDGET * conditions.packet_budget:
        return None
    return (f"{sum(s.rate_mbps for s in traffic_of(network)) / 1000:g} Gbps of services are {packets:.2g} packets over links in "
            f"{shortest_s:g} s: too many to simulate one by one (TWIN_PACKET_BUDGET is {conditions.packet_budget})")


def packets_per_s(network: Network) -> float:
    """Packets times the links they cross; a shared medium is two, to its splitter and on."""
    return sum(s.rate_mbps * 1e6 / (8 * PACKET_BYTES) * sum(2 if hides_splitter(network, network.links[n]) else 1 for n in s.links)
               for s in traffic_of(network))


def hides_splitter(network: Network, link: Link) -> bool:
    """A shared medium TeraFlowSDN shows as one link from its head to an end, with no splitter in between."""
    return link.head is not None and not (network.is_splitter(link.a) or network.is_splitter(link.b))


def trunk_of(network: Network, link: Link) -> Optional[Link]:
    """Of a link behind a splitter that is a device: the one between that splitter and the OLT, which all ends share."""
    splitter = getattr(link, link.head) if link.head else None
    if splitter is None or not network.is_splitter(splitter):
        return None
    return next((lk for lk in network.links.values() if lk.head and splitter in (lk.a, lk.b) and getattr(lk, lk.head) != splitter), None)


def _port_of_head(link: Link) -> Tuple[str, str]:
    """What the links of one shared medium have in common. A link that names no port has a medium of its own."""
    return getattr(link, link.head), getattr(link, f"{link.head}_port") or link.name


def down_and_up(link: Link) -> Tuple[float, float]:
    """The rates of a shared medium, towards its ends and towards the network."""
    return (link.rate_ab_mbps, link.rate_ba_mbps) if link.head == "a" else (link.rate_ba_mbps, link.rate_ab_mbps)


def path_delay_us(network: Network, service: Service) -> float:
    """Propagation and forwarding along the path; queues, sending time and radio modems come on top."""
    total, at = 0.0, service.src
    for name in service.links:
        link = network.links[name]
        air = (link.length_m or 0.0) * 3.34 / 1000
        total += air if link.is_radio else (link.delay_us or 0.0) + _forwarding_us(network, link)
        total += link.grant_delay_us if upstream(link, at) else 0.0
        at = link.other(at)
    return total


def upstream(link: Link, sender: str) -> bool:
    return link.head is not None and sender != getattr(link, link.head)


def _forwarding_us(network: Network, link: Link) -> float:
    return sum(network.nodes[n].params.get("forwarding_us", 0.0) for n in (link.a, link.b)) / 2


@dataclass
class Scenario:
    network: Network
    timing: Timing
    text: str = ""
    segments: List[Segment] = field(default_factory=list)
    ways: Dict[Tuple[str, str], List[Tuple[Segment, str]]] = field(default_factory=dict)    # (link, sender) -> segments passed

    def keys(self, link: str, sender: str) -> List[str]:
        """The report's names for what one direction of a link is simulated as, in the order a packet passes them."""
        return [segment.key(to) for segment, to in self.ways.get((link, sender), [])]

    def shared_and_own(self, link: Link, sender: str) -> Tuple[Optional[str], Optional[str]]:
        """
        The report's names for the wire all ends of a medium share and for the one of this link alone. The same
        one twice when the link shares nothing, none when it was not simulated.
        """
        keys, trunk = self.keys(link.name, sender), trunk_of(self.network, link)
        if upstream(link, sender):
            keys.reverse()
        if trunk:
            keys = self.keys(trunk.name, getattr(link, link.head) if upstream(link, sender) else getattr(trunk, trunk.head)) + keys
        return (keys[0], keys[-1]) if keys else (None, None)


def write(network: Network, conditions: Conditions, timing: Optional[Timing] = None) -> Scenario:
    return _Writer(network, conditions, timing or plan_timing([network], conditions)).scenario


class _Writer:
    def __init__(self, network: Network, conditions: Conditions, timing: Timing):
        self.net, self.timing = network, timing
        self.scenario = Scenario(network, timing)
        self.models: Dict[str, str] = {}            # radio-model options -> name
        self.splitters: Dict[str, Tuple[str, str]] = {}     # splitter -> its head end and that one's port
        services = traffic_of(network)
        used = {name for s in services for name in s.links}
        links = [lk for lk in network.links.values() if lk.up and (lk.is_radio or lk.name in used)]
        for link in links:
            self._write(link)
        number_links(self.scenario.segments)
        self.places = place(self._order(links, services), [(lk.a, lk.b, lk.length_m or 0.0) for lk in links])
        self.scenario.text = "\n".join([
            "# written by the twin from the network TeraFlowSDN holds; what was assumed is in the answer",
            *[f"radio-model {name} {options}" for options, name in self.models.items()],
            *[f"node {n} {network.nodes[n].product or 'host'} {x:.1f} {y:.1f}" for n, (x, y) in self.places.items()],
            *["node {} host {:.1f} {:.1f}".format(name, *self.places[head]) for name, (head, _) in self.splitters.items()],
            *[s.line for s in self.scenario.segments],
            *[self._flow(s) for s in services],
            *[self._route(s) for s in services],
            *self._weather(conditions.rain_mmh),
            *[event for lk in links for event in self._radio_events(lk)],
        ]) + "\n"

    def _add(self, a: str, b: str, line: str, radio: bool = False) -> Segment:
        self.scenario.segments.append(Segment(a, b, line, radio))
        return self.scenario.segments[-1]

    # ── links ────────────────────────────────────────────────────────────────

    def _write(self, link: Link) -> None:
        if link.is_radio:
            self._radio(link)
        elif hides_splitter(self.net, link):
            self._shared(link)
        elif link.head and self.net.is_splitter(getattr(link, link.head)):
            self._behind_splitter(link)
        else:
            self._cable(link)

    def _cable(self, link: Link) -> None:
        """Also the part of a PON between its OLT and a splitter that is a device: it has the shared rates."""
        delay = f"{_us(link.delay_us + _forwarding_us(self.net, link))}{_loss(link)}"
        segment = self._add(link.a, link.b, f"wire {link.a} {link.b} "
                            + self._rates_and_buffers(link.a, link.b, link.rate_ab_mbps, link.rate_ba_mbps, delay, link.medium))
        self.scenario.ways[link.name, link.a] = [(segment, link.b)]
        self.scenario.ways[link.name, link.b] = [(segment, link.a)]

    def _rates_and_buffers(self, a: str, b: str, there_mbps: float, back_mbps: float, delay: str, medium: str) -> str:
        """The options of a wire. What differs on the way back, its rate or the buffer of the port that sends, is said apart."""
        return (f"rate={_mbps(there_mbps)}" + (f" rateback={_mbps(back_mbps)}" if back_mbps != there_mbps else "")
                + f" delay={delay}{_queues(self._buffer_kb(a, there_mbps), self._buffer_kb(b, back_mbps))} medium={medium}")

    def _buffer_kb(self, sender: str, rate_mbps: float) -> int:
        """
        What the sending port holds, at this rate; room for some packets at least. A splitter is glass: what
        goes through it towards the network waits in the ends behind it.
        """
        senders = [sender]
        if self.net.is_splitter(sender):
            senders = [lk.other(sender) for lk in self.net.links.values() if trunk_of(self.net, lk) and sender in (lk.a, lk.b)] or senders
        ms = min(self.timing.most_buffer_ms, max(self.net.nodes[n].params.get("buffer_ms", 0.0) for n in senders))
        return max(LEAST_BUFFER_KB, round(rate_mbps * ms / 8))

    # ── a medium shared by many ends ─────────────────────────────────────────

    def _shared(self, link: Link) -> None:
        """
        One wire for everyone behind the same port, then two of their own. The shared one has the rates of the
        medium: the most that one of the links at this port says.
        """
        head = getattr(link, link.head)
        end = link.other(head)
        splitter = self._splitter(_port_of_head(link))
        rates = [down_and_up(lk) for lk in self.net.links.values() if hides_splitter(self.net, lk) and _port_of_head(lk) == _port_of_head(link)]
        medium = (max(down for down, _ in rates), max(up for _, up in rates))
        trunk = next((s for s in self.scenario.segments if {s.a, s.b} == {head, splitter}), None)
        if trunk is None:
            trunk = self._add(head, splitter, f"wire {head} {splitter} " + self._rates_and_buffers(head, end, *medium, "0us", link.medium))
        there, back = self._own_wires(link, splitter, head, medium)
        self.scenario.ways[link.name, head] = [(trunk, splitter), (there, end)]
        self.scenario.ways[link.name, end] = [(back, splitter), (trunk, head)]

    def _behind_splitter(self, link: Link) -> None:
        """The part of a PON between a splitter that is a device and one end."""
        splitter, trunk = getattr(link, link.head), trunk_of(self.net, link)
        end = link.other(splitter)
        olt, medium = (getattr(trunk, trunk.head), down_and_up(trunk)) if trunk else (splitter, (math.inf, math.inf))
        there, back = self._own_wires(link, splitter, olt, medium)
        self.scenario.ways[link.name, splitter] = [(there, end)]
        self.scenario.ways[link.name, end] = [(back, splitter)]

    def _own_wires(self, link: Link, splitter: str, olt: str, medium: Tuple[float, float]) -> Tuple[Segment, Segment]:
        """
        From the splitter to one end, and back with the wait for a grant. The shared wire has the rates and the
        queues already; only an end that gets less than the medium gives has them here too.
        """
        end, delay, wires = link.other(getattr(link, link.head)), link.delay_us + _forwarding_us(self.net, link), []
        for own, shared, sender, us in zip(down_and_up(link), medium, (olt, end), (delay, delay + link.grant_delay_us)):
            rate, queue = (DROP_RATE, "1000p") if own >= shared else (_mbps(own), f"{self._buffer_kb(sender, own)}kB")
            wires.append(self._add(splitter, end, f"wire {splitter} {end} rate={rate} delay={_us(us)}{_loss(link)} queue={queue} medium={link.medium}"))
        return wires[0], wires[1]

    def _splitter(self, owner: Tuple[str, str]) -> str:
        """The node behind a port of the head end."""
        name = next((n for n, o in self.splitters.items() if o == owner), None)
        if name is None:
            name = next(n for n in (f"{owner[0]}.split{i}" for i in range(1, len(self.net.links) + 2))
                        if n not in self.net.nodes and n not in self.splitters)
            self.splitters[name] = owner
        return name

    # ── radios ───────────────────────────────────────────────────────────────

    def _radio(self, link: Link) -> None:
        radio = link.radio
        if radio.get("product"):
            models = f"modelA={radio['product']} modelB={radio['product_b']}" if radio.get("product_b") else f"model={radio['product']}"
            options = [f"{RADIO_OPTIONS[k]}={_plain(radio[k])}" for k in PRODUCT_SETTINGS
                       if f"radio.{k}" in link.origin and k != "tx_power_dbm"]      # the power is an event
        else:
            values = dict(radio, latency_us=radio.get("latency_us", 0.0) + _forwarding_us(self.net, link))
            models = "model=" + self._radio_model(link.profile, " ".join(f"{RADIO_OPTIONS[k]}={_plain(values[k])}" for k in RADIO_OPTIONS if k in values))
            options = []
        line = " ".join([f"link {link.a} {link.b} {models} distance={link.length_m:g}", *options])
        segment = self._add(link.a, link.b, line + _queues(self._radio_buffer_kb(link, link.a), self._radio_buffer_kb(link, link.b)), radio=True)
        self.scenario.ways[link.name, link.a] = [(segment, link.b)]
        self.scenario.ways[link.name, link.b] = [(segment, link.a)]

    def _radio_buffer_kb(self, link: Link, sender: str) -> int:
        """What waits in front of the air, per class, at the rate of clear weather; in a storm that is shortened the same part of it."""
        node = self.net.nodes[sender]
        ms = node.params.get("buffer_ms", 0.0) if node.kind == "radio" else link.buffer_ms
        whole, part = (round(clear_sky_mbps(link.radio) * t / 8) for t in (ms, min(self.timing.most_buffer_ms, ms * self.timing.storm_part)))
        return max(LEAST_BUFFER_KB, part, min(whole, LEAST_RADIO_BUFFER_KB))

    def _radio_model(self, profile: str, options: str) -> str:
        """One radio-model for all links with the same values, numbered so that it is never a product's name."""
        return self.models.setdefault(options, f"{safe_name(profile)}-{len(self.models) + 1}")

    def _radio_events(self, link: Link) -> Iterable[str]:
        """What a radio line cannot say: a floor for the modulation, and a product's transmit power."""
        actions = [("min-mod", link.floor)] if link.floor else []
        if link.radio.get("product") and "radio.tx_power_dbm" in link.origin:
            actions.append(("tx-power", _plain(link.radio["tx_power_dbm"])))
        for action, value in actions:
            for sender in (link.a, link.b):
                segment, to = self.scenario.ways[link.name, sender][0]
                yield f"event {self.timing.start_s / 10:g} {sender} {segment.step(to)} {action} {value}"

    # ── nodes, traffic, weather ──────────────────────────────────────────────

    def _order(self, links: List[Link], services: List[Service]) -> List[str]:
        """The nodes at these links, from the first service on."""
        wanted = {n for lk in links for n in (lk.a, lk.b)}
        first = services[0].src if services else None
        return sorted(wanted, key=lambda n: (n != first, self.net.nodes[n].kind != "site", n))

    def _flow(self, service: Service) -> str:
        return (f"flow {service.name} {service.src} {service.dst} {_mbps(service.rate_mbps)} dscp={service.dscp}"
                f" size={PACKET_BYTES} start={self.timing.start_s:g} stop={self.timing.stop_s:g} spacing=random")

    def _route(self, service: Service) -> str:
        steps, at = [service.src], service.src
        for name in service.links:
            steps += [segment.step(to) for segment, to in self.scenario.ways[name, at]]
            at = self.net.links[name].other(at)
        return f"route {service.name} {' '.join(steps)}"

    def _weather(self, rain_mmh: float) -> List[str]:
        return [f"rain {self.timing.rain_start_s:g} {self.timing.rain_s:g} {rain_mmh:g}"] if rain_mmh > 0 else []


def number_links(segments: List[Segment]) -> None:
    """NS-3 numbers the links between the same two nodes: radio links first, then wires, in file order."""
    count: Dict[frozenset, int] = collections.defaultdict(int)
    for radio in (True, False):
        for segment in segments:
            if segment.radio == radio:
                count[frozenset((segment.a, segment.b))] += 1
                segment.number = count[frozenset((segment.a, segment.b))]


def place(names: List[str], edges: List[Tuple[str, str, float]]) -> Dict[str, Tuple[float, float]]:
    """Positions with every link as long as it is, one row per part of the network that hangs together."""
    adjacent: Dict[str, List[Tuple[str, float]]] = collections.defaultdict(list)
    for a, b, metres in edges:
        adjacent[a].append((b, metres))
        adjacent[b].append((a, metres))
    places: Dict[str, Tuple[float, float]] = {}
    y = 0.0
    for start in names:
        if start in places:
            continue
        places[start] = (0.0, y)
        queue = collections.deque([start])
        while queue:
            at = queue.popleft()
            x0, y0 = places[at]
            for to, metres in sorted(adjacent[at]):
                if to not in places:
                    places[to] = (x0 + metres, y0)
                    queue.append(to)
        y += 500.0
    return places


def _mbps(rate: float) -> str:
    return f"{rate:.10g}Mbps"


def _us(value: float) -> str:
    return f"{round(value, 3):.10g}us"


def _queues(there_kb: int, back_kb: int) -> str:
    return f" queue={there_kb}kB" + (f" queueback={back_kb}kB" if back_kb != there_kb else "")


def _loss(link: Link) -> str:
    return f" loss={link.loss_pct:g}" if link.loss_pct else ""


def _plain(value: Any) -> str:
    return f"{value:g}" if isinstance(value, float) else str(value)
