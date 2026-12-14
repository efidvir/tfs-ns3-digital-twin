"""
What a run says about the services and links
============================================
NS-3's JSON report, in TeraFlowSDN's names: per service what arrived and how late, per direction of
a link what it carried. Throughput is payload, to compare with the service's rate; the load of a link
has the headers in it.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional

from .model import Link, Network, Service
from .radio import modulation_rank
from .scenario import HEADER_BYTES, PACKET_BYTES, Scenario, traffic_of, upstream

ON_THE_WIRE = 1 + HEADER_BYTES / PACKET_BYTES


def service_results(scenario: Scenario, report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One entry per service with a rate, also for those that have no way now."""
    network = scenario.network
    flows = {f.get("name"): f for f in report.get("flows") or []}
    shares = _shares(scenario, report, flows)
    return [_service(network, s, flows.get(s.name) or {}, shares.get(s.name, 0.0)) for s in network.services.values() if s.rate_mbps]


def _service(network: Network, service: Service, flow: Dict[str, Any], share: float) -> Dict[str, Any]:
    arrived = flow.get("rx_packets") or 0
    entry = {
        "service": service.tfs_name or service.name,
        "path": [network.nodes[n].tfs_name or n for n in service.path],
        "links": list(service.links),
        "path_from": service.origin.get("path"),
        "rate_mbps": service.rate_mbps,
        "throughput_mbps": round(service.rate_mbps * share, 3),
        "mean_delay_ms": flow.get("mean_delay_ms") if arrived else None,
        "p99_delay_ms": flow.get("p99_delay_ms") if arrived else None,
        "loss_pct": round(100.0 * (1 - share), 4),
        "packets": flow.get("tx_packets") or 0,
        "state": "down" if service.down else "up",
    }
    if service.down:
        entry["why"] = service.down
    return entry


def _shares(scenario: Scenario, report: Dict[str, Any], flows: Dict[str, Dict[str, Any]]) -> Dict[str, float]:
    """
    The part of its rate that every service gets: what arrived of what was sent. Where a link is offered too much all
    the time, some of that was still in its buffer when the traffic stopped. A service that runs on does not get it, so
    it is taken off those that lose packets, each by its loss.
    """
    ways, shares = {}, {}
    offered, arrived = defaultdict(float), defaultdict(float)
    for service in traffic_of(scenario.network):
        flow = flows.get(service.name) or {}
        shares[service.name] = (flow.get("rx_packets") or 0) / (flow.get("tx_packets") or 1)
        ways[service.name] = _segments(scenario, service)
        for key in ways[service.name]:
            offered[key] += service.rate_mbps * ON_THE_WIRE
            arrived[key] += service.rate_mbps * ON_THE_WIRE * shares[service.name]
    late = {}                           # what came out of a full link's buffer afterwards, against what was lost
    for key, link in _links_seen(report).items():
        rate = link.get("avg_capacity_mbps") or link.get("rate_mbps") or 0.0
        if offered[key] > max(rate, arrived[key]):
            late[key] = max(0.0, arrived[key] - (link.get("carried_mbps") or 0.0)) / (offered[key] - arrived[key])
    return {name: max(0.0, share - (1 - share) * max((late.get(key, 0.0) for key in ways[name]), default=0.0))
            for name, share in shares.items()}


def _segments(scenario: Scenario, service: Service) -> List[str]:
    """The report's names for all that a service passes."""
    keys, at = [], service.src
    for name in service.links:
        keys += scenario.keys(name, at)
        at = scenario.network.links[name].other(at)
    return keys


def _links_seen(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {entry.get("link"): entry for part in ("links", "wires") for entry in report.get(part) or []}


def link_results(scenario: Scenario, report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One entry per direction of every link."""
    offered, seen = _offered(scenario), _links_seen(report)
    return [_direction(scenario, link, sender, offered, seen, report) for link in scenario.network.links.values() for sender in (link.a, link.b)]


def _offered(scenario: Scenario) -> Dict[str, float]:
    """What the services send into every segment of the scenario, by the report's names."""
    offered: Dict[str, float] = defaultdict(float)
    for service in traffic_of(scenario.network):
        for key in _segments(scenario, service):
            offered[key] += service.rate_mbps * ON_THE_WIRE
    return offered


def _direction(scenario: Scenario, link: Link, sender: str, offered: Dict[str, float], seen: Dict[str, Dict[str, Any]],
               report: Dict[str, Any]) -> Dict[str, Any]:
    network = scenario.network
    shared, own = scenario.shared_and_own(link, sender)
    whole, part = seen.get(shared) or {}, seen.get(own) or {}
    rate = link.rate_ab_mbps if sender == link.a else link.rate_ba_mbps
    carried, load, lowest = part.get("carried_mbps") or 0.0, whole.get("utilisation_pct") or 0.0, rate
    overloaded = shared != own and offered.get(shared, 0.0) > (whole.get("rate_mbps") or 0.0)
    if link.head and own:               # the wire of one end can be faster than its rate: the fuller one of the two counts
        carried *= _let_through(scenario, shared, own, seen)
        load = max(load if shared != own else 0.0, 100.0 * carried / rate)
    entry = {
        "link": link.name,
        "from": network.nodes[sender].tfs_name or sender,
        "to": network.nodes[link.other(sender)].tfs_name or link.other(sender),
        "medium": link.medium,
        "state": "up" if link.up else "down",
        "rate_mbps": rate,
        "offered_mbps": round(offered.get(own, 0.0), 3),
        "carried_mbps": round(carried, 3),
        "load_pct": round(load, 2),
        "drops": sum(_drops(x) for x in ([whole] if shared == own else [whole, part])),
    }
    if link.is_radio and link.up:
        lowest = whole.get("min_capacity_mbps")
        entry.update({"rate_mbps": whole.get("avg_capacity_mbps"), "lowest_rate_mbps": lowest,
                      "lowest_modulation": lowest_modulation(report, [own]),
                      "availability_pct": round(100.0 * (whole.get("availability") or 0.0), 2)})
    entry["overloaded"] = bool(link.up and (overloaded or (lowest is not None and offered.get(own, 0.0) > lowest)))
    return entry


def _drops(entry: Dict[str, Any]) -> int:
    return entry.get("drops") or (entry.get("qos") or {}).get("drops") or 0


def _let_through(scenario: Scenario, shared: str, own: str, seen: Dict[str, Dict[str, Any]]) -> float:
    """Towards the network the shared wire comes after those of the ends: the part of what they send that it carries."""
    ends = [scenario.shared_and_own(lk, lk.other(getattr(lk, lk.head))) for lk in scenario.network.links.values() if lk.head]
    sent = sum((seen.get(one) or {}).get("carried_mbps") or 0.0 for medium, one in ends if medium == shared and one != shared)
    return min(1.0, ((seen.get(shared) or {}).get("carried_mbps") or 0.0) / sent) if sent and shared != own else 1.0


def lowest_modulation(report: Dict[str, Any], keys: List[Optional[str]]) -> Optional[str]:
    """The lowest modulation these radio links used; an outage shows in the availability."""
    used = []
    for event in report.get("timeline") or []:
        link, _, change = str(event.get("detail", "")).partition(" carrier ")
        if event.get("type") == "acm" and link in keys:
            used.append(change.split(" -> ")[-1])
    for link in report.get("links") or []:
        if link.get("link") in keys:
            used += [c.get("modulation") for c in (link.get("state") or {}).get("carriers") or []]
    ranked = [(modulation_rank(m), m) for m in used if modulation_rank(m)]
    return min(ranked)[1] if ranked else None
