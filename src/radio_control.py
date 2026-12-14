"""
Configuring radios through TeraFlowSDN
======================================
Not part of the twin. The twin only reads TeraFlowSDN and simulates; changing equipment is the other
interface, TeraFlowSDN <-> devices, and the job of whoever orchestrates the domain. These functions
stay for the scripts that use them, and they send nothing unless TWIN_ALLOW_CONTROL=1 is set where
they run. This is the only file of the repository that writes to TeraFlowSDN's API.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger("RadioControl")


class ControlIsOff(RuntimeError):
    def __init__(self) -> None:
        super().__init__("the twin only reads TeraFlowSDN: configuring radios is off (TWIN_ALLOW_CONTROL is not 1)")


def allowed() -> bool:
    return os.getenv("TWIN_ALLOW_CONTROL", "").strip() == "1"


class RadioControl:
    """Configuration rules for the Ceragon driver of TeraFlowSDN, sent through a TfsApiClient's session."""

    def __init__(self, client: Any):
        self._client = client

    def set_radio_tuning(self, device_uuid: str, frequency_mhz: float = 64800.0, channel_id: int = 4,
                         tx_power_control: str = "auto", target_mcs: int = 8) -> bool:
        """Carrier frequency and channel of a radio."""
        return self._push_config_rule(device_uuid, "/radio/tuning", {
            "frequency_mhz": float(frequency_mhz), "channel_id": int(channel_id),
            "tx_power_control": str(tx_power_control), "target_mcs": int(target_mcs)})

    def set_acm_floor(self, device_uuid: str, min_mcs: int = 2, min_modulation: str = "QPSK",
                      atpc_boost_dbm: float = 3.0, sector_id: str = "rf-sector-1") -> bool:
        """The lowest modulation a radio may fall back to."""
        return self._push_config_rule(device_uuid, "/modulation/acm_floor", {
            "sector_id": str(sector_id), "min_modulation": str(min_modulation),
            "min_mcs": int(min_mcs), "atpc_boost_dbm": float(atpc_boost_dbm)})

    def set_slice_qos(self, device_uuid: str, slice_name: str, vlan_id: int = 200, bandwidth_mbps: int = 1000,
                      priority: int = 7, member_interfaces: Optional[List[str]] = None) -> bool:
        """A transport slice on a radio: a VLAN with a rate limit."""
        return self._push_config_rule(device_uuid, f"/slice/{slice_name}", {
            "slice_name": str(slice_name), "vlan_id": int(vlan_id), "bandwidth_mbps": int(bandwidth_mbps),
            "priority": int(priority), "member_interfaces": member_interfaces or ["eth1", "rf-sector-1"]})

    def _push_config_rule(self, device_uuid: str, resource_key: str, resource_value: Dict[str, Any]) -> bool:
        if not allowed():
            raise ControlIsOff()
        url = f"{self._client.rest_url}/tfs-api/device/{device_uuid}"
        body = {
            "device_id": {"device_uuid": {"uuid": device_uuid}},
            "device_config": {"config_rules": [{
                "action": "CONFIGACTION_SET",
                "custom": {"resource_key": resource_key, "resource_value": json.dumps(resource_value)}}]},
        }
        try:
            logger.info("Sending rule %s to device %s through TeraFlowSDN", resource_key, device_uuid)
            resp = self._client._session.put(url, json=body, timeout=self._client.timeout)
        except Exception as exc:
            logger.error("TeraFlowSDN did not take rule %s: %s", resource_key, exc)
            return False
        if resp.status_code not in (200, 204):
            logger.warning("TeraFlowSDN answered HTTP %s to rule %s: %s", resp.status_code, resource_key, resp.text[:150])
        return resp.status_code in (200, 204)


def all_taken(results: List[Dict[str, Any]]) -> bool:
    """Whether TeraFlowSDN took every action of apply_actions."""
    return bool(results) and all(r["tfs_2pc_result"] is True for r in results)


def apply_actions(client: Any, device_uuid: str, actions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The validated actions of validate-and-commit, one after the other, with TeraFlowSDN's answer to each."""
    control = RadioControl(client)
    results = []
    for action in actions:
        kind = action.get("type")
        if kind == "ACM_FLOOR_HARDENING":
            sent: Any = control.set_acm_floor(device_uuid, action.get("min_mcs", 2))
        elif kind == "CARRIER_FREQUENCY_RETUNE":
            sent = control.set_radio_tuning(device_uuid, 1000 * action.get("target_ghz", 64.8))
        elif kind in ("URLLC_SLICE_RESERVATION", "DYNAMIC_QOS_SLICING"):
            sent = control.set_slice_qos(device_uuid, action.get("slice_id", "slice-uran-6g"), action.get("vlan_id", 200),
                                         action.get("rate_mbps", 1000))
        else:
            sent = {"status": "NOT_SENT", "note": f"no rule of the Ceragon driver does {kind}"}
        results.append({"action": kind, "tfs_2pc_result": sent})
    return results
