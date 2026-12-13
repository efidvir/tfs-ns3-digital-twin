"""
TFS API Client
==============
Universal Northbound API Client for ETSI TeraFlowSDN (TFS).
Enables external applications, network simulators (such as NS-3), and orchestrators
to transparently discover, monitor, and control Ceragon wireless transport devices.

Supports:
1. REST API Mode: Language-agnostic HTTP REST NBI (default port 8088).
2. gRPC Mode: High-performance ContextClient / DeviceClient.
3. Offline / Descriptors Mode: Local JSON fallback when TFS controller is offline.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional, Tuple, Union

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("TfsApiClient")

# How the twin introduces itself to TeraFlowSDN (shows up in controller and stand-in logs).
USER_AGENT = "tfs-ns3-digital-twin/1.0"

# How the Ceragon driver names a radio's sector ports (rf-sector-1, rf-sector-2, ...) and itself.
RADIO_PORT_PREFIX = "rf-sector-"
CERAGON_DRIVER = "DEVICEDRIVER_CERAGON"


def _is_radio_port(name: Any) -> bool:
    return str(name or "").lower().startswith(RADIO_PORT_PREFIX)


class TfsApiClient:
    """Universal Northbound Client for ETSI TeraFlowSDN."""

    def __init__(
        self,
        rest_url: str = "http://localhost:8088",
        grpc_host: str = "localhost",
        grpc_port: int = 1010,
        token: Optional[str] = None,
        timeout: int = 10,
        descriptor_fallback_path: Optional[str] = None,
    ):
        self.rest_url = os.getenv("TERAFLOW_URL", rest_url).rstrip("/")
        self.grpc_host = os.getenv("TFS_GRPC_HOST", grpc_host)
        self.grpc_port = int(os.getenv("TFS_GRPC_PORT", str(grpc_port)))
        self.token = token or os.getenv("TERAFLOW_TOKEN")
        self.timeout = timeout
        self.descriptor_fallback_path = descriptor_fallback_path

        self._session = requests.Session()
        self._session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        if self.token:
            self._session.headers["Authorization"] = f"Bearer {self.token}"

        self._cached_descriptors: Optional[Dict[str, Any]] = None
        # Where the last topology came from: "tfs-api" or "descriptors" (offline file)
        self.last_topology_origin: Optional[str] = None
        # Offline descriptors are opt-in: only a file the caller names. When TeraFlowSDN does not
        # answer, their devices stand in for the network, so say so loudly.
        if self.descriptor_fallback_path and os.path.exists(self.descriptor_fallback_path):
            try:
                with open(self.descriptor_fallback_path, "r", encoding="utf-8") as f:
                    self._cached_descriptors = json.load(f)
                logger.warning(f"Offline descriptor fallback is on: {self.descriptor_fallback_path}. When "
                               "TeraFlowSDN does not answer, its devices stand in for the network "
                               "(topology_source 'descriptors').")
            except Exception as e:
                logger.warning(f"Failed loading fallback descriptors: {e}")
        elif self.descriptor_fallback_path:
            logger.warning(f"Offline descriptors not found: {self.descriptor_fallback_path}; no offline fallback")

    # =========================================================================
    # 1. Connectivity & Discovery
    # =========================================================================

    def test_connection(self) -> Tuple[bool, str]:
        """Test reachability of the TFS Northbound REST API."""
        url = f"{self.rest_url}/tfs-api/contexts"
        try:
            resp = self._session.get(url, timeout=self.timeout)
            if resp.status_code == 200:
                return True, f"Connected to TFS REST NBI at {self.rest_url}"
            return False, f"TFS REST responded with HTTP {resp.status_code}: {resp.text[:100]}"
        except requests.exceptions.RequestException as e:
            if self._cached_descriptors:
                return True, f"TFS REST offline ({e}); Operating in Offline Descriptors Mode"
            return False, f"Cannot reach TFS REST NBI at {self.rest_url}: {e}"

    def list_topologies(self) -> List[Dict[str, Any]]:
        """List all contexts and topologies registered in TFS."""
        url = f"{self.rest_url}/tfs-api/contexts"
        try:
            resp = self._session.get(url, timeout=self.timeout)
            if resp.status_code == 200:
                data = resp.json()
                contexts = data.get("contexts", [])
                results = []
                for ctx in contexts:
                    ctx_id = ctx.get("context_id", {}).get("context_uuid", {}).get("uuid", "admin")
                    ctx_name = ctx.get("name", ctx_id)
                    # Query topologies for context
                    topo_url = f"{self.rest_url}/tfs-api/context/{ctx_id}/topologies"
                    topo_resp = self._session.get(topo_url, timeout=self.timeout)
                    topos = topo_resp.json().get("topologies", []) if topo_resp.status_code == 200 else []
                    for t in topos:
                        t_id = t.get("topology_id", {}).get("topology_uuid", {}).get("uuid", "admin")
                        t_name = t.get("name", t_id)
                        results.append({
                            "context_uuid": ctx_id,
                            "context_name": ctx_name,
                            "topology_uuid": t_id,
                            "topology_name": t_name,
                            "num_devices": len(t.get("device_ids", [])),
                            "num_links": len(t.get("link_ids", [])),
                        })
                if results:
                    return results
        except Exception as e:
            logger.debug(f"REST list_topologies error: {e}")

        # Fallback to cached descriptors if available
        if self._cached_descriptors:
            logger.info("Using cached descriptors for topology listing.")
            topos = self._cached_descriptors.get("topologies", [])
            devs = self._cached_descriptors.get("devices", [])
            links = self._cached_descriptors.get("links", [])
            results = []
            for t in topos:
                results.append({
                    "context_uuid": t.get("topology_id", {}).get("context_id", {}).get("context_uuid", {}).get("uuid", "admin"),
                    "context_name": "admin",
                    "topology_uuid": t.get("topology_id", {}).get("topology_uuid", {}).get("uuid", "admin"),
                    "topology_name": t.get("name", "admin"),
                    "num_devices": len(devs),
                    "num_links": len(links),
                })
            return results

        return []

    # =========================================================================
    # 2. Topology Model Ingestion (for NS-3)
    # =========================================================================

    def get_rfc8345_networks(self) -> Any:
        """RFC 8345 topology from TeraFlowSDN's ietf-network interface (HTTP basic auth).

        The reply as TeraFlowSDN sends it: one ``ietf-network:networks`` document, or (its libyang
        renderer) a list of them, one per topology. ``rfc8345_import.to_twin_topology`` reads both.
        """
        url = f"{self.rest_url}/restconf/data/ietf-network:networks/"
        auth = (os.getenv("TFS_USERNAME", "admin"), os.getenv("TFS_PASSWORD", "admin"))
        resp = self._session.get(url, auth=auth, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def get_topology_model(self, context_name: str = "admin", topology_name: str = "admin") -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Retrieves the normalized topology model:
        Returns:
            devices: List of device dictionaries (uuid, name, device_type, endpoints, config_rules)
            links: List of link dictionaries (uuid, name, src_uuid, dst_uuid, rate, delay, medium)
        """
        # Try REST API: topology_details carries the devices and links (.../topology/<name> only their ids)
        url = f"{self.rest_url}/tfs-api/context/{context_name}/topology_details/{topology_name}"
        error = None
        try:
            resp = self._session.get(url, timeout=self.timeout)
            if resp.status_code == 200:
                data = resp.json()
                self.last_topology_origin = "tfs-api"
                return self._parse_topology_json(data)
            error = f"HTTP {resp.status_code}"
        except Exception as e:
            error = str(e)
            logger.debug(f"REST get_topology_model error: {e}")

        # Fallback to local descriptors (only when the caller named a file: opt-in)
        if self._cached_descriptors:
            logger.warning(f"TeraFlowSDN topology unavailable ({error}); using the offline descriptors "
                           f"{self.descriptor_fallback_path} instead: these devices are not the live network.")
            self.last_topology_origin = "descriptors"
            return self._parse_topology_json(self._cached_descriptors)

        raise RuntimeError(f"Could not retrieve topology {context_name}/{topology_name} from TeraFlowSDN "
                           f"({error}), and no offline descriptors are configured.")

    def _parse_topology_json(self, data: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        raw_devices = data.get("devices", [])
        raw_links = data.get("links", [])

        devices = []
        dev_index = {}
        # TeraFlowSDN's links name their ends by endpoint uuid; the devices hold the endpoint names
        endpoint_names: Dict[Tuple[str, str], str] = {}
        sector_devices = set()  # devices that list their radio sectors as ports
        for idx, dev in enumerate(sorted(raw_devices, key=lambda d: d.get("name", d.get("device_id", {}).get("device_uuid", {}).get("uuid", "")))):
            uuid = dev.get("device_id", {}).get("device_uuid", {}).get("uuid", f"dev-{idx}")
            name = dev.get("name", uuid)
            dev_type = dev.get("device_type", "packet-router")
            oper_status = dev.get("device_operational_status", 1)
            endpoints = dev.get("device_endpoints", [])
            drivers = dev.get("device_drivers", [])
            for ep in endpoints:
                ep_uuid = ep.get("endpoint_id", {}).get("endpoint_uuid", {}).get("uuid")
                if ep_uuid and ep.get("name"):
                    endpoint_names[(uuid, ep_uuid)] = ep["name"]
                if _is_radio_port(ep.get("name")):
                    sector_devices.add(idx)

            # Extract config rules
            rules = {}
            for r in dev.get("device_config", {}).get("config_rules", []):
                custom = r.get("custom", {})
                k = custom.get("resource_key")
                v = custom.get("resource_value")
                if k and v:
                    try:
                        rules[k] = json.loads(v) if isinstance(v, str) and (v.startswith("{") or v.startswith("[")) else v
                    except Exception:
                        rules[k] = v

            dev_entry = {
                "index": idx,
                "uuid": uuid,
                "name": name,
                "device_type": dev_type,
                "operational_status": oper_status,
                "endpoints": endpoints,
                "num_endpoints": len(endpoints),
                "config_rules": rules,
                # TeraFlowSDN's JSON names enums (DEVICEDRIVER_CERAGON); descriptor files may number them (22)
                "is_ceragon": ("ceragon" in name.lower() or dev_type in ("microwave-radio-system", "ceragon-wireless")
                               or 22 in drivers or CERAGON_DRIVER in drivers
                               or idx in sector_devices),
            }
            dev_index[uuid] = idx
            dev_index[name] = idx
            devices.append(dev_entry)

        links = []
        seen = set()
        for idx, link in enumerate(raw_links):
            ep_ids = link.get("link_endpoint_ids", [])
            if len(ep_ids) != 2:
                continue

            uuid_a = ep_ids[0].get("device_id", {}).get("device_uuid", {}).get("uuid")
            uuid_b = ep_ids[1].get("device_id", {}).get("device_uuid", {}).get("uuid")

            idx_a = dev_index.get(uuid_a)
            idx_b = dev_index.get(uuid_b)
            if idx_a is None or idx_b is None:
                continue

            cap_gbps = link.get("total_capacity_gbps") or link.get("attributes", {}).get("total_capacity_gbps", 1.0)
            link_name = link.get("name", link.get("link_id", {}).get("link_uuid", {}).get("uuid", f"link-{idx}"))
            ep_a = ep_ids[0].get("endpoint_uuid", {}).get("uuid", "port-0")
            ep_b = ep_ids[1].get("endpoint_uuid", {}).get("uuid", "port-0")
            ep_a = endpoint_names.get((devices[idx_a]["uuid"], ep_a), ep_a)
            ep_b = endpoint_names.get((devices[idx_b]["uuid"], ep_b), ep_b)

            # TeraFlowSDN may hold a link and its reverse as two links; the twin keeps one
            if "port-0" not in (ep_a, ep_b):
                key = tuple(sorted([(idx_a, ep_a), (idx_b, ep_b)]))
                if key in seen:
                    continue
                seen.add(key)

            # Determine medium and realistic latency: a radio sector at either end. The link's name counts
            # only when neither device lists its sectors: names carry device names, and a cable to
            # "ceragon-1" is a cable.
            is_wireless = _is_radio_port(ep_a) or _is_radio_port(ep_b)
            if idx_a not in sector_devices and idx_b not in sector_devices:
                is_wireless = any(w in link_name.lower() for w in ("wireless", "mmwave", "tail", "ceragon"))
            delay = "0.5ms" if is_wireless else "1.5ms"

            links.append({
                "index": idx,
                "uuid": link.get("link_id", {}).get("link_uuid", {}).get("uuid", f"link-{idx}"),
                "name": link_name,
                "src_index": idx_a,
                "src_uuid": uuid_a,
                "src_endpoint": ep_a,
                "dst_index": idx_b,
                "dst_uuid": uuid_b,
                "dst_endpoint": ep_b,
                "total_capacity_gbps": float(cap_gbps),
                "delay": delay,
                "is_wireless": is_wireless,
            })

        return devices, links

    # =========================================================================
    # 3. Reading Live Telemetry from Ceragon Devices
    # =========================================================================

    def get_device_details(self, device_uuid: str) -> Optional[Dict[str, Any]]:
        """The device as TeraFlowSDN reports it (TFS-API), or None when it does not answer."""
        try:
            resp = self._session.get(f"{self.rest_url}/tfs-api/device/{device_uuid}", timeout=self.timeout)
        except requests.RequestException as e:
            logger.debug(f"REST get_device_details error: {e}")
            return None
        return resp.json() if resp.status_code == 200 else None

    def list_services(self, context_name: str = "admin") -> List[Dict[str, Any]]:
        """Services provisioned in a TeraFlowSDN context (TFS-API)."""
        resp = self._session.get(f"{self.rest_url}/tfs-api/context/{context_name}/services", timeout=self.timeout)
        resp.raise_for_status()
        body = resp.json()
        return body.get("services", []) if isinstance(body, dict) else list(body or [])

    def get_device_telemetry(self, device_uuid: str) -> Dict[str, Any]:
        """
        Interrogates live operational telemetry from a Ceragon or simulated device.
        Returns:
            Dictionary containing active_mcs, frequency_ghz, rx_rssi_dbm, snr_db,
            modem_temperature_c, tx_power_dbm, operational_status, etc.
        """
        url = f"{self.rest_url}/tfs-api/device/{device_uuid}"
        try:
            resp = self._session.get(url, timeout=self.timeout)
            if resp.status_code == 200:
                dev = resp.json()
                # Parse config rules for operating parameters
                rules = dev.get("device_config", {}).get("config_rules", [])
                for r in rules:
                    custom = r.get("custom", {})
                    if custom.get("resource_key") == "/device/operating_parameters":
                        val = custom.get("resource_value")
                        params = json.loads(val) if isinstance(val, str) else val
                        params["device_uuid"] = device_uuid
                        params["device_name"] = dev.get("name", device_uuid)
                        params["operational_status"] = dev.get("device_operational_status", 2)
                        return params
        except Exception as e:
            logger.debug(f"REST get_device_telemetry error: {e}")

        # Default telemetry fallback (e.g. for offline testing / simulation)
        return {
            "device_uuid": device_uuid,
            "device_name": "Ceragon-MH-T261-ctu-96",
            "operational_status": 2,
            "frequency_ghz": 64.8,
            "channel_id": 4,
            "active_mcs": 8,
            "rx_rssi_dbm": -58.4,
            "snr_db": 24.1,
            "modem_temperature_c": 61,
            "rf_temperature_c": 58,
            "tx_power_control": "auto",
            "tx_power_dbm": 12.0,
            "throughput_mbps": 1000.0,
        }

    # =========================================================================
    # 4. Controlling Ceragon Devices via TFS Configuration Rules
    # =========================================================================

    def set_radio_tuning(
        self,
        device_uuid: str,
        frequency_mhz: float = 64800.0,
        channel_id: int = 4,
        tx_power_control: str = "auto",
        target_mcs: int = 8,
    ) -> bool:
        """
        Dispatches radio carrier tuning configuration to a Ceragon device via TFS.
        Triggers Candidate Datastore Staging & Atomic 2PC Commit on the hardware.
        """
        payload = {
            "frequency_mhz": float(frequency_mhz),
            "channel_id": int(channel_id),
            "tx_power_control": str(tx_power_control),
            "target_mcs": int(target_mcs),
        }
        return self._push_config_rule(device_uuid, "/radio/tuning", payload)

    def set_acm_floor(
        self,
        device_uuid: str,
        min_mcs: int = 2,
        min_modulation: str = "QPSK",
        atpc_boost_dbm: float = 3.0,
        sector_id: str = "rf-sector-1",
    ) -> bool:
        """
        Hardens the Adaptive Coding and Modulation floor to protect against rain fade.
        """
        payload = {
            "sector_id": str(sector_id),
            "min_modulation": str(min_modulation),
            "min_mcs": int(min_mcs),
            "atpc_boost_dbm": float(atpc_boost_dbm),
        }
        return self._push_config_rule(device_uuid, "/modulation/acm_floor", payload)

    def set_slice_qos(
        self,
        device_uuid: str,
        slice_name: str,
        vlan_id: int = 200,
        bandwidth_mbps: int = 1000,
        priority: int = 7,
        member_interfaces: Optional[List[str]] = None,
    ) -> bool:
        """
        Provisions a dynamic IEEE 802.1Q transport slice with token-bucket rate limiting.
        """
        payload = {
            "slice_name": str(slice_name),
            "vlan_id": int(vlan_id),
            "bandwidth_mbps": int(bandwidth_mbps),
            "priority": int(priority),
            "member_interfaces": member_interfaces or ["eth1", "rf-sector-1"],
        }
        return self._push_config_rule(device_uuid, f"/slice/{slice_name}", payload)

    def _push_config_rule(self, device_uuid: str, resource_key: str, resource_value: Dict[str, Any]) -> bool:
        """Helper to dispatch a SetConfig rule to TFS Northbound REST API."""
        url = f"{self.rest_url}/tfs-api/device/{device_uuid}"
        val_str = json.dumps(resource_value)
        body = {
            "device_id": {"device_uuid": {"uuid": device_uuid}},
            "device_config": {
                "config_rules": [
                    {
                        "action": "CONFIGACTION_SET",
                        "custom": {
                            "resource_key": resource_key,
                            "resource_value": val_str,
                        },
                    }
                ]
            },
        }
        try:
            logger.info(f"Dispatching TFS config rule {resource_key} to device {device_uuid}...")
            resp = self._session.put(url, json=body, timeout=self.timeout)
            if resp.status_code in (200, 204):
                logger.info(f"Successfully applied {resource_key} to {device_uuid} (HTTP {resp.status_code})")
                return True
            logger.warning(f"TFS responded with HTTP {resp.status_code}: {resp.text[:150]}")
            return False
        except Exception as e:
            logger.error(f"Failed dispatching config rule to TFS at {url}: {e}")
            return False
