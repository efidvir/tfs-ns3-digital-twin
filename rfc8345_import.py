"""
RFC 8345 topology import for the digital twin
=============================================
Reads an ``ietf-network:networks`` document, as TeraFlowSDN serves it at
``/restconf/data/ietf-network:networks/``, and returns the twin's topology
model: the same (devices, links) lists ``TfsApiClient.get_topology_model``
returns from the TFS API, so the rest of the twin (NS-3 export, what-if) is
unchanged.

Accepted replies:

* the RFC 8040 document, ``{"ietf-network:networks": {"network": [...]}}``;
* TeraFlowSDN's libyang renderer (its default): a JSON list holding one such
  document per context and topology;
* identifiers as TeraFlowSDN writes them, ``urn:tfs:<node|tp|link|network>:<name>``,
  or plain. The twin keeps the plain name, which TeraFlowSDN's own API takes.

The twin reads TeraFlowSDN's default topology, ``admin``, or else the first
network. A network without nodes, or a reply without networks, is an empty
topology: TeraFlowSDN answered and holds nothing. A reply that is not an
``ietf-network:networks`` document raises ``ValueError``.

Link capacity comes from the RFC 8795 TE attributes when present
(``max-link-bandwidth`` in kbps). TeraFlowSDN lists a node's termination
point only when it has an IP address, so a radio sector (``rf-sector-*``)
often shows only as a link end: a node with a radio sector, on the node or at
a link end, is a radio, and links on one are wireless. A link's name counts only
when neither node shows a radio sector, because link names carry node names: a
cable to "radio-1" is a cable. RFC 8345 links are directional; a link and its
reverse become one twin link, which keeps the name and the capacity of the
other one under ``reverse``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_CAPACITY_GBPS = 1.0
DEFAULT_NETWORK = "admin"  # TeraFlowSDN's default topology
_NETWORKS_KEYS = ("ietf-network:networks", "networks")


def _plain(value: Any, kind: str) -> str:
    """An identifier without TeraFlowSDN's ``urn:tfs:<kind>:`` prefix."""
    text = str(value)
    prefix = f"urn:tfs:{kind}:"
    return text[len(prefix):] if text.startswith(prefix) else text


def _entries(parent: Dict[str, Any], key: str) -> List[Dict[str, Any]]:
    """The YANG list under ``key``: missing is empty, anything but a list of objects is malformed."""
    value = parent.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise ValueError(f"malformed '{key}' in the ietf-network:networks document")
    return value


def _networks(doc: Any) -> List[Dict[str, Any]]:
    """Every network in the reply: one document, or TeraFlowSDN's list of them (one per topology)."""
    networks: List[Dict[str, Any]] = []
    for item in doc if isinstance(doc, list) else [doc]:
        body = None
        if isinstance(item, dict):
            body = next((item[k] for k in _NETWORKS_KEYS if k in item), item if "network" in item else None)
        if not isinstance(body, dict):
            raise ValueError("not an ietf-network:networks document")
        networks.extend(_entries(body, "network"))
    return networks


def _pick_network(networks: List[Dict[str, Any]], network_id: Optional[str]) -> Dict[str, Any]:
    if network_id is not None:
        for net in networks:
            if network_id in (net.get("network-id"), _plain(net.get("network-id"), "network")):
                return net
        raise ValueError(f"network '{network_id}' not in the document")
    for net in networks:
        if _plain(net.get("network-id"), "network") == DEFAULT_NETWORK:
            return net
    return networks[0] if networks else {}


def _capacity_gbps(link: Dict[str, Any]) -> Optional[float]:
    bw: Any = link
    for key in ("ietf-te-topology:te", "te-link-attributes", "max-link-bandwidth", "te-bandwidth"):
        bw = bw.get(key) if isinstance(bw, dict) else None
    if not isinstance(bw, dict):
        return None
    kbps = bw.get("ietf-eth-te-topology:eth-bandwidth") or bw.get("eth-bandwidth")
    try:
        return float(kbps) / 1e6
    except (TypeError, ValueError):
        return None


def _is_radio_tp(tp: Optional[str]) -> bool:
    return str(tp or "").lower().startswith("rf-sector-")


def _link_end(link: Dict[str, Any], side: str) -> Tuple[str, Optional[str]]:
    """(node as the link names it, plain termination point) of a link's 'source' or 'destination'."""
    ref = link.get(side)
    ref = ref if isinstance(ref, dict) else {}
    leaf = "source" if side == "source" else "dest"
    tp = ref.get(f"{leaf}-tp")
    return str(ref.get(f"{leaf}-node")), (None if tp is None else _plain(tp, "tp"))


def to_twin_topology(doc: Any, network_id: Optional[str] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    net = _pick_network(_networks(doc), network_id)
    nodes = _entries(net, "node")
    raw_links = _entries(net, "ietf-network-topology:link")

    link_tps: Dict[str, Set[str]] = {}  # termination points at link ends, by node as the links name it
    for link in raw_links:
        for side in ("source", "destination"):
            node_ref, tp = _link_end(link, side)
            if tp is not None:
                link_tps.setdefault(node_ref, set()).add(tp)

    devices: List[Dict[str, Any]] = []
    index: Dict[str, int] = {}  # node-id as written and plain -> device index
    for node in sorted(nodes, key=lambda n: _plain(n.get("node-id"), "node")):
        node_id = str(node.get("node-id"))
        uid = _plain(node_id, "node")
        l3 = node.get("ietf-l3-unicast-topology:l3-node-attributes")
        name = (l3.get("name") if isinstance(l3, dict) else None) or node.get("name") or uid
        tps = [_plain(tp.get("tp-id"), "tp") for tp in _entries(node, "ietf-network-topology:termination-point")]
        ports = [*tps, *link_tps.get(node_id, ()), *link_tps.get(uid, ())]
        is_radio = any(_is_radio_tp(p) for p in ports)
        idx = len(devices)
        devices.append({
            "index": idx,
            "uuid": uid,
            "name": str(name),
            "device_type": "ceragon-wireless" if is_radio else "packet-router",
            "operational_status": 2,
            "endpoints": [{"endpoint_id": {"endpoint_uuid": {"uuid": tp}}, "name": tp} for tp in tps],
            "num_endpoints": len(tps),
            "config_rules": {},
            "is_ceragon": is_radio,
        })
        index.setdefault(node_id, idx)
        index.setdefault(uid, idx)

    links: List[Dict[str, Any]] = []
    kept: Dict[Any, Dict[str, Any]] = {}  # the two ends -> the twin's link between them
    for link in raw_links:
        a_ref, a_tp = _link_end(link, "source")
        b_ref, b_tp = _link_end(link, "destination")
        if a_ref not in index or b_ref not in index:
            continue
        a, b = devices[index[a_ref]]["uuid"], devices[index[b_ref]]["uuid"]
        key = tuple(sorted([(a, str(a_tp)), (b, str(b_tp))]))
        raw_id = link.get("link-id")
        link_id = _plain(raw_id, "link") if raw_id is not None else f"{a}/{a_tp}=={b}/{b_tp}"
        capacity = _capacity_gbps(link)
        if key in kept:  # the way back: what it is called, and its own capacity when it has one
            if kept[key]["src_uuid"] == b:
                kept[key].setdefault("reverse", {
                    "uuid": link_id, "name": link_id, "src_endpoint": a_tp, "dst_endpoint": b_tp,
                    "total_capacity_gbps": capacity, "capacity_source": "rfc8795-te" if capacity is not None else "default"})
            continue
        wireless = _is_radio_tp(a_tp) or _is_radio_tp(b_tp)
        if not (devices[index[a_ref]]["is_ceragon"] or devices[index[b_ref]]["is_ceragon"]):
            wireless = any(w in link_id.lower() for w in ("wireless", "radio", "mmwave"))
        links.append({
            "index": len(links),
            "uuid": link_id,
            "name": link_id,
            "src_index": index[a_ref],
            "src_uuid": a,
            "src_endpoint": a_tp or "port-0",
            "dst_index": index[b_ref],
            "dst_uuid": b,
            "dst_endpoint": b_tp or "port-0",
            "total_capacity_gbps": capacity if capacity is not None else DEFAULT_CAPACITY_GBPS,
            "capacity_source": "rfc8795-te" if capacity is not None else "default",
            "delay": "0.5ms" if wireless else "1.5ms",
            "is_wireless": wireless,
        })
        kept[key] = links[-1]
    return devices, links
