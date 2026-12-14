"""
What TeraFlowSDN calls things, and what they are
================================================
Every device type (src/common/DeviceTypes.py), driver and link type (proto/context.proto) of
TeraFlowSDN, as a kind of equipment or a medium. A type that is not here is not dropped: the
device becomes "other" and the answer says so.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

DEVICE_TYPES: Dict[str, str] = {
    "site": "network emu-client emu-computer emu-datacenter emu-virtual-machine oran-du oran-cu oran-cn "
            "client datacenter morpheus",
    "router": "emu-packet-router packet-router packet-pop",
    "switch": "emu-p4-switch p4-switch emu-packet-switch packet-switch smartnic",
    "radio": "emu-microwave-radio-system microwave-radio-system emu-packet-radio-router packet-radio-router "
             "ceragon-wireless",
    "optical": "emu-open-line-system open-line-system emu-optical-roadm optical-roadm emu-optical-openroadm openroadm "
               "emu-optical-transponder optical-transponder emu-optical-splitter optical-fgotn "
               "emu-xr-constellation xr-constellation dscm qkd-node",
    "olt": "optical-olt",
    "ont": "optical-ont",
    "firewall": "emu-packet-firewall packet-firewall",
    "controller": "emu-ip-sdn-controller ip-sdn-controller nce openflow-ryu-controller teraflowsdn ietf-slice",
}
KIND_OF_TYPE = {tfs_type: kind for kind, types in DEVICE_TYPES.items() for tfs_type in types.split()}

# In the order of TeraFlowSDN's enum: its answers name drivers, exported descriptors number them.
# The kind counts only when the device type says nothing. UNDEFINED is the emulated driver, for any device.
DRIVERS: List[Tuple[str, str]] = [
    ("DEVICEDRIVER_UNDEFINED", "other"),
    ("DEVICEDRIVER_OPENCONFIG", "router"),
    ("DEVICEDRIVER_TRANSPORT_API", "optical"),
    ("DEVICEDRIVER_P4", "switch"),
    ("DEVICEDRIVER_IETF_NETWORK_TOPOLOGY", "radio"),
    ("DEVICEDRIVER_ONF_TR_532", "radio"),
    ("DEVICEDRIVER_XR", "optical"),
    ("DEVICEDRIVER_IETF_L2VPN", "controller"),
    ("DEVICEDRIVER_GNMI_OPENCONFIG", "router"),
    ("DEVICEDRIVER_OPTICAL_TFS", "optical"),
    ("DEVICEDRIVER_IETF_ACTN", "optical"),
    ("DEVICEDRIVER_OC", "optical"),
    ("DEVICEDRIVER_QKD", "optical"),
    ("DEVICEDRIVER_IETF_L3VPN", "controller"),
    ("DEVICEDRIVER_IETF_SLICE", "controller"),
    ("DEVICEDRIVER_NCE", "controller"),
    ("DEVICEDRIVER_SMARTNIC", "switch"),
    ("DEVICEDRIVER_MORPHEUS", "site"),
    ("DEVICEDRIVER_RYU", "controller"),
    ("DEVICEDRIVER_GNMI_NOKIA_SRLINUX", "router"),
    ("DEVICEDRIVER_OPENROADM", "optical"),
    ("DEVICEDRIVER_RESTCONF_OPENCONFIG", "firewall"),
    ("DEVICEDRIVER_CERAGON", "radio"),
]
KIND_OF_DRIVER = dict(DRIVERS)
CERAGON_DRIVER = "DEVICEDRIVER_CERAGON"

LINK_TYPES = ["LINKTYPE_UNKNOWN", "LINKTYPE_COPPER", "LINKTYPE_FIBER", "LINKTYPE_RADIO", "LINKTYPE_VIRTUAL",
              "LINKTYPE_MANAGEMENT", "LINKTYPE_REMOTE"]
MEDIUM_OF_LINK_TYPE = {"LINKTYPE_COPPER": "copper", "LINKTYPE_FIBER": "fibre", "LINKTYPE_RADIO": "microwave",
                       "LINKTYPE_VIRTUAL": "virtual"}
MANAGEMENT_LINK = "LINKTYPE_MANAGEMENT"

# In the order of TeraFlowSDN's enum. A service that is being updated or misses its SLA carries traffic too.
SERVICE_STATES = ["SERVICESTATUS_UNDEFINED", "SERVICESTATUS_PLANNED", "SERVICESTATUS_ACTIVE", "SERVICESTATUS_UPDATING",
                  "SERVICESTATUS_PENDING_REMOVAL", "SERVICESTATUS_SLA_VIOLATED"]
CARRYING = ("SERVICESTATUS_ACTIVE", "SERVICESTATUS_UPDATING", "SERVICESTATUS_SLA_VIOLATED")

BAND_MEDIUM = {"MW": "microwave", "E": "millimetre-wave", "V": "millimetre-wave"}
RADIO_PORT_PREFIX = "rf-sector-"        # how the Ceragon driver names a radio's sectors

# What an end point type says about its cable. The first that fits decides: the more telling come first.
_PORT_MEDIA = [
    (re.compile(r"sat"), "satellite"),
    (re.compile(r"radio|microwave|mmwave|wireless"), "microwave"),
    (re.compile(r"\b(xg?s?-?|[gex])?pon\b"), "pon"),
    (re.compile(r"coax|docsis|catv|cable-?modem"), "coax"),
    (re.compile(r"optical|fib(er|re)|base-?[slez]r"), "fibre"),
    (re.compile(r"copper|base-?(t|cr)|rj-?45"), "copper"),
    (re.compile(r"tunnel|virtual"), "virtual"),
]
_PORT_SPEED = re.compile(r"\b(\d+)(g|m)?(?:base|b?e?\b)")


def _enum_name(value: Any, names: List[str]) -> str:
    """The enum's name, whether TeraFlowSDN wrote the name or the number."""
    if isinstance(value, int) and 0 <= value < len(names):
        return names[value]
    return str(value) if value else names[0]


def driver_name(value: Any) -> str:
    return _enum_name(value, [name for name, _ in DRIVERS])


def link_type_name(value: Any) -> str:
    return _enum_name(value, LINK_TYPES)


def service_state(value: Any) -> str:
    return _enum_name(value, SERVICE_STATES)


def kind_of(tfs_type: Optional[str], drivers: List[str]) -> Optional[str]:
    """The kind by the device type, else by the drivers; None when neither says."""
    kind = KIND_OF_TYPE.get(str(tfs_type or "").lower())
    if kind:
        return kind
    kinds = [KIND_OF_DRIVER.get(d, "other") for d in drivers]
    return next((k for k in kinds if k != "other"), None)


def is_radio_port(name: Any) -> bool:
    return str(name or "").lower().startswith(RADIO_PORT_PREFIX)


def port_medium(port_type: Any) -> Optional[str]:
    text = str(port_type or "").lower()
    return next((medium for pattern, medium in _PORT_MEDIA if pattern.search(text)), None)


def medium_of_ports(port_types: List[Any]) -> Optional[str]:
    """What the ports at both ends say. They may differ, a radio port on a copper one: the more telling counts."""
    said = [port_medium(t) for t in port_types]
    return next((medium for _, medium in _PORT_MEDIA if medium in said), None)


def is_ethernet(port_type: Any) -> bool:
    return "ethernet" in str(port_type or "").lower()


def port_band(port_type: Any) -> Optional[str]:
    """MW, E or V, when a radio port's type names its band ("radio-v-band")."""
    text = str(port_type or "").lower()
    if port_medium(text) != "microwave":
        return None
    return next((band for word, band in (("v-band", "V"), ("e-band", "E"), ("mw", "MW"), ("microwave", "MW"))
                 if word in text), None)


def port_speed_mbps(port_type: Any) -> Optional[float]:
    """What a port type says about its rate: "ethernet-10g" and "10GBASE-LR" are 10000, "1000BASE-T" is 1000."""
    found = _PORT_SPEED.search(str(port_type or "").lower())
    if not found or not (found.group(2) or "base" in found.group(0)):
        return None
    return float(found.group(1)) * (1000.0 if found.group(2) == "g" else 1.0)


def band_of_frequency(mhz: float) -> str:
    """The one of the three it is in, or nearest to: a radio above 86 GHz is as wide as one of the E-band."""
    return "V" if 57000 <= mhz < 71000 else ("E" if mhz >= 71000 else "MW")


def medium_by_kinds(a_kind: str, a_type: Optional[str], b_kind: str, b_type: Optional[str]) -> Optional[str]:
    """What joins two devices, when nothing but the devices is known."""
    kinds = {a_kind, b_kind}
    splitter = any("splitter" in str(t) for t in (a_type, b_type))
    if kinds == {"olt", "ont"} or (splitter and kinds & {"olt", "ont"}):
        return "pon"
    if kinds == {"radio"}:
        return "microwave"
    if kinds == {"optical"}:
        return "fibre"
    return None
