"""
What a candidate may change
===========================
Every change works on a copy of the network; nothing leaves the twin. A change that is badly written
is the request's mistake (RequestError, with the field). A change that does not fit this network, a
service it does not have or a path with a gap, fails its candidate alone (CannotBuild).
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Tuple

from .model import RADIO_MEDIA, Link, Network, NotInNetwork, Service, unique_names
from .paths import BEST_EFFORT, REQUEST, route, settle
from .plan import new_rates
from .radio import MCS, QAM, clear_sky_mbps, give_capacity, in_words, modulation_name, modulation_rank, same_family

NEW_SERVICE_DSCP = 34                   # AF41, as a slice of the pre-flight


class RequestError(ValueError):
    """The request is wrong; `field` says where."""

    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}" if field else message)
        self.field, self.message = field, message


class CannotBuild(RequestError):
    """The candidate does not fit the network."""


# ── reading values ───────────────────────────────────────────────────────────

def text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RequestError(field, f"must be a text, not {value!r}")
    return value.strip()


def number(low: float, high: float = math.inf) -> Callable[[Any, str], float]:
    def read(value: Any, field: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
            limits = f"from {low:g} to {high:g}" if math.isfinite(high) else f"of {low:g} or more"
            raise RequestError(field, f"must be a number {limits}, not {value!r}")
        return float(value)
    return read


def one_of(*words: str) -> Callable[[Any, str], str]:
    def read(value: Any, field: str) -> str:
        if value not in words:
            raise RequestError(field, f"must be one of {', '.join(words)}, not {value!r}")
        return value
    return read


def dscp(value: Any, field: str) -> int:
    if number(0, 63)(value, field) != int(value):
        raise RequestError(field, f"must be a whole number, not {value!r}")
    return int(value)


def modulation(value: Any, field: str) -> str:
    if not modulation_name(value):
        raise RequestError(field, f"must be one of {', '.join(QAM)} or {MCS[0]} to {MCS[-1]}, not {value!r}")
    return modulation_name(value)


def path(value: Any, field: str) -> List[Dict[str, str]]:
    """["pe-1", "p-2", ...]; a step may name the link it takes: {"node": "p-2", "link": "south"}"""
    if not isinstance(value, list) or len(value) < 2:
        raise RequestError(field, "must be the list of devices from one end of the service to the other")
    steps = []
    for i, step in enumerate(value):
        step = {"node": step} if isinstance(step, str) else step
        steps.append(fields(step, f"{field}[{i}]", {"node": text}, {"link": text}))
    return steps


def fields(entry: Any, field: str, required: Dict[str, Callable], optional: Dict[str, Callable]) -> Dict[str, Any]:
    """The known fields of an object, each read by its own function."""
    if not isinstance(entry, dict):
        raise RequestError(field, "must be an object")
    prefix = f"{field}." if field else ""
    for name in entry:
        if name not in required and name not in optional:
            raise RequestError(prefix + name, f"is not known here; known are {', '.join([*required, *optional])}")
    for name in required:
        if entry.get(name) is None:
            raise RequestError(prefix + name, "is missing")
    return {name: {**required, **optional}[name](value, prefix + name) for name, value in entry.items() if value is not None}


# ── the changes ──────────────────────────────────────────────────────────────

RATE = number(0.001, 1_000_000)
SHAPES: Dict[str, Tuple[Dict[str, Callable], Dict[str, Callable]]] = {
    "add-service": ({"service": text, "src": text, "dst": text, "rate_mbps": RATE}, {"dscp": dscp, "path": path}),
    "remove-service": ({"service": text}, {}),
    "resize-service": ({"service": text, "rate_mbps": RATE}, {"dscp": dscp}),
    "move-service": ({"service": text, "path": path}, {}),
    "set-link": ({"link": text}, {"rate_mbps": RATE, "rate_back_mbps": RATE, "min_modulation": modulation, "state": one_of("up", "down")}),
    "fail-link": ({"link": text}, {}),
    "fail-node": ({"node": text}, {}),
}


def read_change(entry: Any, field: str) -> Dict[str, Any]:
    op = entry.get("op") if isinstance(entry, dict) else None
    if op not in SHAPES:
        raise RequestError(f"{field}.op" if isinstance(entry, dict) else field, f"must be one of {', '.join(SHAPES)}, not {op!r}")
    entry = dict(entry)
    if "bandwidth_mbps" in entry and "rate_mbps" in SHAPES[op][0]:       # the pre-flight's word for it
        entry.setdefault("rate_mbps", entry.pop("bandwidth_mbps"))
    required, optional = SHAPES[op]
    change = fields(entry, field, {"op": text, **required}, optional)
    if op == "set-link" and len(change) == 2:
        raise RequestError(field, f"needs one of {', '.join(optional)}")
    return change


def apply_changes(network: Network, changes: List[Dict[str, Any]], field: str) -> None:
    """One after the other; then the services that lost their way are settled."""
    for i, change in enumerate(changes):
        try:
            _APPLY[change["op"]](network, change)
        except CannotBuild as exc:
            raise CannotBuild(f"{field}[{i}].{exc.field}", exc.message) from exc
    settle(network)


def _find(find: Callable[[str], Any], change: Dict[str, Any], name: str) -> Any:
    try:
        return find(change[name])
    except NotInNetwork as exc:
        raise CannotBuild(name, str(exc)) from exc


def _add_service(network: Network, change: Dict[str, Any]) -> None:
    name = change["service"]
    if any(name in (s.name, s.tfs_name) for s in network.services.values()):
        raise CannotBuild("service", f"'{name}' exists already: resize it or move it")
    src, dst = _find(network.node, change, "src").name, _find(network.node, change, "dst").name
    safe = unique_names([*network.services, name])[-1]
    service = Service(safe, src, dst, tfs_name=name, rate_mbps=change["rate_mbps"], dscp=change.get("dscp", NEW_SERVICE_DSCP),
                      state="new", origin={"rate_mbps": REQUEST, "dscp": REQUEST})
    if "path" in change:
        _take_path(network, service, change["path"])
    else:
        route(network, service)
        if service.down:
            raise CannotBuild("dst", service.down)
        network.assume(name, f"the shortest way, {' - '.join(service.path)}", "the change's path")
    network.services[safe] = service


def _remove_service(network: Network, change: Dict[str, Any]) -> None:
    del network.services[_find(network.service, change, "service").name]


def _resize_service(network: Network, change: Dict[str, Any]) -> None:
    service = _find(network.service, change, "service")
    service.rate_mbps, service.origin["rate_mbps"] = change["rate_mbps"], REQUEST
    if "dscp" in change:
        service.dscp, service.origin["dscp"] = change["dscp"], REQUEST
        network.assumptions = [a for a in network.assumptions if (a.about, a.assumed) != (service.tfs_name, BEST_EFFORT)]


def _move_service(network: Network, change: Dict[str, Any]) -> None:
    _take_path(network, _find(network.service, change, "service"), change["path"])


def _take_path(network: Network, service: Service, steps: List[Dict[str, str]]) -> None:
    nodes = []
    for i, step in enumerate(steps):
        try:
            nodes.append(network.node(step["node"]).name)
        except NotInNetwork as exc:
            raise CannotBuild(f"path[{i}]", str(exc)) from exc
        if nodes[-1] in nodes[:-1]:
            raise CannotBuild(f"path[{i}]", f"it passes {step['node']} twice")
    for i, end, word in ((0, service.src, "starts"), (len(nodes) - 1, service.dst, "ends")):
        if nodes[i] != end:
            raise CannotBuild(f"path[{i}]", f"it {word} at {nodes[i]}, the service at {end}")
    service.links = [_step(network, u, v, steps[i + 1].get("link"), f"path[{i + 1}]") for i, (u, v) in enumerate(zip(nodes, nodes[1:]))]
    service.path, service.down, service.origin["path"] = nodes, None, REQUEST


def _step(network: Network, u: str, v: str, wanted: Optional[str], field: str) -> str:
    """The link of one step: the one it names, else the first that is up."""
    between = network.between(u, v)
    if wanted is not None:
        try:
            link = network.link(wanted)
        except NotInNetwork as exc:
            raise CannotBuild(f"{field}.link", str(exc)) from exc
        if link not in between:
            raise CannotBuild(f"{field}.link", f"{link.name} does not join {u} and {v}")
        between = [link]
    up = [lk for lk in between if lk.up]
    if not up:
        raise CannotBuild(field, f"the link from {u} to {v} is down" if between else f"no link from {u} to {v}")
    return up[0].name


def _set_link(network: Network, change: Dict[str, Any]) -> None:
    link: Link = _find(network.link, change, "link")
    if "state" in change:
        link.up = change["state"] == "up"
    if "rate_mbps" in change or "rate_back_mbps" in change:
        _set_rate(network, link, change)
    if "min_modulation" in change:
        highest = link.radio.get("max_modulation")
        if not link.is_radio:
            raise CannotBuild("min_modulation", f"{link.name} is simulated as no radio link, it is a cable or {link.medium}"
                              if link.medium in RADIO_MEDIA else f"{link.name} is no radio link, it is {link.medium}")
        if not same_family(change["min_modulation"], highest) or modulation_rank(change["min_modulation"]) > modulation_rank(highest):
            raise CannotBuild("min_modulation", f"this radio goes up to {highest}")
        link.floor = change["min_modulation"]


def _set_rate(network: Network, link: Link, change: Dict[str, Any]) -> None:
    """rate_mbps runs from the first end to the second, in the order the change names them ("b|a") or the link has."""
    there, back = change.get("rate_mbps"), change.get("rate_back_mbps")
    if link.is_radio:
        _set_capacity(network, link, there, back)
        return
    from_b = network.named_from_b(change["link"], link)
    now = (link.rate_ab_mbps, link.rate_ba_mbps)
    new = new_rates(now[::-1] if from_b else now, there, back)
    link.rate_ab_mbps, link.rate_ba_mbps = new[::-1] if from_b else new
    link.origin["rate_mbps"] = link.origin["rate_back_mbps"] = REQUEST


def _set_capacity(network: Network, link: Link, there: Optional[float], back: Optional[float]) -> None:
    """Another capacity of a radio link, where its radio has room for it."""
    if link.radio.get("product") or (there and back and there != back):
        raise CannotBuild("rate_mbps", "a radio's rate follows from its modulation; min_modulation sets a floor")
    link.radio.pop("capacity_mbps", None)
    if not give_capacity(link, there or back):
        raise CannotBuild("rate_mbps", f"its radio carries at most {clear_sky_mbps(link.radio):.0f} Mbps with the values it has: {in_words(link.radio)}")
    link.origin["rate_mbps"] = REQUEST
    network.assume(link.name, f"a radio of {in_words(link.radio)}, to carry the {there or back:g} Mbps of the link ({REQUEST})",
                   "site plan links.<link>.radio")


def _fail_link(network: Network, change: Dict[str, Any]) -> None:
    _find(network.link, change, "link").up = False


def _fail_node(network: Network, change: Dict[str, Any]) -> None:
    node = _find(network.node, change, "node").name
    for link in network.links.values():
        if node in (link.a, link.b):
            link.up = False


_APPLY = {"add-service": _add_service, "remove-service": _remove_service, "resize-service": _resize_service,
          "move-service": _move_service, "set-link": _set_link, "fail-link": _fail_link, "fail-node": _fail_node}
