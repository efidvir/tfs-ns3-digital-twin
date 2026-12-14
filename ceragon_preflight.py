"""
Pre-flight of a transport slice on the ns-3 twin
================================================
Before a slice is applied, CER-Intent asks the twin whether the network can
carry it. The twin answers from the network as TeraFlowSDN describes it, not
from a hand-written scenario:

  topology     the twin's last sync (RFC 8345 or the TFS-API)
  equipment    what TeraFlowSDN says each device and link is, and the equipment
               files (src/netmodel, docs/EQUIPMENT.md)
  traffic      the services already provisioned (TFS-API), at their
               committed bandwidth, plus the candidate slice
  conditions   the site plan: hop distances and the design rain rate

Two ns-3 runs under the same weather:
  before   the services already provisioned
  after    the same, plus the candidate slice and its radio settings
           (an ACM floor becomes a min-mod event on the radio hop)

The verdict compares the "after" run with the slice's SLOs (bandwidth,
latency, loss), checks the modulation floor, and checks that the services
already provisioned keep their throughput. The answer is a simulation and is
labelled as one.

A network of sites and our radios is written the way it always was (NetModel,
twin_text): recorded runs are found by that text. Any other network, with
routers, fibre, optical, PON or other vendors' radios, is written by
netmodel/scenario.py, and the answer also says what was assumed.

Site plan (TWIN_SITE_PLAN, JSON), every key optional; netmodel/plan.py has them all:
  {"design_rain_mmh": 60, "rain_window_s": [2, 6], "sim_time_s": 8,
   "hop_distance_m": 250, "links": {"radio-1|radio-2": {"distance_m": 250}}}
"""
from __future__ import annotations

import collections
import copy
import json
import logging
import math
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# This file also lies at the repository root; the package netmodel is in src/ only
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path += [p for p in (_HERE, os.path.join(_HERE, "src")) if os.path.isdir(os.path.join(p, "netmodel")) and p not in sys.path]

from netmodel.evaluate import (NotSynchronised, conditions_of, group_assumptions, read_twin, refuse_errors,  # noqa: E402
                               run_told, simulation_told)
from netmodel.model import Link, Network, Node, NotInNetwork, Service, safe_name as _safe, unique_names  # noqa: E402
from netmodel.paths import TFS, route as take_shortest, set_path  # noqa: E402
from netmodel.plan import DEFAULTS as DEFAULT_PLAN, SitePlan, read_site_plan  # noqa: E402
from netmodel.reader import read_network, read_services  # noqa: E402
from netmodel.records import ControllerSilent, TfsRecords  # noqa: E402
from netmodel.radio import modulation_rank, same_family  # noqa: E402
from netmodel.report import lowest_modulation as lowest_of, service_results  # noqa: E402
from netmodel.scenario import Scenario, Segment, number_links, place, plan_timing, too_much_traffic, write  # noqa: E402

logger = logging.getLogger("CeragonPreflight")

THROUGHPUT_TOLERANCE = 0.99      # a flow keeps its SLO at 99 % of its offered rate
DEFAULT_MAX_LOSS_PCT = 0.1
DEFAULT_SLICE_DSCP = 34          # AF41: what a slice's traffic carries unless the intent says otherwise
EXISTING_DSCP = 0                # provisioned services without a marking: best effort


@dataclass
class Candidate:
    slice_id: str
    src: str
    dst: str
    bandwidth_mbps: float
    max_latency_ms: Optional[float] = None
    max_loss_pct: Optional[float] = None
    dscp: int = DEFAULT_SLICE_DSCP
    acm_floor: Optional[str] = None
    vlan_id: Optional[int] = None
    technology: Optional[str] = None

    @classmethod
    def from_request(cls, body: Dict[str, Any]) -> "Candidate":
        try:
            src, dst = body["src"], body["dst"]
            bandwidth = float(body["bandwidth_mbps"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("candidate needs src, dst and bandwidth_mbps") from exc
        floor = body.get("acm_floor")
        if isinstance(floor, dict):
            floor = floor.get("min_modulation") or floor.get("min")
        return cls(
            slice_id=str(body.get("slice_id") or f"slice-{src}-{dst}"),
            src=str(src), dst=str(dst), bandwidth_mbps=bandwidth,
            max_latency_ms=_opt_float(body.get("max_latency_ms")),
            max_loss_pct=_opt_float(body.get("max_loss_pct")),
            dscp=int(body.get("dscp", DEFAULT_SLICE_DSCP)),
            acm_floor=str(floor).upper().replace("-", "") if floor else None,
            vlan_id=body.get("vlan_id"),
            technology=body.get("technology"),
        )


def _opt_float(value: Any) -> Optional[float]:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def load_site_plan(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The site plan with the defaults for what it leaves out."""
    return {**json.loads(json.dumps(DEFAULT_PLAN)), **read_site_plan(overrides)}


# ── A network of sites and our radios ────────────────────────────────────────

@dataclass
class NetModel:
    """Sites, the cables between them and our radios, and the radio hops."""
    nodes: Dict[str, str] = field(default_factory=dict)              # name -> model ("host" for sites)
    wires: List[Tuple[str, str, float]] = field(default_factory=list)  # (a, b, Gbps)
    hops: List[Tuple[str, str, str, float]] = field(default_factory=list)  # (a, b, model, distance m)
    positions: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    sources: Dict[str, str] = field(default_factory=dict)
    steps: Dict[Tuple[str, str], str] = field(default_factory=dict)  # (link, node it leads to) -> its name in a route

    def path(self, src: str, dst: str) -> List[str]:
        adj: Dict[str, List[str]] = collections.defaultdict(list)
        for a, b, *_ in self.wires + self.hops:
            adj[a].append(b)
            adj[b].append(a)
        prev, queue, seen = {}, collections.deque([src]), {src}
        while queue:
            n = queue.popleft()
            if n == dst:
                break
            for m in sorted(adj[n]):
                if m not in seen:
                    seen.add(m)
                    prev[m] = n
                    queue.append(m)
        if dst not in seen:
            return []
        out = [dst]
        while out[-1] != src:
            out.append(prev[out[-1]])
        return list(reversed(out))


def is_plain(network: Network, plan: SitePlan) -> bool:
    """Whether NetModel can say it all: sites, our radios, hops the sync has marked, and no more than distances in the plan."""
    nodes = network.nodes
    return (all(n.product or n.kind == "site" or (n.kind == "other" and not n.tfs_type) for n in nodes.values())
            and all(_is_hop(network, link) for link in network.links.values() if link.is_radio)
            and not plan.more_than_distances())


def _is_hop(network: Network, link: Link) -> bool:
    """A radio link between two of our radios, as the twin's sync marks them."""
    return bool(link.synced.get("is_wireless")) and all(_marked_product(network.nodes[n]) for n in (link.a, link.b))


def _marked_product(node: Node) -> Optional[str]:
    return node.product if node.synced.get("is_ceragon") else None


def plain_model(network: Network, plan: Dict[str, Any], start: Optional[str] = None) -> NetModel:
    """The neutral model as NetModel: a radio without a known product is a host, as everything else."""
    model = NetModel()
    for name, node in network.nodes.items():
        product = _marked_product(node)
        model.nodes[name] = product or "host"
        model.sources[name] = "TFS-API inventory" if product else ("unknown model" if node.synced.get("is_ceragon") else "site")
    written, least = SitePlan(plan), float(plan["wire_rate_gbps"])
    segments = {}
    for link in network.links.values():
        a, b, hop = link.a, link.b, _is_hop(network, link)
        if hop:
            said, _ = written.link([link.name], link.names_back, [a], [b])
            distance = float(said.get("length_m", plan["hop_distance_m"]))
            model.hops.append((a, b, model.nodes[a], distance))
        else:
            cap = None if link.synced.get("is_wireless") else link.synced.get("total_capacity_gbps")
            model.wires.append((a, b, max(float(cap or least), least)))
        segments[link.name] = Segment(a, b, "", hop)
    number_links(list(segments.values()))
    model.steps = {(name, to): segment.step(to) for name, segment in segments.items() for to in (segment.a, segment.b)}
    first = _safe(start) if start else None
    order = sorted(model.nodes, key=lambda n: (n != first, model.nodes[n] != "host", n))
    offset = float(plan["host_offset_m"])
    model.positions = place(order, [(a, b, offset) for a, b, _ in model.wires] + [(a, b, d) for a, b, _, d in model.hops])
    return model


class _KnownDetails:
    """Device records the caller has already, in place of a controller."""

    def __init__(self, details: Dict[str, Optional[Dict[str, Any]]]):
        self._details = details

    def get_device_details(self, uid: str) -> Optional[Dict[str, Any]]:
        return self._details.get(uid)


def build_model(devices: List[Dict[str, Any]], links: List[Dict[str, Any]],
                details: Dict[str, Optional[Dict[str, Any]]], plan: Dict[str, Any],
                start: Optional[str] = None) -> NetModel:
    """The twin's synced topology plus device inventory -> nodes, wires and radio hops."""
    network = read_network({"nodes": devices, "links": links}, TfsRecords(_KnownDetails(details)), source="rfc8345")
    return plain_model(network, plan, start)


# ── Traffic ──────────────────────────────────────────────────────────────────

@dataclass
class Flow:
    name: str
    src: str
    dst: str
    rate_mbps: float
    dscp: int
    kind: str                       # "existing" | "slice"
    service: Optional[str] = None


def _service_capacity_mbps(svc: Dict[str, Any]) -> Optional[float]:
    for c in svc.get("service_constraints", []) or []:
        if "sla_capacity" in c:
            return float(c["sla_capacity"]["capacity_gbps"]) * 1000.0
    return None


def existing_flows(services: List[Dict[str, Any]], model: NetModel, skip: str, exclude: Optional[List[str]] = None,
                   overrides: Optional[Dict[str, Dict[str, Any]]] = None,
                   node_of: Callable[[str], str] = _safe) -> Tuple[List[Flow], List[Dict[str, Any]]]:
    """
    Active services with a committed bandwidth -> flows between their end devices.
    exclude    services to leave out (a what-if without them)
    overrides  {service: {"bandwidth_mbps": N}}: a service at another rate (a negotiation that shrinks it)
    node_of    the model's node for a service's device (TeraFlowSDN's services name devices by uuid)
    """
    flows, ignored = [], []
    leave_out = set(exclude or [])
    overrides = overrides or {}
    for svc in services:
        name = svc.get("name") or svc.get("service_id", {}).get("service_uuid", {}).get("uuid")
        status = (svc.get("service_status") or {}).get("service_status", "")
        if name == skip or "ACTIVE" not in str(status):
            continue
        if name in leave_out:
            ignored.append({"service": name, "reason": "left out by the request (what-if)"})
            continue
        eps = svc.get("service_endpoint_ids", []) or []
        rate = _service_capacity_mbps(svc)
        if name in overrides and overrides[name].get("bandwidth_mbps") is not None:
            rate = float(overrides[name]["bandwidth_mbps"])
        if len(eps) < 2 or not rate:
            ignored.append({"service": name, "reason": "no committed bandwidth" if not rate else "fewer than two endpoints"})
            continue
        src = node_of(eps[0]["device_id"]["device_uuid"]["uuid"])
        dst = node_of(eps[1]["device_id"]["device_uuid"]["uuid"])
        if src not in model.nodes or dst not in model.nodes:
            ignored.append({"service": name, "reason": "endpoints outside the synced topology"})
            continue
        flows.append(Flow(_safe(name), src, dst, rate, EXISTING_DSCP, "existing", service=name))
    return flows, ignored


def device_resolver(devices: List[Dict[str, Any]], client: Any) -> Callable[[str], str]:
    """
    A service's device -> its node in the model. TeraFlowSDN's services name their devices by uuid. The
    TFS-API topology has those uuids; the RFC 8345 topology has names only, so ask the TFS-API once per uuid.
    """
    known = {str(d.get("uuid") or d.get("name")): _safe(d.get("name") or d.get("uuid")) for d in devices}

    def node_of(ref: str) -> str:
        if ref not in known:
            known[ref] = _safe((client.get_device_details(ref) or {}).get("name") or ref)
        return known[ref]
    return node_of


# ── Scenario text ────────────────────────────────────────────────────────────

def twin_text(model: NetModel, flows: List[Flow], plan: Dict[str, Any], title: str,
              acm_floor: Optional[str] = None, floor_hops: Optional[List[Tuple[str, str]]] = None,
              routes: Optional[Dict[str, List[str]]] = None) -> str:
    rain = float(plan["design_rain_mmh"])
    start, end = (float(x) for x in plan["rain_window_s"])
    lines = [
        f"# {title}",
        "# topology: the twin's last sync from TeraFlowSDN; radios: TFS-API inventory;",
        f"# conditions: site plan (design rain {rain:g} mm/h between t={start:g}s and t={end:g}s)",
    ]
    for name in sorted(model.nodes, key=lambda n: (model.positions.get(n, (0, 0))[1], model.positions.get(n, (0, 0))[0])):
        x, y = model.positions.get(name, (0.0, 0.0))
        lines.append(f"node {name:<14} {model.nodes[name]:<10} {x:7.1f} {y:7.1f}")
    for a, b, rate in model.wires:
        lines.append(f"wire {a} {b} rate={rate:g}Gbps")
    for a, b, m, dist in model.hops:
        lines.append(f"link {a} {b} model={m} distance={dist:g}")
    stop = float(plan["sim_time_s"]) - 0.5     # traffic stops before the end, so packets in flight are not lost
    for f in flows:
        lines.append(f"flow {f.name} {f.src} {f.dst} {f.rate_mbps:g}Mbps dscp={f.dscp} start=0.5 stop={stop:g}")
    lines += [f"route {name} {' '.join(steps)}" for name, steps in (routes or {}).items()]
    if rain > 0:
        lines.append(f"rain {start:g} {end:g} {rain:g}")
    if acm_floor:
        for a, b in floor_hops or []:
            lines.append(f"event 0.05 {a} {b} min-mod {acm_floor}")
            lines.append(f"event 0.05 {b} {a} min-mod {acm_floor}")
    return "\n".join(lines) + "\n"


# ── Verdict ──────────────────────────────────────────────────────────────────

_MCS_RE = re.compile(r"MCS(\d+)", re.I)


def _mcs_index(name: Optional[str]) -> Optional[int]:
    m = _MCS_RE.search(str(name or ""))
    return int(m.group(1)) if m else None


def lowest_modulation(report: Dict[str, Any], hops: List[Tuple[str, str]]) -> Optional[str]:
    """Lowest modulation the hops reached, from the ACM timeline and the telemetry series."""
    keys = {f"{a}->{b}" for a, b in hops} | {f"{b}->{a}" for a, b in hops}
    seen = []
    for ev in report.get("timeline", []) or []:
        detail = str(ev.get("detail", ""))
        if ev.get("type") == "acm" and any(detail.startswith(k) for k in keys):
            seen += _MCS_RE.findall(detail)
    for key, points in (report.get("series") or {}).items():
        if key in keys:
            seen += [_MCS_RE.search(p.get("modulation", "")).group(1) for p in points
                     if _MCS_RE.search(p.get("modulation", ""))]
    for lk in report.get("links", []) or []:
        if lk.get("link") in keys:
            for c in (lk.get("state") or {}).get("carriers", []) or []:
                if _mcs_index(c.get("modulation")) is not None:
                    seen.append(str(_mcs_index(c.get("modulation"))))
    idx = [int(s) for s in seen]
    return f"MCS{min(idx)}" if idx else None


def _flow(report: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    return next((f for f in report.get("flows", []) or [] if f.get("name") == name), None)


def evaluate(before: Dict[str, Any], after: Dict[str, Any], cand: Candidate, slice_flow: Flow,
             existing: List[Flow], hops: List[Tuple[str, str]], lowest: Optional[str] = None,
             rank: Callable[[Optional[str]], Optional[int]] = _mcs_index) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    got = _flow(after, slice_flow.name) or {}
    thr = float(got.get("throughput_mbps") or 0.0)
    checks.append({"id": "bandwidth", "label": "Slice bandwidth",
                   "target": f"{cand.bandwidth_mbps:g} Mbps", "value": f"{thr:.0f} Mbps",
                   "ok": thr >= THROUGHPUT_TOLERANCE * cand.bandwidth_mbps})
    delay = float(got.get("mean_delay_ms") or 0.0)
    if cand.max_latency_ms is not None:
        checks.append({"id": "latency", "label": "Slice latency (mean)",
                       "target": f"≤ {cand.max_latency_ms:g} ms", "value": f"{delay:.2f} ms",
                       "ok": delay <= cand.max_latency_ms})
    loss = float(got.get("loss_pct") or 0.0)
    max_loss = cand.max_loss_pct if cand.max_loss_pct is not None else DEFAULT_MAX_LOSS_PCT
    checks.append({"id": "loss", "label": "Slice packet loss",
                   "target": f"≤ {max_loss:g} %", "value": f"{loss:.2f} %", "ok": loss <= max_loss})
    low = lowest or lowest_modulation(after, hops)
    if cand.acm_floor:
        ok = low is None or (rank(low) or 0) >= (rank(cand.acm_floor) or 0)
        checks.append({"id": "acm_floor", "label": "Radio modulation floor",
                       "target": f"≥ {cand.acm_floor}", "value": low or "n/a", "ok": ok})
    for f in existing:
        b, a = _flow(before, f.name) or {}, _flow(after, f.name) or {}
        b_thr, a_thr = float(b.get("throughput_mbps") or 0.0), float(a.get("throughput_mbps") or 0.0)
        checks.append({"id": f"existing:{f.name}", "label": f"Existing service {f.service}",
                       "target": f"keeps {b_thr:.0f} Mbps", "value": f"{a_thr:.0f} Mbps",
                       "ok": a_thr >= THROUGHPUT_TOLERANCE * b_thr})
    verdict = "pass" if all(c["ok"] for c in checks) else "fail"
    failed = [c["label"] for c in checks if not c["ok"]]
    return {"verdict": verdict, "checks": checks, "lowest_modulation": low,
            "summary": ("The twin predicts every SLO holds under the design rain."
                        if verdict == "pass" else
                        "The twin predicts a breach: " + ", ".join(failed) + ".")}


def _hop_summary(report: Dict[str, Any], hops: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
    return _hops_named(report, [f"{a}->{b}" for a, b in hops])


def _hops_named(report: Dict[str, Any], names: List[str]) -> List[Dict[str, Any]]:
    keys = ("link", "availability", "min_capacity_mbps", "avg_capacity_mbps", "max_capacity_mbps")
    return [{k: lk.get(k) for k in keys} for lk in report.get("links", []) or [] if lk.get("link") in names]


# ── The whole pre-flight ─────────────────────────────────────────────────────

NO_TRAFFIC = {"flows": [], "links": [], "timeline": [], "note": "no provisioned traffic"}


def run_preflight(ndti: Any, runner: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    """
    ndti     a NetworkDigitalTwinInstance (topology_shadow, tfs_client)
    runner   a CeragonNs3TwinRunner
    body     {"candidate": {...}, "plan": {...}, "exclude": [service, ...],
              "overrides": {service: {"bandwidth_mbps": N}}}
    """
    cand = Candidate.from_request(body.get("candidate") or {})
    plan, written = load_site_plan(body.get("plan")), SitePlan(read_site_plan(body.get("plan")))
    try:
        network, records = read_twin(ndti, written, strict=False)
    except NotSynchronised as exc:
        raise ValueError(str(exc)) from exc
    if records.says_nothing:            # not even what its devices are: no network to give a verdict about
        raise ControllerSilent(records.problems[0])
    if is_plain(network, written):
        return _preflight_of_sites_and_radios(ndti, runner, cand, plan, network, records, body)
    return _preflight_of_any_network(ndti, runner, cand, written, network, records, body)


def _preflight_of_sites_and_radios(ndti: Any, runner: Any, cand: Candidate, plan: Dict[str, Any], network: Network,
                                   records: TfsRecords, body: Dict[str, Any]) -> Dict[str, Any]:
    src, dst = _name_in(network, cand.src), _name_in(network, cand.dst)
    model = plain_model(network, plan, start=src)
    route = model.path(src, dst)
    if not route:
        raise ValueError(f"no path between {cand.src} and {cand.dst} in the synced topology")
    route_hops = [(a, b) for a, b, *_ in model.hops
                  if a in route and b in route and abs(route.index(a) - route.index(b)) == 1]

    services, unknown = [], None
    try:
        services = records.services(strict=True)
    except ControllerSilent as exc:     # the slice alone is simulated then, as ever, and the answer says so
        unknown = str(exc)
    devices = [{"uuid": ref, "name": n.name} for n in network.nodes.values() for ref in (n.synced.get("uuid") or n.tfs_name, n.uuid)]
    existing, ignored = existing_flows(services, model, skip=cand.slice_id, exclude=body.get("exclude"),
                                       overrides=body.get("overrides"), node_of=device_resolver(devices, ndti.tfs_client))
    slice_flow = Flow(_safe(cand.slice_id), src, dst, cand.bandwidth_mbps, cand.dscp, "slice")
    routes = _routes_held(network, model, existing, services, records)

    sim_time = float(plan["sim_time_s"])
    text_before = twin_text(model, existing, plan, "pre-flight BEFORE: services already provisioned", routes=routes)
    text_after = twin_text(model, existing + [slice_flow], plan,
                           f"pre-flight AFTER: provisioned services + slice {cand.slice_id}",
                           acm_floor=cand.acm_floor, floor_hops=route_hops, routes=routes)
    before = runner.run(text_before, sim_time=sim_time) if existing else NO_TRAFFIC
    after = runner.run(text_after, sim_time=sim_time)
    return {
        "insight": "simulated",
        "candidate": asdict(cand),
        "plan": {k: plan[k] for k in ("design_rain_mmh", "rain_window_s", "sim_time_s")},
        "network": {
            "topology_source": getattr(ndti, "topology_source", None),
            "nodes": [{"name": n, "model": m, "source": model.sources.get(n)} for n, m in model.nodes.items()],
            "radio_hops": [{"a": a, "b": b, "model": m, "distance_m": d} for a, b, m, d in model.hops],
            "path": route,
            "existing_services": [asdict(f) for f in existing],
            "ignored_services": ignored,
            **({"services_unknown": unknown} if unknown else {}),
        },
        "scenarios": {
            "before": {"twin_text": text_before, "report": before, "hops": _hop_summary(before, route_hops)},
            "after": {"twin_text": text_after, "report": after, "hops": _hop_summary(after, route_hops)},
        },
        "engine": (after.get("execution") or {}),
        **evaluate(before, after, cand, slice_flow, existing, route_hops),
    }


def _name_in(network: Network, ref: str) -> str:
    try:
        return network.node(ref).name
    except NotInNetwork:
        return _safe(ref)


def _routes_held(network: Network, model: NetModel, existing: List[Flow], services: List[Dict[str, Any]],
                 records: TfsRecords) -> Dict[str, List[str]]:
    """
    The paths TeraFlowSDN holds for the existing services, for those that could go another way. Where
    there is one way only, nothing has to be said, and the scenario is the one recorded runs have.
    """
    routes = {}
    for flow in existing:
        way = network.shortest(flow.src, flow.dst)
        if not way or network.only_way(flow.src, way):
            continue
        record = next(s for s in services if flow.service in (s.get("name"), s.get("service_id", {}).get("service_uuid", {}).get("uuid")))
        service = Service(flow.name, flow.src, flow.dst)
        set_path(network, service, records.path_hops(record))
        if service.origin["path"] == TFS:
            routes[flow.name] = [flow.src, *(model.steps[link, to] for link, to in zip(service.links, service.path[1:]))]
    return routes


def _preflight_of_any_network(ndti: Any, runner: Any, cand: Candidate, plan: SitePlan, network: Network,
                              records: TfsRecords, body: Dict[str, Any]) -> Dict[str, Any]:
    """
    The same question and the same answer for a network with any equipment; the traffic is pinned to its paths.
    Without the services that are there already there is no verdict: ControllerSilent.
    """
    if not (cand.bandwidth_mbps > 0 and math.isfinite(cand.bandwidth_mbps)) or not 0 <= cand.dscp <= 63:
        raise ValueError("candidate needs a bandwidth_mbps above 0, and a dscp from 0 to 63 if any")
    read_services(network, records.services(strict=True), records, plan)
    _leave_out_and_resize(network, cand, body)
    existing = [Flow(s.name, s.src, s.dst, s.rate_mbps, s.dscp, "existing", service=s.tfs_name)
                for s in network.services.values() if s.rate_mbps]
    before_net = copy.deepcopy(network)
    new = _candidate_service(network, cand)
    radio_links = [network.links[name] for name in new.links if network.links[name].is_radio]
    if cand.acm_floor:
        for link in radio_links:
            if same_family(cand.acm_floor, link.radio.get("max_modulation")):
                link.floor = cand.acm_floor
            else:
                network.notes.append(f"{link.name}: {cand.acm_floor} is no modulation of this radio (up to {link.radio.get('max_modulation')})")

    conditions = conditions_of({}, plan)
    too_much = too_much_traffic(network, conditions)
    if too_much:
        raise ValueError(too_much)
    timing = plan_timing([network], conditions)     # both runs under the same weather, for the same time
    runs = {}
    for name, net in (("before", before_net), ("after", network)):
        scenario = write(net, conditions, timing)
        empty = name == "before" and not existing
        report = NO_TRAFFIC if empty else runner.run(scenario.text, sim_time=timing.sim_time_s, telemetry_interval=timing.sample_s)
        refuse_errors(report)
        runs[name] = (scenario, report)
    (_, before), (after_scenario, after) = runs["before"], runs["after"]
    there = [key for link, sender in zip(new.links, new.path) if network.links[link] in radio_links for key in after_scenario.keys(link, sender)]
    both = [key for link in radio_links for end in (link.a, link.b) for key in after_scenario.keys(link.name, end)]
    return {
        "insight": "simulated",
        "candidate": asdict(cand),
        "plan": {"design_rain_mmh": conditions.rain_mmh, "rain_window_s": list(conditions.rain_window_s), "sim_time_s": conditions.sim_time_s},
        "network": {
            "topology_source": getattr(ndti, "topology_source", None),
            "nodes": [{"name": n.name, "model": n.product or n.model or n.kind, "source": n.origin.get("model", n.origin["kind"]),
                       "kind": n.kind, "vendor": n.vendor, "profile": n.profile} for n in network.nodes.values()],
            "radio_hops": [{"a": lk.a, "b": lk.b, "model": lk.radio.get("product") or lk.profile, "distance_m": lk.length_m}
                           for lk in network.links.values() if lk.is_radio],
            "path": new.path,
            "existing_services": [asdict(f) for f in existing],
            "ignored_services": network.left_out,
        },
        "scenarios": {name: {"twin_text": scenario.text, "report": report, "hops": _hops_named(report, there)}
                      for name, (scenario, report) in runs.items()},
        "engine": (after.get("execution") or {}),
        "simulation": {**simulation_told(timing, conditions, [network]), **run_told(after_scenario, after)},
        "assumptions": group_assumptions(network.assumptions),
        "notes": network.notes,
        **evaluate(_as_flows(*runs["before"]), _as_flows(after_scenario, after), cand,
                   Flow(new.name, new.src, new.dst, cand.bandwidth_mbps, cand.dscp, "slice"), existing, [],
                   lowest=lowest_of(after, both), rank=modulation_rank),
    }


def _leave_out_and_resize(network: Network, cand: Candidate, body: Dict[str, Any]) -> None:
    """The slice itself when it exists already, and what the request leaves out or resizes."""
    overrides, leave_out = body.get("overrides") or {}, set(body.get("exclude") or [])
    for service in list(network.services.values()):
        rate = (overrides.get(service.tfs_name) or {}).get("bandwidth_mbps")
        reason = None
        if service.tfs_name == cand.slice_id or service.tfs_name in leave_out:
            del network.services[service.name]
            reason = "left out by the request (what-if)" if service.tfs_name in leave_out else None
        elif rate is None:
            continue
        else:
            service.rate_mbps = max(0.0, float(rate))
            reason = None if service.rate_mbps else "no committed bandwidth"
        network.left_out = [x for x in network.left_out if x["service"] != service.tfs_name]
        if reason:
            network.left_out.append({"service": service.tfs_name, "reason": reason})


def _candidate_service(network: Network, cand: Candidate) -> Service:
    try:
        src, dst = network.node(cand.src).name, network.node(cand.dst).name
    except NotInNetwork as exc:
        raise ValueError(str(exc)) from exc
    service = Service(unique_names([*network.services, cand.slice_id])[-1], src, dst, tfs_name=cand.slice_id,
                      rate_mbps=cand.bandwidth_mbps, dscp=cand.dscp, state="new")
    take_shortest(network, service)
    if service.down:
        raise ValueError(f"no path between {cand.src} and {cand.dst} in the synced topology")
    network.services[service.name] = service
    return service


def _as_flows(scenario: Scenario, report: Dict[str, Any]) -> Dict[str, Any]:
    """The services' results by the names of their flows, for the verdict."""
    names = [s.name for s in scenario.network.services.values() if s.rate_mbps]
    return {"flows": [{**result, "name": name} for name, result in zip(names, service_results(scenario, report))]}
