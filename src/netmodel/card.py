"""
The twin as a module: what goes in, what comes out, how far to trust it
=======================================================================
For whoever composes it with other twins or lets an agent use it. GET /api/v1/twin/module.
"""
from __future__ import annotations

from typing import Any, Dict

from .changes import SHAPES
from .evaluate import METRICS, most_candidates
from .kinds import DRIVERS, KIND_OF_TYPE
from .model import KINDS, MEDIA
from .scenario import MOST_OVER_BUDGET, SHORTEST, SHORTEST_STORM_S, packet_budget


def module_card(engine: Dict[str, Any]) -> Dict[str, Any]:
    """engine   CeragonNs3TwinRunner.describe()"""
    return {
        "module": "transport-network-twin",
        "purpose": "Simulates the transport network a TeraFlowSDN controller holds, from any vendor, and answers what a change would do.",
        "reads_only": True,
        "inputs": {
            "topology": "TeraFlowSDN, over RFC 8345 or its own API, at the last sync",
            "equipment": "TeraFlowSDN's device types, drivers, inventory and link types, and the equipment files",
            "services": "TeraFlowSDN's services with their committed capacity and path, read at every request",
            "site_plan": "what the operator adds: lengths, rates, weather",
            "request": {"changes": sorted(SHAPES), "objectives": sorted(METRICS), "conditions": ["rain_mmh", "rain_window_s", "sim_time_s"]},
        },
        "outputs": {
            "per_service": ["throughput_mbps", "mean_delay_ms", "p99_delay_ms", "loss_pct", "path"],
            "per_link_and_direction": ["carried_mbps", "load_pct", "drops", "lowest_modulation and availability_pct of a radio"],
            "per_objective": ["value", "margin", "verdict"],
            "always": ["insight: simulated", "basis", "assumptions"],
        },
        "covers": {"device_types": len(KIND_OF_TYPE), "drivers": len(DRIVERS), "kinds": list(KINDS), "media": list(MEDIA)},
        "engine": {k: engine.get(k) for k in ("engine", "mode", "available") if k in engine},
        "run_time": {
            "grows_with": "packets times the links they cross, not with simulated seconds",
            "packet_budget": packet_budget(),
            "typical": "about 15 s per candidate at a budget of 2000000 on a server core; candidates run one after the other, equal ones once",
            "most_candidates": most_candidates(),
            "limit": f"traffic that would take more than {MOST_OVER_BUDGET} times the budget even in the shortest time is refused",
        },
        "time_scale": f"packet by packet over a few seconds, 8 planned; with more traffic than the budget down to {SHORTEST:.0%} of that, "
                      f"a storm over radio links not below {SHORTEST_STORM_S:g} s, and the answer says so. Not for minutes, days or mobility.",
        "accuracy": {
            "rests_on": [
                "propagation from lengths, sending time from rates, queues packet by packet",
                "radio links: ITU-R P.525, P.676, P.838 and P.530 with adaptive modulation",
                "equipment files: our radios from the catalogue, everything else generic until a partner's file says more",
            ],
            "not_simulated": [
                "background traffic TeraFlowSDN does not hold",
                "bursts: a service sends at its committed rate, in one direction, its packets at random moments",
                "traffic classes on cables and in routers", "rerouting by protocols: a service stays on its path, or takes the shortest one",
                "the electronics of a device beyond a forwarding time and a buffer",
            ],
            "compared_with_measurements": "no; every answer is marked as simulated",
        },
        "composes_with": {
            "before_it": "a twin of the radio access or of a service, for the rates it offers to transport",
            "after_it": "an orchestrator, planner or agent that weighs the candidates and applies one through TeraFlowSDN",
            "interfaces": ["POST /api/v1/twin/evaluate", "POST /api/v1/twin/preflight", "GET /api/v1/twin/equipment", "MCP tool evaluate_change"],
        },
    }
