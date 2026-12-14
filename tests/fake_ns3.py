"""
A stand-in for the NS-3 runner: the same report for a scenario, from arithmetic
===============================================================================
Reads the .twin text as the NS-3 module does (links numbered, routes by step) and fills a report of
the same shape: delays add up along a route, and a link offered more than it carries passes a share
of it. Good enough to test what the twin makes of a report; the physics is NS-3's.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

ON_THE_WIRE = 1430 / 1400
UNITS = {"Mbps": 1.0, "Gbps": 1000.0}


def _rate(text: str) -> float:
    number, unit = re.fullmatch(r"([\d.]+)(Mbps|Gbps)", text).groups()
    return float(number) * UNITS[unit]


class FakeNs3:
    def __init__(self, radio_mbps: float = 5000.0, refuse: Optional[str] = None):
        """refuse   a word: scenarios that contain it fail, as a run that takes too long"""
        self.radio_mbps, self.refuse = radio_mbps, refuse
        self.drained = 1.0              # more arrives through a full link than it carried while the traffic ran
        self.texts: List[str] = []
        self.times: List[Tuple[float, float]] = []

    def describe(self) -> Dict[str, Any]:
        return {"engine": "fake ns-3", "mode": "fake"}

    def run(self, text: str, sim_time: float = 8.0, telemetry_interval: float = 0.1) -> Dict[str, Any]:
        self.texts.append(text)
        self.times.append((sim_time, telemetry_interval))
        if self.refuse and self.refuse in text:
            raise RuntimeError("the run took too long")
        statements = [line.split("#")[0].split() for line in text.splitlines()]
        links = self._links([s for s in statements if s and s[0] in ("link", "wire")])
        flows = {s[1]: s for s in statements if s and s[0] == "flow"}
        routes = {s[1]: self._keys(s[2:]) for s in statements if s and s[0] == "route"}
        errors = [f"route {name}: no link {key}" for name, keys in routes.items() for key in keys if key not in links]
        if errors:
            return {"errors": errors, "flows": [], "links": [], "wires": [], "timeline": []}
        offered = {key: sum(_rate(flows[name][4]) * ON_THE_WIRE for name, keys in routes.items() if key in keys) for key in links}
        share = {key: min(1.0, links[key]["rate"] / offered[key]) if offered[key] else 1.0 for key in links}
        return {"flows": [self._flow(s, routes[name], links, share) for name, s in flows.items()],
                "wires": [self._load(key, link, offered, share) for key, link in links.items() if not link["radio"]],
                "links": [{**self._load(key, link, offered, share), "min_capacity_mbps": link["rate"], "avg_capacity_mbps": link["rate"],
                           "max_capacity_mbps": link["rate"], "availability": 1.0, "state": {"carriers": [{"modulation": "MCS8"}]}}
                          for key, link in links.items() if link["radio"]],
                "timeline": [], "errors": [], "execution": {"engine": "fake ns-3", "wall_clock_ms": 1000.0}}

    def _links(self, statements: List[List[str]]) -> Dict[str, Dict[str, Any]]:
        """Every direction by the name NS-3's report gives it; radio links are numbered before wires."""
        count: Dict[frozenset, int] = {}
        found = {}
        for kind in ("link", "wire"):
            for s in (s for s in statements if s[0] == kind):
                a, b, options = s[1], s[2], dict(x.split("=", 1) for x in s[3:])
                number = count[frozenset((a, b))] = count.get(frozenset((a, b)), 0) + 1
                suffix = f":{number}" if number > 1 else ""
                for x, y, rate in ((a, b, options.get("rate")), (b, a, options.get("rateback", options.get("rate")))):
                    found[f"{x}->{y}{suffix}"] = {
                        "radio": kind == "link", "rate": self.radio_mbps if kind == "link" else _rate(rate),
                        "us": float(options["distance"]) * 0.00334 if kind == "link" else float(options["delay"][:-2])}
        return found

    @staticmethod
    def _keys(steps: List[str]) -> List[str]:
        return [f"{a.split(':')[0]}->{b}" for a, b in zip(steps, steps[1:])]

    def _flow(self, s: List[str], keys: List[str], links: Dict[str, Dict[str, Any]], share: Dict[str, float]) -> Dict[str, Any]:
        options = dict(x.split("=", 1) for x in s[5:])
        sent = round(_rate(s[4]) * 1e6 / 11200 * (float(options["stop"]) - float(options["start"])))
        through = min(share[k] for k in keys)
        arrived = round(sent * (min(1.0, through * self.drained) if through < 1 else 1))
        delay = sum(links[k]["us"] for k in keys) / 1000 + (20.0 if arrived < sent else 0.0)
        return {"name": s[1], "tx_packets": sent, "rx_packets": arrived, "mean_delay_ms": round(delay, 4), "p99_delay_ms": round(delay * 1.1, 4)}

    @staticmethod
    def _load(key: str, link: Dict[str, Any], offered: Dict[str, float], share: Dict[str, float]) -> Dict[str, Any]:
        carried = offered[key] * share[key]
        return {"link": key, "rate_mbps": link["rate"], "carried_mbps": carried, "utilisation_pct": 100 * carried / link["rate"], "drops": 0}
