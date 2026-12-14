"""
The evaluation interface: what if
=================================
One request holds candidates, each a list of changes to the network as it is now. Every candidate
runs on NS-3 under the same conditions, and the answer says for each what the services get, what
the links carry and whether the objectives hold, and ranks them. Nothing is sent to TeraFlowSDN.

docs/EVALUATION_INTERFACE.md describes request, answer and errors. POST /api/v1/twin/evaluate and
the MCP tool evaluate_change both end here.
"""
from __future__ import annotations

import copy
import logging
import os
import time
from dataclasses import asdict
from typing import Any, Dict, List, Optional, Tuple, Union

from .changes import CannotBuild, RequestError, apply_changes, fields, number, one_of, read_change, text
from .equipment import Equipment
from .model import Assumption, Link, Network
from .plan import DEFAULTS, SitePlan, read_site_plan
from .reader import read_network, read_services
from .records import TfsRecords
from .report import link_results, service_results
from .scenario import Conditions, Scenario, Timing, packet_budget, packets_per_s, plan_timing, too_much_traffic, write

logger = logging.getLogger("NetModel")

METRICS = {"throughput_mbps": "ge", "mean_delay_ms": "le", "p99_delay_ms": "le", "loss_pct": "le"}
OPS = {"ge": "ge", ">=": "ge", "gt": "gt", ">": "gt", "le": "le", "<=": "le", "lt": "lt", "<": "lt"}
THROUGHPUT_TOLERANCE_PCT = 1.0          # a service has its rate at 99 % of it, as in the pre-flight
MOST_CANDIDATES = 10


class NotSynchronised(RuntimeError):
    """The twin has no topology yet."""


# ── the network as it is now ─────────────────────────────────────────────────

def read_twin(twin: Any, plan: SitePlan, strict: bool = True) -> Tuple[Network, TfsRecords]:
    """The topology of the twin's last sync, with what TeraFlowSDN says about it now; no services yet."""
    topology = twin.topology_shadow or {}
    if not topology.get("nodes"):
        raise NotSynchronised("the twin has no topology yet; sync it first")
    records = TfsRecords(twin.tfs_client, strict=strict)
    network = read_network(topology, records, plan, Equipment.from_environment(), source=getattr(twin, "topology_source", None),
                           synced_at=getattr(twin, "last_sync_time", None))
    return network, records


def network_now(twin: Any, plan: SitePlan) -> Network:
    network, records = read_twin(twin, plan)
    read_services(network, records.services(), records, plan)
    return network


# ── the request ──────────────────────────────────────────────────────────────

def most_candidates() -> int:
    return int(os.getenv("TWIN_MAX_CANDIDATES", "") or MOST_CANDIDATES)


def read_request(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise RequestError("", "the request must be a JSON object")
    request = fields(body, "", {"candidates": _candidates}, {
        "request_id": text, "objectives": _objectives, "conditions": _conditions, "plan": _object,
        "with_scenario": _flag, "sync": _flag, "instance_id": text})
    adds = {c["service"] for candidate in request["candidates"] for c in candidate["changes"] if c["op"] == "add-service"}
    request["new_services"] = adds
    return request


def _flag(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise RequestError(field, f"must be true or false, not {value!r}")
    return value


def _object(value: Any, field: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise RequestError(field, "must be an object")
    return value


def _list(value: Any, field: str) -> List[Any]:
    if not isinstance(value, list):
        raise RequestError(field, "must be a list")
    return value


def _candidates(value: Any, field: str) -> List[Dict[str, Any]]:
    if not _list(value, field):
        raise RequestError(field, "needs at least one candidate; one without changes is the network as it is")
    if len(value) > most_candidates():
        raise RequestError(field, f"at most {most_candidates()} in one request, not {len(value)}")
    found: List[Dict[str, Any]] = []
    for i, entry in enumerate(value):
        where = f"{field}[{i}]"
        candidate = fields(entry, where, {"id": text}, {"changes": _list})
        if candidate["id"] in [c["id"] for c in found]:
            raise RequestError(f"{where}.id", f"'{candidate['id']}' is there twice")
        candidate["changes"] = [read_change(c, f"{where}.changes[{j}]") for j, c in enumerate(candidate.get("changes", []))]
        found.append(candidate)
    return found


def _objectives(value: Any, field: str) -> List[Dict[str, Any]]:
    found = []
    for i, entry in enumerate(_list(value, field)):
        objective = fields(entry, f"{field}[{i}]", {"service": text, "metric": one_of(*METRICS), "value": number(0)}, {"op": one_of(*OPS)})
        objective["op"] = OPS[objective.get("op", METRICS[objective["metric"]])]
        found.append(objective)
    return found


def _window(value: Any, field: str) -> List[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise RequestError(field, f"must be [from, to] in seconds, not {value!r}")
    start, end = (number(0)(v, f"{field}[{i}]") for i, v in enumerate(value))
    if end <= start:
        raise RequestError(field, "must end after it starts")
    return [start, end]


# a condition, the site plan's word for it, and how either is read
WEATHER = {"rain_mmh": ("design_rain_mmh", number(0, 300)), "rain_window_s": ("rain_window_s", _window), "sim_time_s": ("sim_time_s", number(1, 60))}


def _conditions(value: Any, field: str) -> Dict[str, Any]:
    return fields(value, field, {}, {name: read for name, (_, read) in WEATHER.items()})


def conditions_of(asked: Dict[str, Any], plan: SitePlan) -> Conditions:
    """
    The weather and the length of a run: the request's, else the site plan's. A storm window is made for a
    certain time: where another time is simulated and the request names no window, it moves with the time.
    """
    def planned(name: str) -> Any:
        key, read = WEATHER[name]
        try:
            return read(plan.value(key), key)
        except RequestError as exc:
            raise ValueError(f"site plan {exc}") from exc

    rain, sim_time = (asked[name] if name in asked else planned(name) for name in ("rain_mmh", "sim_time_s"))
    window = asked.get("rain_window_s")
    if window is None:
        made_for = planned("sim_time_s") if "rain_window_s" in plan.written else DEFAULTS["sim_time_s"]
        window = [t * sim_time / made_for for t in planned("rain_window_s")]
    if rain and window[1] > sim_time:
        late = f"ends after the {sim_time:g} s that are simulated"
        raise RequestError("conditions.rain_window_s", late) if "rain_window_s" in asked else ValueError(f"site plan rain_window_s {late}")
    return Conditions(rain, (window[0], window[1]), sim_time, packet_budget())


# ── the evaluation ───────────────────────────────────────────────────────────

def evaluate(twin: Any, runner: Any, body: Any) -> Dict[str, Any]:
    """
    twin     a NetworkDigitalTwinInstance (topology_shadow, tfs_client)
    runner   a CeragonNs3TwinRunner
    """
    request = read_request(body)
    plan = SitePlan(read_site_plan(request.get("plan")))
    network = network_now(twin, plan)
    for i, objective in enumerate(request.get("objectives", [])):
        known = request["new_services"] | {n for s in network.services.values() for n in (s.name, s.tfs_name, s.uuid)}
        if objective["service"] not in known:
            why = next((f", {x['reason']}" for x in network.left_out if x["service"] == objective["service"]), "")
            raise RequestError(f"objectives[{i}].service", f"no service '{objective['service']}' in the network or in a candidate{why}")
    conditions = conditions_of(request.get("conditions", {}), plan)
    rain_from = "request" if "rain_mmh" in request.get("conditions", {}) else "site plan"
    if rain_from == "site plan":
        network.assume("the weather", f"the site plan's design rain, {conditions.rain_mmh:g} mm/h", "conditions.rain_mmh; 0 is dry")

    runs = _Runs(runner)
    built = [_build(network, c["changes"], f"candidates[{i}].changes", conditions) for i, c in enumerate(request["candidates"])]
    networks = [b for b in built if isinstance(b, Network)]
    timing = plan_timing(networks, conditions)          # the same for all: they are compared
    candidates = [_candidate(c, b, request, conditions, timing, runs) for c, b in zip(request["candidates"], built)]
    if runs.failed and not any(c["status"] == "simulated" for c in candidates):
        raise RuntimeError(runs.failed[0])
    shared = [asdict(a) for a in network.assumptions]
    for candidate in candidates:        # what only this candidate assumes
        candidate["assumptions"] = group_assumptions([a for a in candidate.get("assumptions", []) if asdict(a) not in shared])
    return {
        "request_id": request.get("request_id"),
        "insight": "simulated",
        "basis": {"twin_synced_at": network.synced_at, "topology_source": network.origin, "services_read_at": time.time(),
                  "engine": runs.engine, "runs": runs.count},
        "conditions": {"rain_mmh": conditions.rain_mmh, "rain_window_s": list(conditions.rain_window_s),
                       "sim_time_s": conditions.sim_time_s, "rain_from": rain_from},
        "simulation": simulation_told(timing, conditions, networks),
        "assumptions": group_assumptions(network.assumptions),
        "notes": network.notes,
        "services_not_simulated": network.left_out,
        "candidates": candidates,
        "ranking": _ranking(candidates),
    }


class _Runs:
    """Runs scenarios one after the other, and equal ones once."""

    def __init__(self, runner: Any):
        self.runner, self.count, self.engine = runner, 0, None
        self.failed: List[str] = []
        self._done: Dict[str, Any] = {}         # scenario -> its report, or why there is none

    def run(self, scenario: Scenario) -> Dict[str, Any]:
        if not scenario.segments:
            return {}                           # nothing to simulate: no traffic and no radio
        if scenario.text not in self._done:
            self.count += 1
            self._done[scenario.text] = self._run(scenario)
        done = self._done[scenario.text]
        if isinstance(done, Exception):
            raise done
        return done

    def _run(self, scenario: Scenario) -> Union[Dict[str, Any], Exception]:
        timing = scenario.timing
        try:
            report = self.runner.run(scenario.text, sim_time=timing.sim_time_s, telemetry_interval=timing.sample_s)
            refuse_errors(report)
        except Exception as exc:
            self.failed.append(str(exc))
            return exc
        self.engine = (report.get("execution") or {}).get("engine")
        return report


def refuse_errors(report: Dict[str, Any]) -> None:
    """
    NS-3 leaves out what it cannot read and goes on, and a recorded run may be the nearest one there is, with
    other rates. Such a run answers another question.
    """
    if report.get("errors"):
        raise RuntimeError("NS-3 did not take all of the scenario: " + "; ".join(report["errors"]))
    replay = (report.get("execution") or {}).get("replay") or {}
    if replay.get("exact") is False:
        others = [f"{f['name']} {f['recorded_mbps']:g} instead of {f['requested_mbps']:g} Mbps" for f in replay.get("flows") or []
                  if f["recorded_mbps"] != f["requested_mbps"]]
        raise RuntimeError("no recorded ns-3 run of this scenario (replay mode); the nearest one has " + (", ".join(others) or "another modulation floor"))


def _build(network: Network, changes: List[Dict[str, Any]], field: str, conditions: Conditions) -> Union[Network, CannotBuild]:
    """A copy of the network with the changes, or why there is none."""
    changed = copy.deepcopy(network)
    try:
        apply_changes(changed, changes, field)
    except CannotBuild as exc:
        return exc
    too_much = too_much_traffic(changed, conditions)
    return CannotBuild(field, too_much) if too_much else changed


def _candidate(candidate: Dict[str, Any], changed: Union[Network, CannotBuild], request: Dict[str, Any],
               conditions: Conditions, timing: Timing, runs: _Runs) -> Dict[str, Any]:
    answer: Dict[str, Any] = {"id": candidate["id"], "status": "simulated", "changes": candidate["changes"]}
    if isinstance(changed, CannotBuild):
        return {**answer, "status": "failed", "field": changed.field, "error": changed.message}
    scenario = write(changed, conditions, timing)
    try:
        report = runs.run(scenario)
    except Exception as exc:            # a time limit, no recorded run, NS-3 refusing a value
        logger.warning("candidate %s: %s", candidate["id"], exc)
        return {**answer, "status": "failed", "error": str(exc)}
    services = service_results(scenario, report)
    answer.update(services=services, links=link_results(scenario, report),
                  objectives=[_objective(o, changed, services) for o in request.get("objectives", [])],
                  run=run_told(scenario, report), assumptions=changed.assumptions)
    if request.get("with_scenario"):
        answer["scenario"] = scenario.text
    return answer


def simulation_told(timing: Timing, conditions: Conditions, networks: List[Network]) -> Dict[str, Any]:
    """How long was simulated, and why not longer."""
    told = {"sim_time_s": timing.sim_time_s, "traffic_s": round(timing.stop_s - timing.start_s, 4), "shortened": timing.shortened,
            "packet_budget": conditions.packet_budget}
    if timing.shortened:
        told["why"] = (f"{timing.planned_s:g} s of this traffic are more than {conditions.packet_budget} packets over links "
                       f"(TWIN_PACKET_BUDGET): {timing.sim_time_s:g} s are simulated"
                       + (", with the storm in the same part of them" if conditions.rain_mmh else ""))
        longest = max(n.params.get("buffer_ms", 0) for network in networks for n in network.nodes.values())
        if timing.most_buffer_ms < longest:
            told["why"] += f"; buffers hold {timing.most_buffer_ms:.1f} ms instead of {longest:g}, so a full link delays more than shown"
        if timing.storm_part < 1 and any(lk.is_radio for network in networks for lk in network.links.values()):
            told["why"] += (f"; the buffers of the radios are shortened like the storm, to {timing.storm_part:.0%}, so that it costs about the same share "
                            "of packets, and a full radio link delays more than shown")
    return told


def run_told(scenario: Scenario, report: Dict[str, Any]) -> Dict[str, Any]:
    """What one run cost."""
    timing = scenario.timing
    return {"packets_over_links": round(packets_per_s(scenario.network) * (timing.stop_s - timing.start_s)),
            "run_time_s": round((report.get("execution") or {}).get("wall_clock_ms", 0) / 1000, 1)}


def _objective(objective: Dict[str, Any], network: Network, services: List[Dict[str, Any]]) -> Dict[str, Any]:
    metric, op, target = objective["metric"], objective["op"], objective["value"]
    names = {s.tfs_name or s.name: {s.name, s.tfs_name, s.uuid} for s in network.services.values()}
    result = next((s for s in services if objective["service"] in names.get(s["service"], ())), None)
    value = result.get(metric) if result else None
    answer = {"service": objective["service"], "metric": metric, "op": op, "target": target, "value": value, "margin": None, "verdict": "missed"}
    if value is None:
        answer["why"] = "the service is down" if result else "the service is not there, or has no rate, in this candidate"
        return answer
    answer["margin"] = round(value - target if op in ("ge", "gt") else target - value, 4)
    slack = target * THROUGHPUT_TOLERANCE_PCT / 100 if metric == "throughput_mbps" and op == "ge" else 0.0
    if answer["margin"] + slack > 0 or (op in ("ge", "le") and answer["margin"] + slack == 0):
        answer["verdict"] = "met"
    return answer


def _ranking(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    The fewest objectives missed first, then the fewest services short of their rate, then no link offered
    more than it carries, the widest margin, the least loaded link, the fewest changes. Margins and loads count
    in whole percent: two runs of the same network differ by less.
    """
    ranked = []
    for candidate in (c for c in candidates if c["status"] == "simulated"):
        missed = [o for o in candidate["objectives"] if o["verdict"] == "missed"]
        margins = [100 * o["margin"] / o["target"] for o in candidate["objectives"] if o["margin"] is not None and o["target"]]
        short = [s["service"] for s in candidate["services"] if s["throughput_mbps"] < (1 - THROUGHPUT_TOLERANCE_PCT / 100) * s["rate_mbps"]]
        ranked.append({
            "id": candidate["id"],
            "objectives_missed": len(missed),
            "services_short": short,
            "links_overloaded": sorted({lk["link"] for lk in candidate["links"] if lk["overloaded"]}),
            "worst_margin_pct": round(min(margins), 2) + 0.0 if margins else None,        # + 0.0: no -0.0
            "highest_load_pct": max((lk["load_pct"] for lk in candidate["links"]), default=0.0),
            "changes": len(candidate["changes"]),
        })
    ranked.sort(key=lambda r: (r["objectives_missed"], len(r["services_short"]), len(r["links_overloaded"]),
                               -round(r["worst_margin_pct"] or 0.0), round(r["highest_load_pct"]), r["changes"]))
    return [{"rank": i, **entry} for i, entry in enumerate(ranked, start=1)]


def group_assumptions(assumptions: List[Assumption]) -> List[Dict[str, Any]]:
    """The same assumption about many parts is said once."""
    grouped: Dict[Tuple[str, str], List[str]] = {}
    for a in assumptions:
        about = grouped.setdefault((a.assumed, a.set), [])
        if a.about not in about:
            about.append(a.about)
    return [{"assumed": assumed, "about": about, "set": where} for (assumed, where), about in grouped.items()]


# ── how every part is simulated ──────────────────────────────────────────────

def _simulated_as(network: Network, link: Link) -> str:
    if link.is_radio:
        product, other = link.radio.get("product"), link.radio.get("product_b")
        if product:
            return f"radio link of {product} and {other}, as the NS-3 module knows them" if other else f"radio link of two {product}, as the NS-3 module knows it"
        return "radio link with the values in 'radio'"
    if link.head and network.is_splitter(link.other(getattr(link, link.head))):
        return "the wire that all ends behind the splitter share"
    return "shared wire to a splitter, and a wire from there to this end" if link.head else "wire"


def equipment_answer(twin: Any, plan: Optional[SitePlan] = None) -> Dict[str, Any]:
    """Every device, link and service of the present network: what it is, how it is simulated, and what that rests on."""
    network = network_now(twin, plan or SitePlan(read_site_plan()))
    return {
        "basis": {"twin_synced_at": network.synced_at, "topology_source": network.origin, "read_at": time.time()},
        "devices": [{"name": n.tfs_name or n.name, "kind": n.kind, "tfs_type": n.tfs_type, "drivers": n.drivers, "vendor": n.vendor,
                     "model": n.model, "profile": n.profile, **n.params, "from": n.origin} for n in network.nodes.values()],
        "links": [{"name": lk.name, "a": network.nodes[lk.a].tfs_name, "b": network.nodes[lk.b].tfs_name, "medium": lk.medium,
                   "simulated_as": _simulated_as(network, lk), "state": "up" if lk.up else "down", "profile": lk.profile, "length_m": lk.length_m,
                   **({"radio": lk.radio} if lk.is_radio else {"rate_mbps": lk.rate_ab_mbps, "rate_back_mbps": lk.rate_ba_mbps,
                                                               "delay_us": lk.delay_us, "loss_pct": lk.loss_pct}),
                   **({"shared": True, "grant_delay_us": lk.grant_delay_us} if lk.head else {}), "from": lk.origin}
                  for lk in network.links.values()],
        "services": [{"name": s.tfs_name or s.name, "type": s.kind, "state": s.state, "rate_mbps": s.rate_mbps, "dscp": s.dscp, "slos": s.slos,
                      "path": [network.nodes[n].tfs_name for n in s.path], "from": s.origin} for s in network.services.values()],
        "services_not_simulated": network.left_out,
        "assumptions": group_assumptions(network.assumptions),
        "notes": network.notes,
    }
