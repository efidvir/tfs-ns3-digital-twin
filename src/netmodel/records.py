"""
TeraFlowSDN's own records
=========================
RFC 8345 names nodes and links, not what they are. TeraFlowSDN's own API (TFS-API) says the rest:
device types, drivers, inventory, rules, link types, and the path of a service. Read only.

Devices and links are asked for in one request each, and a device that is not in the list by its
name. A record is found by uuid and by name: links, services and connections name things by uuid.
Once a request got no answer at all, the same reader does not wait for another one.
"""
from __future__ import annotations

import json
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("NetModel")


class ControllerSilent(RuntimeError):
    """TeraFlowSDN's own API did not answer."""


class TfsRecords:
    """
    What the controller behind `client` says about its devices and links. When it does not answer,
    `problems` says so; with strict=True the caller gets ControllerSilent.
    """

    def __init__(self, client: Any, strict: bool = False):
        self._client, self._strict = client, strict
        self.problems: List[str] = []
        self.silent = False                     # it does not answer at all: a time limit, a connection that fails
        self._devices = self._index(self._list("list_devices"), "device_id", "device_uuid")
        self._links = self._index(self._list("list_links"), "link_id", "link_uuid")

    @staticmethod
    def _index(records: List[Dict[str, Any]], id_field: str, uuid_field: str) -> Dict[str, Dict[str, Any]]:
        found: Dict[str, Dict[str, Any]] = {}
        for record in records:
            for name in filter(None, (uuid_of(record, id_field, uuid_field), record.get("name"))):
                found.setdefault(str(name), record)
        return found

    def _list(self, method: str, strict: Optional[bool] = None) -> List[Dict[str, Any]]:
        if not hasattr(self._client, method):
            return []
        try:
            if self.silent:
                raise ControllerSilent("it did not answer the request before")
            return getattr(self._client, method)()
        except Exception as exc:
            if self._strict if strict is None else strict:
                raise ControllerSilent(f"TeraFlowSDN's API does not answer: {exc}") from exc
            self._note_silence(method, exc)
            return []

    def _note_silence(self, method: str, exc: Exception) -> None:
        self.silent = self.silent or getattr(exc, "response", None) is None        # an HTTP error is an answer too
        self.problems.append(f"TeraFlowSDN's API did not answer ({method}): {exc}")

    def device(self, *names: Any) -> Dict[str, Any]:
        for name in names:
            if str(name) in self._devices:
                return self._devices[str(name)]
        if self.silent:
            return {}
        record = self._client.get_device_details(str(names[0])) or {}
        self._devices[str(names[0])] = record
        return record

    @property
    def says_nothing(self) -> bool:
        """It was asked for the devices, and gave not one of them."""
        return bool(self.problems) and not any(self._devices.values())

    def link(self, *names: Any) -> Dict[str, Any]:
        return next((self._links[str(name)] for name in names if str(name) in self._links), {})

    def services(self, strict: Optional[bool] = None) -> List[Dict[str, Any]]:
        return self._list("list_services", strict)

    def path_hops(self, service: Dict[str, Any]) -> List[List[Tuple[str, str]]]:
        """The paths TeraFlowSDN holds for a service, each a list of (device uuid, port uuid)."""
        if self.silent:
            return []
        context = uuid_of(service.get("service_id") or {}, "context_id", "context_uuid") or "admin"
        ref = uuid_of(service, "service_id", "service_uuid") or str(service.get("name"))
        try:
            connections = self._client.list_connections(ref, context)
        except Exception as exc:        # a controller without the call: the path is then assumed, and said to be
            logger.info("connections of %s unavailable: %s", service.get("name"), exc)
            self._note_silence("list_connections", exc)
            return []
        return [[(device_of(hop), port_of(hop)) for hop in c.get("path_hops_endpoint_ids") or []] for c in connections]


# ── TeraFlowSDN's shapes ─────────────────────────────────────────────────────

def uuid_of(record: Dict[str, Any], id_field: str, uuid_field: str) -> str:
    return str(((record.get(id_field) or {}).get(uuid_field) or {}).get("uuid") or "")


def device_of(endpoint_id: Dict[str, Any]) -> str:
    return uuid_of(endpoint_id, "device_id", "device_uuid")


def port_of(endpoint_id: Dict[str, Any]) -> str:
    return str((endpoint_id.get("endpoint_uuid") or {}).get("uuid") or "")


def plain_value(value: Any) -> Any:
    """TeraFlowSDN writes many values as JSON in a string; an inventory attribute even when it is a text."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def rules_of(record: Dict[str, Any]) -> Dict[str, Any]:
    """A device's configuration rules, key to value."""
    rules = {}
    for rule in (record.get("device_config") or {}).get("config_rules") or []:
        custom = rule.get("custom") or {}
        rules[custom.get("resource_key")] = plain_value(custom.get("resource_value"))
    return rules


def chassis(record: Dict[str, Any]) -> Dict[str, Any]:
    """Vendor and model of the chassis in a device's inventory."""
    for component in record.get("components") or []:
        if "CHASSIS" in str(component.get("type", "")).upper():
            known = {k: plain_value(v) for k, v in (component.get("attributes") or {}).items()}
            return {"vendor": known.get("mfg-name"), "model": known.get("part-no") or known.get("description")}
    return {}


def position(port: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    gps = (port.get("endpoint_location") or {}).get("gps_position") or {}
    return (float(gps["latitude"]), float(gps["longitude"])) if {"latitude", "longitude"} <= set(gps) else None


def distance_m(p: Tuple[float, float], q: Tuple[float, float]) -> float:
    """Great-circle distance between two positions."""
    (lat1, lon1), (lat2, lon2) = [(math.radians(x), math.radians(y)) for x, y in (p, q)]
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000.0 * math.asin(math.sqrt(h))


def radio_settings(record: Dict[str, Any], port: Optional[str]) -> Dict[str, Any]:
    """What TeraFlowSDN holds of the radio behind a port: its RFC 8561 view, else the driver's own rule for the sector."""
    rules = rules_of(record)
    view = rules.get("/microwave-radio-link")
    interfaces = (view.get("ietf-interfaces:interfaces") or {}).get("interface") or [] if isinstance(view, dict) else []
    carrier = next(({k.split(":")[-1]: v for k, v in i.items()} for i in interfaces if i.get("name") == port), {})
    adaptive = (carrier.get("coding-modulation-mode") or {}).get("adaptive") or {}
    number = re.search(r"(\d+)$", port or "")
    sector = rules.get(f"/radio/sector[{number.group(1)}]") if number else None
    sector = sector if isinstance(sector, dict) else {}
    found = {
        "frequency_mhz": _mhz(carrier.get("tx-frequency")) or _number(sector.get("frequency_mhz")),
        "channel_mhz": _mhz(carrier.get("channel-separation")) or _number(sector.get("channel_bandwidth_mhz")),
        "tx_power_dbm": _number((carrier.get("rtpc") or {}).get("maximum-nominal-power")),
        "max_modulation": _modulation(adaptive.get("selected-max-acm")),
        "min_modulation": _modulation(adaptive.get("selected-min-acm")),
    }
    return {k: v for k, v in found.items() if v is not None}


def _number(value: Any) -> Any:
    """YANG's decimals are texts in JSON (RFC 7951)."""
    try:
        return float(value) if isinstance(value, str) else value
    except ValueError:
        return value


def _mhz(khz: Any) -> Optional[float]:
    return float(khz) / 1000.0 if khz else None


def _modulation(identity: Any) -> Optional[str]:
    """ietf-microwave-types:qam-256 -> 256QAM"""
    text = str(identity or "").split(":")[-1].lower()
    qam = re.search(r"qam-(\d+)", text)
    return f"{qam.group(1)}QAM" if qam else next((m.upper() for m in ("qpsk", "bpsk") if m in text), None)
