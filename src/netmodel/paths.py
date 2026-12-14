"""
The way a service takes
=======================
A service follows the path TeraFlowSDN holds for it and stays on it: when a link of the path fails,
the service is down until someone moves it. A service without a path in TeraFlowSDN is taken as
routed: the shortest way, and another one when a link fails.
"""
from __future__ import annotations

from typing import List, Optional, Tuple

from .model import Network, Service

TFS = "TeraFlowSDN"
REQUEST = "request"
ASSUMED = "assumed"
BEST_EFFORT = "best effort, DSCP 0, in the queues of radio links: TeraFlowSDN does not hold its class"


def set_path(network: Network, service: Service, reported: List[List[Tuple[str, str]]]) -> None:
    """The first reported path that joins the service's ends over links the network has, else the shortest way."""
    ways = [way for way in (_way(network, service, hops) for hops in reported) if way]
    if ways:
        service.links, service.origin["path"] = ways[0], TFS
        service.path = network.walk(service.src, service.links)
        return
    route(network, service)
    if service.links:
        why = "the path in TeraFlowSDN cannot be followed on the links it holds" if reported else "TeraFlowSDN holds no path for it"
        network.assume(service.name, f"the shortest way, {' - '.join(service.path)}: {why}", "a move-service change with the path")


def route(network: Network, service: Service) -> None:
    """The shortest way there is now. The service is down when there is none."""
    way = network.shortest(service.src, service.dst)
    service.links, service.origin["path"] = way or [], ASSUMED
    service.path = network.walk(service.src, service.links)
    if way is None:
        service.down = f"no way from {service.src} to {service.dst}"
    else:
        service.down = None if way else f"both its ends are at {service.src}"


def settle(network: Network) -> None:
    """
    Once links are down: a routed service takes another way, any other one waits on its path. And says
    which services are in a class nobody gave them: on a full radio link that decides who loses.
    """
    for service in network.services.values():
        failed = [name for name in service.links if not network.links[name].up]
        if service.routed and (failed or not service.links):
            route(network, service)
        elif failed:
            service.down = f"its path uses {failed[0]}, which is down"
        elif service.links:
            service.down = None
        over_radio = any(network.links[name].is_radio for name in service.links)
        if service.rate_mbps and over_radio and "dscp" not in service.origin:
            service.origin["dscp"] = ASSUMED
            network.assume(service.tfs_name or service.name, BEST_EFFORT, "site plan services.<service>.dscp, or a resize-service change with a dscp")


def _way(network: Network, service: Service, hops: List[Tuple[str, str]]) -> Optional[List[str]]:
    """The links between TeraFlowSDN's hops, which are (device, port) pairs: the way in and the way out of every device."""
    steps: List[Tuple[str, str, str]] = []          # node, port in, port out
    for device, port in hops:
        node = next((n for n in network.nodes.values() if device in (n.uuid, n.tfs_name)), None)
        if node is None:
            return None
        port = node.ports.get(port, port)
        if steps and steps[-1][0] == node.name:
            steps[-1] = (node.name, steps[-1][1], port)
        else:
            steps.append((node.name, port, port))
    if steps and steps[0][0] == service.dst:
        steps = [(node, out, into) for node, into, out in reversed(steps)]
    if not steps or (steps[0][0], steps[-1][0]) != (service.src, service.dst):
        return None
    way = []
    for (u, _, out), (v, into, _) in zip(steps, steps[1:]):
        between = network.between(u, v)
        if not between:
            return None
        way.append(next((lk.name for lk in between if lk.joins(u, out, v, into)), between[0].name))
    return way
