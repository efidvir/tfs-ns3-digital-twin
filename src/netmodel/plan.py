"""
The site plan: what the operator knows and TeraFlowSDN does not hold
====================================================================
TWIN_SITE_PLAN names the file (JSON), a request can override it, and every key is optional:

  {"design_rain_mmh": 60, "rain_window_s": [2, 6], "sim_time_s": 8,
   "hop_distance_m": 250, "wire_rate_gbps": 10, "optical_rate_gbps": 400,
   "nodes": {"<device>": {"kind", "vendor", "model", "profile", "forwarding_us", "buffer_ms"}},
   "links": {"<link, or a|b>": {"length_m" or "distance_m", "medium", "rate_mbps", "rate_back_mbps",
                                "delay_us", "loss_pct", "state": "up" or "down",
                                "vendor", "model", "profile", "radio": {"frequency_mhz", ...}}},
   "services": {"<service>": {"dscp"}}}

rate_mbps runs from the first end named to the second, rate_back_mbps the other way. TeraFlowSDN holds
a cable as two links, one per direction: an entry under the name of either is about the whole cable.
Other keys are for other readers of the same file (CER-Intent has some) and are left alone.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .equipment import radio_values
from .model import KINDS, MEDIA

DEFAULTS: Dict[str, Any] = {
    "design_rain_mmh": 60.0,
    "rain_window_s": [2.0, 6.0],
    "sim_time_s": 8.0,
    "hop_distance_m": 250.0,
    "host_offset_m": 10.0,
    "wire_rate_gbps": 10,
    "optical_rate_gbps": 400,           # a line between optical devices: many waves, so no bottleneck of its own
    "links": {},
}
NUMBERS = ("length_m", "distance_m", "rate_mbps", "rate_back_mbps", "delay_us", "loss_pct", "forwarding_us", "buffer_ms")
WORDS = {"medium": MEDIA, "kind": KINDS, "state": ("up", "down")}
LINK_KEYS = ("medium", "length_m", "rate_mbps", "rate_back_mbps", "delay_us", "loss_pct", "state", "vendor", "model",
             "profile", "radio")
KEYS = {"nodes": ("kind", "vendor", "model", "profile", "forwarding_us", "buffer_ms"), "links": (*LINK_KEYS, "distance_m"),
        "services": ("dscp",)}
OF_OTHER_READERS = ("r001_mmh", "freq_ghz", "polarisation", "clear_sky_snr_db", "acm_margin_db")        # what CER-Intent says of a hop


def read_site_plan(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The plan as written: the file's keys, then the request's. No defaults."""
    plan: Dict[str, Any] = {}
    path = os.getenv("TWIN_SITE_PLAN")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            plan.update(json.load(f))
    plan.update({k: v for k, v in (overrides or {}).items() if v is not None})
    return plan


def new_rates(now: Tuple[float, float], there: Optional[float], back: Optional[float]) -> Tuple[float, float]:
    """
    The rates of a link, (there, back), once somebody has set them. A direction nobody names keeps its rate;
    only a link that was as fast both ways stays that when the rate there is all that is said.
    """
    if back is None and now[0] == now[1]:
        back = there
    return (now[0] if there is None else there, now[1] if back is None else back)


class SitePlan:
    """Looks things up in a plan, by any name they have, and remembers what it was asked for."""

    def __init__(self, written: Optional[Dict[str, Any]] = None):
        self.written = written or {}
        self.unknown: List[str] = []            # keys of entries that were looked up and that nobody reads
        self._asked: Set[Tuple[str, str]] = set()

    def value(self, key: str) -> Any:
        return self.written.get(key, DEFAULTS.get(key))

    def positive(self, key: str) -> float:
        try:
            value = float(self.value(key))
        except (TypeError, ValueError):
            value = 0.0
        if not value > 0:
            raise ValueError(f"site plan {key} must be a number above 0, not {self.value(key)!r}")
        return value

    def node(self, names: Sequence[str]) -> Dict[str, Any]:
        return self._first("nodes", names)

    def service(self, names: Sequence[str]) -> Dict[str, Any]:
        return self._first("services", names)

    def link(self, names: Sequence[str], back_names: Sequence[str], a_names: Sequence[str], b_names: Sequence[str]) -> Tuple[Dict[str, Any], bool]:
        """
        (what the plan says about a link, whether it says it from the second end to the first).
        back_names   of TeraFlowSDN's link for the way back
        """
        links = self._part("links")
        ways = [(names, False), (back_names, True), ([f"{a}|{b}" for a in a_names for b in b_names], False),
                ([f"{b}|{a}" for a in a_names for b in b_names], True)]
        for keys, from_b in ways:
            for key in keys:
                if key in links:
                    said = self._entry("links", key)
                    if "distance_m" in said:
                        said.setdefault("length_m", said["distance_m"])
                    return said, from_b
        return {}, False

    def unmatched(self, *parts: str) -> List[str]:
        """Entries that fit nothing: a typing error, or a part TeraFlowSDN does not hold."""
        return [f'{part}."{name}"' for part in parts for name in self._part(part) if (part, name) not in self._asked]

    def more_than_distances(self) -> bool:
        """Whether the plan has more than the distances of links, which is all the first plans had."""
        return bool(self._part("nodes") or self._part("services")
                    or any(set(LINK_KEYS) & set(entry or {}) for entry in self._part("links").values()))

    def _part(self, part: str) -> Dict[str, Any]:
        entries = self.written.get(part) or {}
        if not isinstance(entries, dict):
            raise ValueError(f"site plan {part} must be an object with an entry per name")
        return entries

    def _first(self, part: str, names: Sequence[str]) -> Dict[str, Any]:
        return next((self._entry(part, name) for name in names if name in self._part(part)), {})

    def _entry(self, part: str, name: str) -> Dict[str, Any]:
        entry, where = self._part(part)[name] or {}, f'site plan {part}."{name}"'
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object, not {entry!r}")
        if (part, name) not in self._asked:
            self._asked.add((part, name))
            self.unknown += [f"{where}.{key} is not known to the twin" for key in entry
                             if key not in (*KEYS[part], *OF_OTHER_READERS) and not key.startswith("_")]
        for key, value in entry.items():
            if key in NUMBERS and (isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0):
                raise ValueError(f"{where}.{key} must be a number, not {value!r}")
            if key.startswith("rate") and value == 0:
                raise ValueError(f'{where}.{key} is 0: a link that carries nothing is "state": "down"')
            if key == "loss_pct" and value > 100:
                raise ValueError(f"{where}.{key} must be a number from 0 to 100, not {value!r}")
            if key in WORDS and value not in WORDS[key]:
                raise ValueError(f"{where}.{key} must be one of {', '.join(WORDS[key])}, not {value!r}")
            if key == "dscp" and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 63):
                raise ValueError(f"{where}.{key} must be a whole number from 0 to 63, not {value!r}")
        return {**entry, **({"radio": radio_values(entry["radio"], f"{where}.radio.")} if entry.get("radio") else {})}
