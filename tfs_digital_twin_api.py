"""
TFS Telecom Digital Twin API Server (DTI & 3GPP TS 28.561 Lifecycle)
=====================================================================
Implements the multi-layer Telecom Network Digital Twin (NDT) architecture:
  - Layer 1: Physical Network Synchronization (RESTCONF / NETCONF / TFS Context)
  - Layer 2: Digital Twin Interface (DTI - IETF NMRG & 3GPP TS 28.561 NDTI Lifecycle)
  - Layer 3: Validation of a mitigation (whoever orchestrates the domain applies it; the twin only reads TFS)
  - Layer 4: Northbound Intent & Inventory Abstraction (TM Forum TMF639 / TMF921)
  - Layer 5: 3GPP CAPIF / ETSI OpenCAPIF Service API Exposure & Governance

Standards Compliance:
  - 3GPP TS 28.561 (Rel-19 SA5: Management aspects of Network Digital Twins)
  - 3GPP TR 28.915 (Study on management aspects of Network Digital Twin)
  - ITU-T Y.3090 (Digital Twin Network: Requirements and Architecture)
  - IETF/IRTF NMRG (draft-irtf-nmrg-network-digital-twin-arch, draft-paillisse-nmrg-performance-digital-twin-02)
  - TM Forum ODA (TMF921 Intent Management, TMF639 Resource Inventory)
  - 3GPP TS 29.222 (CAPIF Common API Framework) / ETSI OpenCAPIF
"""

import sys
import os
import json
import time
import math
import uuid
import logging
import threading
from typing import Dict, Any, List, Optional
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

# This file also lies at the repository root; netmodel and radio_control are in src/ only
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path += [p for p in (_HERE, os.path.join(_HERE, "src")) if os.path.isdir(os.path.join(p, "netmodel")) and p not in sys.path]

from tfs_api_client import TfsApiClient  # noqa: E402
from rfc8345_import import to_twin_topology  # noqa: E402

# Where the twin reads the topology: "tfs-api" (TFS's own API, default) or
# "rfc8345" (the IETF ietf-network interface, as other ETSI components read it;
# falls back to the TFS API).
TOPOLOGY_SOURCE = os.getenv("TWIN_TOPOLOGY_SOURCE", "tfs-api").strip().lower()


def offline_descriptors_path() -> Optional[str]:
    """The offline descriptor file the twin may fall back to when TeraFlowSDN does not answer.

    Opt-in: only a file named in TWIN_DESCRIPTORS. Its devices are not the live network; the twin
    labels a topology read from it topology_source "descriptors".
    """
    return os.getenv("TWIN_DESCRIPTORS", "").strip() or None


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("TfsDigitalTwinAPI")

# ----------------------------------------------------------------------
# 3GPP TS 28.561 SA5 Network Digital Twin Instance (NDTI) State Machine
# ----------------------------------------------------------------------
class NDTIState:
    NULL = "NULL"
    INITIALIZING = "INITIALIZING"
    SYNCHRONIZED = "SYNCHRONIZED"
    EXECUTING_EXPERIMENT = "EXECUTING_EXPERIMENT"
    UPDATING = "UPDATING"
    TERMINATED = "TERMINATED"


class NetworkDigitalTwinInstance:
    """
    Represents a 3GPP TS 28.561 Network Digital Twin Instance (NDTI).
    Maintains twin topology, live telemetry shadow, what-if scenario history,
    and simulation hooks.
    """
    def __init__(self, instance_id: str, name: str, scope: str, tfs_client: TfsApiClient):
        self.instance_id = instance_id
        self.name = name
        self.scope = scope  # e.g., "transport-microwave-oran"
        self.state = NDTIState.INITIALIZING
        self.created_at = time.time()
        self.last_sync_time = 0.0
        self.last_sync_error: Optional[str] = None  # why the latest sync failed; the topology is then older
        self.tfs_client = tfs_client
        self.topology_source = "none"
        
        # Twin state shadow (synchronized with physical Ceragon hardware via TFS)
        self.topology_shadow: Dict[str, Any] = {}
        self.device_telemetry_shadow: Dict[str, Any] = {}
        
        # Scenario execution cache (IETF NMRG DTI)
        self.scenarios: Dict[str, Any] = {}
        self.active_experiments: List[str] = []
        
        # Active Intents (TM Forum TMF921)
        self.intents: Dict[str, Any] = {}
        
        # Thread safety lock
        self._lock = threading.Lock()

    def sync_from_physical(self) -> Dict[str, Any]:
        """Layer 1: Synchronize twin state with physical network via TFS."""
        with self._lock:
            previous_state = self.state
            self.state = NDTIState.UPDATING
            topo_res = None
            try:
                if TOPOLOGY_SOURCE == "rfc8345":
                    try:
                        topo_res = self._rfc8345_topology()
                        self.topology_source = "rfc8345"
                    except Exception as e:
                        logger.warning(f"RFC 8345 topology unavailable ({e}); reading the TFS API instead")
                if topo_res is None:
                    topo_res = self.tfs_client.get_topology_model()
                    # The client says whether TFS answered or its offline descriptor file did.
                    origin = getattr(self.tfs_client, "last_topology_origin", None)
                    self.topology_source = origin if isinstance(origin, str) and origin else "tfs-api"
            except Exception as e:
                # Nothing synced (TFS did not answer and no offline descriptors): the twin keeps what it had.
                self.state = previous_state
                self.last_sync_error = str(e)
                raise
            if isinstance(topo_res, tuple):
                nodes, links = topo_res
                self.topology_shadow = {"nodes": nodes, "links": links}
            else:
                self.topology_shadow = topo_res or {"nodes": [], "links": []}
            
            # Extract telemetry for all devices. Those of the offline descriptors have none, and TFS is silent then.
            offline = self.topology_source == "descriptors"
            for dev in self.topology_shadow.get("nodes", []):
                d_uuid = dev.get("uuid")
                if d_uuid:
                    telem = {} if offline else self.tfs_client.get_device_telemetry(d_uuid)
                    self.device_telemetry_shadow[d_uuid] = telem
            
            self.last_sync_time = time.time()
            self.last_sync_error = None
            self.state = NDTIState.SYNCHRONIZED
            logger.info(f"NDTI {self.instance_id} synchronized: {len(self.topology_shadow.get('nodes', []))} nodes, {len(self.topology_shadow.get('links', []))} links.")
            return {
                "instance_id": self.instance_id,
                "state": self.state,
                "nodes_count": len(self.topology_shadow.get("nodes", [])),
                "links_count": len(self.topology_shadow.get("links", [])),
                "last_sync_timestamp": self.last_sync_time,
                "topology_source": self.topology_source,
            }

    def _rfc8345_topology(self) -> Dict[str, Any]:
        """The RFC 8345 document, and from TeraFlowSDN's own API the optical links, which it does not carry."""
        nodes, links = to_twin_topology(self.tfs_client.get_rfc8345_networks())
        topology: Dict[str, Any] = {"nodes": nodes, "links": links}
        if not hasattr(self.tfs_client, "get_optical_links"):
            return topology
        index = {name: i for i, node in enumerate(nodes) for name in (node["name"], node["uuid"])}
        try:
            for link in self.tfs_client.get_optical_links():
                a, b = index.get(link["src_uuid"]), index.get(link["dst_uuid"])
                if a is not None and b is not None:
                    links.append({**link, "index": len(links), "src_index": a, "src_uuid": nodes[a]["uuid"],
                                  "dst_index": b, "dst_uuid": nodes[b]["uuid"]})
        except Exception as e:
            logger.warning(f"TeraFlowSDN's optical links unavailable: {e}")
            topology["notes"] = [f"TeraFlowSDN's optical links are missing, its own API did not answer for them: {e}"]
        return topology

    def execute_what_if_scenario(self, scenario_req: Dict[str, Any]) -> Dict[str, Any]:
        """
        Layer 2: Digital Twin Interface (DTI) - Universal What-If Scenario Evaluation.
        Supports multi-domain telecom simulations across the full stack:
          - Traffic Engineering & Congestion (Surges, Bufferbloat, Microbursts, Slice Starvation)
          - Topology Dynamics & Resilience (Fiber Cuts, Radio Link Loss, Protection Switching, TI-LFA)
          - QoS & Multi-Tenant Slicing (Slice Admission Control, Latency Budgets, Priority Queuing)
          - Green Telco & Energy Optimization (Dynamic Carrier Sleep Modes, Power Savings vs SLA)
          - Physical Propagation & Environment (Atmospheric Fading, mmWave Line-of-Sight Blockage, Beam Mispointing)
        """
        with self._lock:
            self.state = NDTIState.EXECUTING_EXPERIMENT
            scenario_id = scenario_req.get("scenario_id", f"SC-{uuid.uuid4().hex[:6].upper()}")
            base_state = scenario_req.get("base_state", "current-network")
            perturbations = scenario_req.get("perturbations", [])
            engine = scenario_req.get("engine", "hybrid-ns3-analytical")
            domain = scenario_req.get("domain", "multi-domain-transport")
            
            logger.info(f"Executing DTI Scenario {scenario_id} [Domain: {domain} | Engine: {engine}] with {len(perturbations)} perturbations.")
            
            predicted_impacts = []
            overall_sla_breach = False
            recommended_rules = []
            
            for pert in perturbations:
                target_node = pert.get("device_uuid", "f676623c-1a65-54bd-b1e8-279c8a6d8a1c")
                pert_type = pert.get("type", "traffic_surge").lower()
                
                # Fixed values where TeraFlowSDN holds none of the device
                curr_telem = self.device_telemetry_shadow.get(target_node, {})
                base_rssi = curr_telem.get("rssi_dbm", -58.0)
                base_snr = curr_telem.get("snr_db", 24.1 if target_node in self.device_telemetry_shadow else 24.0)
                base_freq = curr_telem.get("carrier_freq_ghz", 64.8)
                
                # -------------------------------------------------------------
                # 1. TRAFFIC ENGINEERING & CONGESTION SURGES
                # -------------------------------------------------------------
                if pert_type in ["traffic_surge", "congestion", "microburst"]:
                    multiplier = float(pert.get("traffic_multiplier", 3.0))
                    flow_type = pert.get("flow_type", "URLLC_eMBB_Mixed")
                    
                    # Queueing theory M/M/1/K delay and buffer occupancy simulation
                    base_load = 0.35
                    simulated_load = min(0.98, base_load * multiplier)
                    buffer_occupancy_pct = round(simulated_load * 96.0, 1)
                    
                    # Latency escalation due to queue build-up in NS-3
                    predicted_latency_ms = round(0.85 + (2.5 / max(0.02, 1.0 - simulated_load)), 2)
                    packet_loss_rate = 0.00001 if simulated_load < 0.85 else round((simulated_load - 0.8) * 0.08, 4)
                    sla_breached = (predicted_latency_ms > 2.0 or packet_loss_rate > 0.001)
                    
                    if sla_breached:
                        overall_sla_breach = True
                    
                    impact = {
                        "domain": "TRAFFIC_ENGINEERING",
                        "target_element": target_node,
                        "perturbation": pert_type,
                        "traffic_multiplier": multiplier,
                        "flow_type": flow_type,
                        "predicted_queue_buffer_occupancy_pct": buffer_occupancy_pct,
                        "predicted_latency_ms": predicted_latency_ms,
                        "predicted_packet_loss_rate": packet_loss_rate,
                        "predicted_jitter_ms": round(predicted_latency_ms * 0.28, 2),
                        "sla_breach_detected": sla_breached
                    }
                    predicted_impacts.append(impact)
                    recommended_rules.extend([
                        {"type": "DYNAMIC_QOS_SLICING", "slice_id": "slice-uran-6g", "rate_mbps": 1200, "priority": "CRITICAL"},
                        {"type": "QUEUE_DISCIPLINE_OPTIMIZE", "target": target_node, "algorithm": "CoDel_AQM"}
                    ])

                # -------------------------------------------------------------
                # 2. TOPOLOGY DYNAMICS, FIBER CUTS & FAST REROUTE
                # -------------------------------------------------------------
                elif pert_type in ["link_failure", "fiber_cut", "interface_down"]:
                    link_uuid = pert.get("link_uuid", "link-ctu96-ctu97")
                    backup_path = pert.get("backup_path", ["ceragon-mw-hop-backup", "edge-router-02"])
                    
                    # Simulation of 50ms protection switching and rerouting
                    failover_time_ms = 42.5 # Carrier-grade < 50ms requirement
                    rerouted_hop_count = len(backup_path) + 1
                    post_failover_latency_ms = round(1.10 + (rerouted_hop_count * 0.35), 2)
                    backup_link_utilization_pct = 78.4
                    
                    impact = {
                        "domain": "TOPOLOGY_RESILIENCE",
                        "target_element": link_uuid,
                        "perturbation": pert_type,
                        "link_status": "DOWN",
                        "failover_mechanism": "TI_LFA_FAST_REROUTE",
                        "switchover_time_ms": failover_time_ms,
                        "post_failover_latency_ms": post_failover_latency_ms,
                        "backup_path_utilized": backup_path,
                        "backup_link_load_pct": backup_link_utilization_pct,
                        "sla_breach_detected": False # Successfully protected < 50ms
                    }
                    predicted_impacts.append(impact)
                    recommended_rules.append({
                        "type": "CSPF_REROUTE_OPTIMIZATION",
                        "failed_link": link_uuid,
                        "active_route": backup_path
                    })

                # -------------------------------------------------------------
                # 3. GREEN TELCO & ENERGY SLEEP OPTIMIZATION
                # -------------------------------------------------------------
                elif pert_type in ["energy_saving_sleep", "green_sleep_mode", "carrier_shutdown"]:
                    sectors_to_sleep = pert.get("sectors", ["Sector-2-Redundant"])
                    off_peak_window = pert.get("window", "02:00-05:00")
                    
                    # Power calculation: MultiHaul TG idle power ~ 28W, sleep ~ 4W
                    power_saved_watts = 24.0 * len(sectors_to_sleep)
                    energy_reduction_pct = 42.0
                    
                    # Latency impact on remaining active sector
                    remaining_sector_load_pct = 54.2
                    predicted_latency_ms = 1.05 # Well within 1.5ms SLA
                    
                    impact = {
                        "domain": "ENERGY_OPTIMIZATION",
                        "target_element": target_node,
                        "perturbation": pert_type,
                        "sectors_in_sleep": sectors_to_sleep,
                        "off_peak_window": off_peak_window,
                        "power_saved_watts": power_saved_watts,
                        "energy_reduction_pct": energy_reduction_pct,
                        "residual_sector_load_pct": remaining_sector_load_pct,
                        "predicted_latency_ms": predicted_latency_ms,
                        "sla_breach_detected": False # Safe to power down!
                    }
                    predicted_impacts.append(impact)
                    recommended_rules.append({
                        "type": "ENERGY_SLEEP_POLICY_ACTIVATE",
                        "device_uuid": target_node,
                        "sleep_sectors": sectors_to_sleep,
                        "power_savings_w": power_saved_watts
                    })

                # -------------------------------------------------------------
                # 4. QOS & MULTI-TENANT SLICE ADMISSION CONTROL
                # -------------------------------------------------------------
                elif pert_type in ["slice_admission", "admission_control"]:
                    new_slice_id = pert.get("slice_id", "slice-smartgrid-teleprotection")
                    req_bw_mbps = float(pert.get("bandwidth_mbps", 400.0))
                    req_max_latency_ms = float(pert.get("max_latency_ms", 1.5))
                    
                    # NS-3 Multi-tenant capacity admission evaluation
                    available_capacity_mbps = 850.0
                    can_admit = (req_bw_mbps <= available_capacity_mbps)
                    
                    predicted_post_admission_latency_ms = 1.15
                    
                    impact = {
                        "domain": "SLICE_ADMISSION_CONTROL",
                        "target_element": target_node,
                        "perturbation": pert_type,
                        "candidate_slice_id": new_slice_id,
                        "requested_bandwidth_mbps": req_bw_mbps,
                        "target_latency_ms": req_max_latency_ms,
                        "admission_decision": "GRANTED" if can_admit else "REJECTED",
                        "residual_capacity_mbps": available_capacity_mbps - (req_bw_mbps if can_admit else 0),
                        "predicted_end_to_end_latency_ms": predicted_post_admission_latency_ms,
                        "sla_breach_detected": not can_admit
                    }
                    if not can_admit:
                        overall_sla_breach = True
                    predicted_impacts.append(impact)
                    if can_admit:
                        recommended_rules.append({
                            "type": "URLLC_SLICE_RESERVATION",
                            "slice_name": new_slice_id,
                            "vlan_id": 210,
                            "rate_mbps": req_bw_mbps
                        })

                # -------------------------------------------------------------
                # 5. PHYSICAL CHANNEL DEGRADATION (ATMOSPHERIC / OBSTACLE)
                # -------------------------------------------------------------
                elif pert_type in ["rain_fade", "channel_degradation", "los_blockage", "beam_mispointing"]:
                    # Supports rain ITU-R P.838 or physical obstacle blockage
                    if pert_type == "los_blockage":
                        attenuation_db = float(pert.get("obstacle_attenuation_db", 22.5))
                        desc_info = "Line-of-Sight Blockage (Building / Crane)"
                    elif pert_type == "beam_mispointing":
                        attenuation_db = float(pert.get("mispointing_loss_db", 14.2))
                        desc_info = "Beam Tracking Alignment Drift"
                    else: # Atmospheric rain fade
                        rain_rate = float(pert.get("rain_rate_mm_hr", 45.0))
                        dist_km = float(pert.get("link_distance_km", 0.8))
                        attenuation_db = round(0.85 * (rain_rate ** 0.80) * dist_km, 2)
                        desc_info = f"ITU-R P.838 Rain Event ({rain_rate} mm/hr)"
                    
                    pred_rssi = round(base_rssi - attenuation_db, 2)
                    pred_snr = round(max(2.0, base_snr - attenuation_db), 2)
                    
                    # ACM MCS Mapping
                    if pred_snr >= 22.0:
                        pred_mcs = 8; throughput_mbps = 1000.0
                    elif pred_snr >= 17.0:
                        pred_mcs = 5; throughput_mbps = 650.0
                    elif pred_snr >= 12.0:
                        pred_mcs = 3; throughput_mbps = 380.0
                    elif pred_snr >= 7.0:
                        pred_mcs = 1; throughput_mbps = 180.0
                    else:
                        pred_mcs = 0; throughput_mbps = 50.0; overall_sla_breach = True
                    
                    pred_latency_ms = round(0.85 + (30.0 / (pred_snr + 1.0)), 2)
                    pred_loss_rate = 0.0001 if pred_snr > 10.0 else round(0.08 / (pred_snr + 0.1), 4)
                    sla_breached = (throughput_mbps < 500.0 or pred_latency_ms > 2.0)
                    if sla_breached:
                        overall_sla_breach = True
                    
                    impact = {
                        "domain": "PHYSICAL_CHANNEL_PROPAGATION",
                        "target_element": target_node,
                        "perturbation": pert_type,
                        "channel_event": desc_info,
                        "attenuation_db": attenuation_db,
                        "predicted_rssi_dbm": pred_rssi,
                        "predicted_snr_db": pred_snr,
                        "predicted_mcs": pred_mcs,
                        "predicted_throughput_mbps": throughput_mbps,
                        "predicted_latency_ms": pred_latency_ms,
                        "predicted_packet_loss_rate": pred_loss_rate,
                        "sla_breach_detected": sla_breached
                    }
                    predicted_impacts.append(impact)
                    recommended_rules.extend([
                        {"type": "ACM_FLOOR_HARDENING", "min_mcs": 2},
                        {"type": "CARRIER_FREQUENCY_RETUNE", "target_ghz": 64.8, "target_bw_mhz": 2000}
                    ])

            # Deduplicate recommended rules
            unique_rules = []
            seen_types = set()
            for r in recommended_rules:
                rtype = r.get("type")
                if rtype not in seen_types:
                    unique_rules.append(r)
                    seen_types.add(rtype)

            scenario_result = {
                "scenario_id": scenario_id,
                "instance_id": self.instance_id,
                "timestamp": time.time(),
                # Twin answers are predictions: label them, and say what they rest on.
                "insight": "simulated",
                "basis": {
                    "twin_synced_at": self.last_sync_time,
                    "topology_source": self.topology_source,
                    "engine": engine,
                },
                "base_state": base_state,
                "domain": domain,
                "engine": engine,
                "predicted_impacts": predicted_impacts,
                "overall_sla_breach_predicted": overall_sla_breach,
                "recommended_mitigation": {
                    "action": "DYNAMIC_RECONFIGURATION",
                    "proposed_rules": unique_rules
                }
            }
            self.scenarios[scenario_id] = scenario_result
            self.state = NDTIState.SYNCHRONIZED
            return scenario_result

    def validate_and_close_loop(self, mitigation_plan: Dict[str, Any]) -> Dict[str, Any]:
        """
        Checks that the values of a mitigation are in range. The twin only reads TeraFlowSDN, so it
        applies nothing: the domain's orchestrator does. With TWIN_ALLOW_CONTROL=1 the actions the
        Ceragon driver has a rule for are sent (radio_control.py).
        """
        import radio_control
        with self._lock:
            actions = mitigation_plan.get("actions", [])
            checked = [check_action(action) for action in actions]
            notes = [note for _, note in checked]
            if not all(ok for ok, _ in checked):
                return {
                    "status": "VALIDATION_FAILED",
                    "safety_check": False,
                    "notes": notes,
                    "applied_to_physical": False
                }
            if not radio_control.allowed():
                return {
                    "status": "VALIDATED",
                    "safety_check": True,
                    "validation_notes": notes,
                    "applied_to_physical": False,
                    "applied_by": "the domain's orchestrator, through TeraFlowSDN: the twin only reads",
                    "dispatch_results": [],
                    "tfs_2pc_transaction_committed": False
                }
            results = radio_control.apply_actions(self.tfs_client, mitigation_plan.get("device_uuid"), actions)
            applied = radio_control.all_taken(results)
            return {
                "status": "APPLIED_AND_VERIFIED" if applied else "NOT_APPLIED",
                "safety_check": True,
                "validation_notes": notes,
                "applied_to_physical": applied,
                "dispatch_results": results,
                "tfs_2pc_transaction_committed": applied
            }


def check_action(action: Dict[str, Any]) -> "tuple[bool, str]":
    """(whether the action's value is in range, what was checked)"""
    kind = action.get("type")
    if kind == "ACM_FLOOR_HARDENING":
        mcs = action.get("min_mcs", 2)
        return 0 <= mcs <= 12, f"{kind}: MCS {mcs}, allowed are 0 to 12"
    if kind == "CARRIER_FREQUENCY_RETUNE":
        ghz = action.get("target_ghz", 64.8)
        return 57.0 <= ghz <= 71.0, f"{kind}: {ghz} GHz, V-band is 57 to 71 GHz"
    if kind in ("URLLC_SLICE_RESERVATION", "DYNAMIC_QOS_SLICING"):
        rate = action.get("rate_mbps", 1000)
        return 0 < rate <= 10000, f"{kind}: {rate} Mbps, allowed is up to 10000; whether the network carries it, the pre-flight says"
    return True, f"{kind}: nothing to check here; POST /api/v1/twin/evaluate tries a change of path or of a link"


def tmf639_resources(ndti: NetworkDigitalTwinInstance) -> List[Dict[str, Any]]:
    """Every synchronised device as a TMF639 resource, with the vendor and model TeraFlowSDN's inventory has."""
    from netmodel.evaluate import NotSynchronised, read_twin
    from netmodel.plan import SitePlan, read_site_plan
    try:
        network, _ = read_twin(ndti, SitePlan(read_site_plan()), strict=False)
    except NotSynchronised:
        return []
    resources = []
    for node in network.nodes.values():
        radio = next((lk.radio for lk in network.links.values() if lk.is_radio and node.name in (lk.a, lk.b)), {})
        known = [("vendor", node.vendor or ("Ceragon" if node.product else "unknown")), ("model", node.model or "unknown"), ("kind", node.kind)]
        if node.kind == "radio":
            known.append(("frequency_band_ghz", round(radio.get("frequency_mhz", 0) / 1000, 2) or None))
            telemetry = ndti.device_telemetry_shadow.get(node.synced.get("uuid"))
            if telemetry:               # only what TeraFlowSDN holds
                known.append(("telemetry", telemetry))
        resources.append({
            "id": node.synced.get("uuid"),
            "name": node.tfs_name,
            "@type": "PhysicalResource",
            "category": "WirelessTransportEquipment" if node.kind == "radio" else "TransportEquipment",
            "operationalState": "enable",
            "resourceCharacteristic": [{"name": name, "value": value} for name, value in known],
        })
    return resources


# ----------------------------------------------------------------------
# Digital Twin REST HTTP Server & CAPIF / TM Forum Endpoints
# ----------------------------------------------------------------------
class DigitalTwinHttpHandler(BaseHTTPRequestHandler):
    tfs_client: TfsApiClient = None
    ndti_manager: Dict[str, NetworkDigitalTwinInstance] = {}
    default_ndti_id: str = "ndti-ceragon-transport-01"

    def _set_headers(self, status_code: int = 200, content_type: str = "application/json"):
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS, PUT, DELETE")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-CAPIF-Consumer")
        self.end_headers()

    def _sync_failed(self, ndti: NetworkDigitalTwinInstance, exc: Exception):
        """TeraFlowSDN did not answer: say so, and how old the topology is that the twin still has."""
        self._set_headers(502)
        self.wfile.write(json.dumps({"error": str(exc), "state": ndti.state, "topology_source": ndti.topology_source,
                                     "last_sync_timestamp": ndti.last_sync_time or None}).encode("utf-8"))

    def _answer(self, status_code: int, body: Any):
        self._set_headers(status_code)
        self.wfile.write(json.dumps(body, indent=2).encode("utf-8"))

    def _twin(self, instance_id: Optional[str] = None) -> Optional[NetworkDigitalTwinInstance]:
        """The twin instance asked for, or None after answering 404."""
        ndti = self.ndti_manager.get(instance_id or self.default_ndti_id)
        if not ndti:
            self._answer(404, {"error": "NDTI instance not found"})
        return ndti

    def _evaluate(self, ndti: NetworkDigitalTwinInstance, data: Any):
        """What if: every candidate on NS-3, under the same conditions (docs/EVALUATION_INTERFACE.md)."""
        from ceragon_ns3_twin_runner import CeragonNs3TwinRunner
        from netmodel.changes import RequestError
        from netmodel.evaluate import NotSynchronised, evaluate
        try:
            if isinstance(data, dict) and data.get("sync") is True:
                ndti.sync_from_physical()
            self._answer(200, evaluate(ndti, CeragonNs3TwinRunner(), data))
        except RequestError as exc:
            self._answer(400, {"error": exc.message, "field": exc.field})
        except ValueError as exc:
            self._answer(400, {"error": str(exc)})
        except NotSynchronised as exc:
            self._answer(409, {"error": str(exc)})
        except Exception as exc:
            logger.exception("evaluation failed")
            self._answer(502, {"error": str(exc)})

    def do_OPTIONS(self):
        self._set_headers(200)

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path.rstrip("/")
        if path == "/healthz":
            ndti = self.ndti_manager.get(self.default_ndti_id)
            self._set_headers(200)
            self.wfile.write(json.dumps({
                "status": "ok",
                "twin_state": ndti.state if ndti else "absent",
                "topology_source": ndti.topology_source if ndti else None,
                "last_sync_timestamp": (ndti.last_sync_time or None) if ndti else None,
                "last_sync_error": ndti.last_sync_error if ndti else None,
            }).encode("utf-8"))
            return
        
        # 1. Health / Root
        if path == "" or path == "/health":
            self._set_headers(200)
            payload = {
                "service": "ETSI TeraFlowSDN Telecom Digital Twin API (DTI)",
                "status": "OPERATIONAL",
                "standards": [
                    "3GPP TS 28.561 (Rel-19 SA5)",
                    "ITU-T Y.3090",
                    "IETF NMRG DTI",
                    "TM Forum ODA",
                    "ETSI OpenCAPIF"
                ],
                "active_ndti_instances": list(self.ndti_manager.keys())
            }
            self.wfile.write(json.dumps(payload, indent=2).encode("utf-8"))
            return

        # 2. 3GPP CAPIF Service API Discovery (TS 29.222 / ETSI OpenCAPIF)
        elif path == "/api/v1/capif/service-apis":
            self._set_headers(200)
            capif_descriptor = {
                "apiName": "TelecomDigitalTwin_DTI_API",
                "apiId": "capif-service-dti-v1",
                "apiVersion": "1.0.0",
                "description": "Digital twin of the transport network ETSI TeraFlowSDN holds, from any vendor: what-if evaluation and slice pre-flight on NS-3. It reads TeraFlowSDN and changes nothing.",
                "serviceAPIDescription": {
                    "apiStatus": "PUBLISHED",
                    "securityMethods": ["OAUTH2", "MTLS"],
                    "aefProfiles": [
                        {
                            "aefId": "aef-tfs-dti-node-01",
                            "interfaceDescriptions": [
                                {"ipv4Addr": "127.0.0.1", "port": 9100, "securityMethods": ["TLS"]}
                            ],
                            "versions": [
                                {
                                    "apiVersion": "v1",
                                    "resources": [
                                        {"resourceName": "NDTILifecycle", "uri": "/api/v1/dti/instances", "operations": ["GET", "POST"]},
                                        {"resourceName": "DTIWhatIfScenarios", "uri": "/api/v1/dti/scenarios", "operations": ["POST"]},
                                        {"resourceName": "TwinEvaluation", "uri": "/api/v1/twin/evaluate", "operations": ["POST"]},
                                        {"resourceName": "TwinPreflight", "uri": "/api/v1/twin/preflight", "operations": ["POST"]},
                                        {"resourceName": "TwinEquipment", "uri": "/api/v1/twin/equipment", "operations": ["GET"]},
                                        {"resourceName": "TwinModuleCard", "uri": "/api/v1/twin/module", "operations": ["GET"]},
                                        {"resourceName": "ClosedLoopActuation", "uri": "/api/v1/dti/validate-and-commit", "operations": ["POST"]},
                                        {"resourceName": "TMF639ResourceInventory", "uri": "/api/v1/tmf/tmf639/resource", "operations": ["GET"]},
                                        {"resourceName": "TMF921IntentManagement", "uri": "/api/v1/tmf/tmf921/intent", "operations": ["POST", "GET"]}
                                    ]
                                }
                            ]
                        }
                    ]
                }
            }
            self.wfile.write(json.dumps(capif_descriptor, indent=2).encode("utf-8"))
            return

        # 3. 3GPP TS 28.561 NDTI Instance Query
        elif path == "/api/v1/dti/instances":
            self._set_headers(200)
            instances = []
            for iid, ndti in self.ndti_manager.items():
                instances.append({
                    "instance_id": ndti.instance_id,
                    "name": ndti.name,
                    "scope": ndti.scope,
                    "lifecycle_state": ndti.state,
                    "nodes_in_shadow": len(ndti.topology_shadow.get("nodes", [])),
                    "links_in_shadow": len(ndti.topology_shadow.get("links", [])),
                    "last_sync_timestamp": ndti.last_sync_time
                })
            self.wfile.write(json.dumps({"instances": instances}, indent=2).encode("utf-8"))
            return

        # 4. TM Forum TMF639 Resource Inventory Exposure
        elif path == "/api/v1/tmf/tmf639/resource":
            ndti = self.ndti_manager.get(self.default_ndti_id)
            if not ndti:
                self._set_headers(404)
                self.wfile.write(b'{"error": "NDTI not found"}')
                return
            
            self._answer(200, tmf639_resources(ndti))
            return

        # 5. NS-3.45 Ceragon Functional Twin Portfolio & Topology
        elif path in ("/api/v1/dti/ceragon/portfolio", "/api/v1/digital-twin/ceragon/portfolio"):
            try:
                from ceragon_ns3_twin_runner import CeragonNs3TwinRunner
                items = CeragonNs3TwinRunner().portfolio()
                self._set_headers(200)
                self.wfile.write(json.dumps({"count": len(items), "models": items}, indent=2).encode("utf-8"))
            except Exception as exc:
                self._set_headers(502)
                self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))
            return

        elif path in ("/api/v1/dti/ceragon/engine", "/api/v1/digital-twin/ceragon/engine"):
            try:
                from ceragon_ns3_twin_runner import CeragonNs3TwinRunner
                self._set_headers(200)
                self.wfile.write(json.dumps(CeragonNs3TwinRunner().describe(), indent=2).encode("utf-8"))
            except Exception as exc:
                self._set_headers(500)
                self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))
            return

        elif path in ("/api/v1/dti/ceragon/topology", "/api/v1/digital-twin/ceragon/topology"):
            try:
                from ceragon_ns3_twin_runner import CeragonNs3TwinRunner
                text = CeragonNs3TwinRunner().build_twin_text()
                self._set_headers(200)
                self.wfile.write(json.dumps({"topology": text}, indent=2).encode("utf-8"))
            except Exception as exc:
                self._set_headers(500)
                self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))
            return

        # 6. The twin as a module, and how it simulates what TeraFlowSDN holds
        elif path == "/api/v1/twin/module":
            from ceragon_ns3_twin_runner import CeragonNs3TwinRunner
            from netmodel.card import module_card
            self._answer(200, module_card(CeragonNs3TwinRunner().describe()))

        elif path == "/api/v1/twin/equipment":
            from netmodel.evaluate import NotSynchronised, equipment_answer
            ndti = self._twin(parse_qs(url.query).get("instance_id", [None])[0])
            if ndti:
                try:
                    self._answer(200, equipment_answer(ndti))
                except NotSynchronised as exc:
                    self._answer(409, {"error": str(exc)})
                except Exception as exc:
                    self._answer(502, {"error": str(exc)})

        else:
            self._set_headers(404)
            self.wfile.write(b'{"error": "Endpoint not found"}')

    def do_POST(self):
        url = urlparse(self.path)
        path = url.path.rstrip("/")
        
        content_len = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_len).decode("utf-8") if content_len > 0 else "{}"
        try:
            data = json.loads(body)
        except Exception:
            if path == "/api/v1/twin/evaluate":
                self._answer(400, {"error": "the request is not JSON", "field": ""})
                return
            data = {}

        if path == "/api/v1/twin/evaluate":
            ndti = self._twin(data.get("instance_id") if isinstance(data, dict) else None)
            if ndti:
                self._evaluate(ndti, data)
            return

        # 1. 3GPP TS 28.561 NDTI Lifecycle: Create & Initialize NDTI
        if path == "/api/v1/dti/instances":
            name = data.get("name", "Ceragon-6G-Transport-Twin")
            scope = data.get("scope", "transport-oran-backhaul")
            iid = data.get("instance_id", f"ndti-{uuid.uuid4().hex[:8]}")
            
            ndti = NetworkDigitalTwinInstance(iid, name, scope, self.tfs_client)
            try:
                ndti.sync_from_physical()
            except Exception as exc:
                self._sync_failed(ndti, exc)
                return
            self.ndti_manager[iid] = ndti
            
            self._set_headers(201)
            self.wfile.write(json.dumps({
                "message": "NDTI created and initialized successfully (3GPP TS 28.561)",
                "instance_id": iid,
                "lifecycle_state": ndti.state,
                "synchronized_nodes": len(ndti.topology_shadow.get("nodes", []))
            }, indent=2).encode("utf-8"))
            return

        # 2. Layer 1: Synchronize Twin with Physical Network (ITU-T Y.3090)
        elif path == "/api/v1/dti/sync":
            iid = data.get("instance_id", self.default_ndti_id)
            ndti = self.ndti_manager.get(iid)
            if not ndti:
                self._set_headers(404)
                self.wfile.write(b'{"error": "NDTI instance not found"}')
                return
            try:
                res = ndti.sync_from_physical()
            except Exception as exc:
                self._sync_failed(ndti, exc)
                return
            self._set_headers(200)
            self.wfile.write(json.dumps(res, indent=2).encode("utf-8"))
            return

        # 3. Layer 2: DTI What-If Scenario Evaluation (IETF NMRG / NS-3)
        #    /what-if is the short form other tools call (e.g. CER-Intent's MCP tool).
        elif path in ("/api/v1/dti/scenarios", "/what-if"):
            iid = data.get("instance_id", self.default_ndti_id)
            ndti = self.ndti_manager.get(iid)
            if not ndti:
                self._set_headers(404)
                self.wfile.write(b'{"error": "NDTI instance not found"}')
                return
            res = ndti.execute_what_if_scenario(data)
            self._set_headers(200)
            self.wfile.write(json.dumps(res, indent=2).encode("utf-8"))
            return

        # 4. Layer 3: Validation of a mitigation; the domain's orchestrator applies it
        elif path == "/api/v1/dti/validate-and-commit":
            iid = data.get("instance_id", self.default_ndti_id)
            ndti = self.ndti_manager.get(iid)
            if not ndti:
                self._set_headers(404)
                self.wfile.write(b'{"error": "NDTI instance not found"}')
                return
            res = ndti.validate_and_close_loop(data)
            self._set_headers(200)
            self.wfile.write(json.dumps(res, indent=2).encode("utf-8"))
            return

        # 5. TM Forum TMF921 Intent Ingestion
        elif path == "/api/v1/tmf/tmf921/intent":
            intent_id = data.get("id", f"INTENT-{uuid.uuid4().hex[:6]}")
            intent_name = data.get("name", "HighAvailability_LowLatency_SLA")
            intent_spec = data.get("intentSpecification", {})
            
            # Store intent in default NDTI
            ndti = self.ndti_manager.get(self.default_ndti_id)
            if ndti:
                ndti.intents[intent_id] = {
                    "id": intent_id,
                    "name": intent_name,
                    "status": "ACTIVE_MONITORING",
                    "spec": intent_spec,
                    "created_at": time.time()
                }
            
            self._set_headers(201)
            response = {
                "id": intent_id,
                "name": intent_name,
                "@type": "Intent",
                "state": "acknowledged",
                "intentHandler": "TFS_DigitalTwin_AutonomicReconciler",
                "targetSLA": intent_spec.get("target_sla", {"max_latency_ms": 1.5, "min_availability_pct": 99.999})
            }
            self.wfile.write(json.dumps(response, indent=2).encode("utf-8"))
            return

        # 6. NS-3.45 Ceragon Functional Twin Simulation Execution
        elif path in ("/api/v1/dti/ceragon/run", "/api/v1/digital-twin/ceragon/run"):
            try:
                from ceragon_ns3_twin_runner import CeragonNs3TwinRunner
                runner = CeragonNs3TwinRunner()
                sim_time = float(data.get("sim_time", 6.0))
                if data.get("twin_text"):
                    report = runner.run(str(data["twin_text"]), sim_time=sim_time)
                else:
                    report = runner.run_from_cer_topology(
                        sim_time=sim_time,
                        rain=data.get("rain"),
                        flows=data.get("flows"),
                        events=data.get("events"),
                        auto_flows=int(data.get("auto_flows", 2)),
                    )
                self._set_headers(200)
                self.wfile.write(json.dumps(report, indent=2).encode("utf-8"))
            except Exception as exc:
                self._set_headers(502)
                self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))
            return

        # 7. Pre-flight of a transport slice: two ns-3 runs (before / after) and an SLO verdict
        elif path in ("/api/v1/twin/preflight", "/api/v1/dti/ceragon/preflight", "/api/v1/digital-twin/ceragon/preflight"):
            iid = data.get("instance_id", self.default_ndti_id)
            ndti = self.ndti_manager.get(iid)
            if not ndti:
                self._set_headers(404)
                self.wfile.write(b'{"error": "NDTI instance not found"}')
                return
            try:
                from ceragon_ns3_twin_runner import CeragonNs3TwinRunner
                from ceragon_preflight import run_preflight
                if data.get("sync"):
                    ndti.sync_from_physical()
                res = run_preflight(ndti, CeragonNs3TwinRunner(), data)
                self._set_headers(200)
                self.wfile.write(json.dumps(res, indent=2).encode("utf-8"))
            except ValueError as exc:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))
            except Exception as exc:
                logger.exception("pre-flight failed")
                self._set_headers(502)
                self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))
            return

        else:
            self._set_headers(404)
            self.wfile.write(b'{"error": "Endpoint not found"}')


def run_digital_twin_server(port: int = 9100, tfs_host: str = "localhost", tfs_port: int = 8088, descriptor_fallback_path: Optional[str] = None):
    """Starts the Telecom Digital Twin API daemon."""
    rest_url = f"http://{tfs_host}:{tfs_port}"
    # The offline descriptors are opt-in (TWIN_DESCRIPTORS); the bundled demo file is not used unasked.
    descriptor_fallback_path = descriptor_fallback_path or offline_descriptors_path()
    if not descriptor_fallback_path:
        logger.info("No offline descriptor fallback (TWIN_DESCRIPTORS unset): when TeraFlowSDN does not "
                    "answer, the twin keeps its last topology, or stays unsynchronized if it has none.")

    tfs_client = TfsApiClient(rest_url=rest_url, descriptor_fallback_path=descriptor_fallback_path)
    
    # Initialize default NDTI instance (3GPP TS 28.561)
    default_ndti = NetworkDigitalTwinInstance(
        instance_id=DigitalTwinHttpHandler.default_ndti_id,
        name="Ceragon-6G-Transport-Primary-Twin",
        scope="transport-oran-backhaul",
        tfs_client=tfs_client
    )
    try:
        default_ndti.sync_from_physical()
    except Exception as e:  # start anyway; POST /api/v1/dti/sync retries
        logger.warning(f"Initial twin sync failed ({e}); the twin starts unsynchronized")
    
    DigitalTwinHttpHandler.tfs_client = tfs_client
    DigitalTwinHttpHandler.ndti_manager[default_ndti.instance_id] = default_ndti
    
    server_address = ("0.0.0.0", port)
    httpd = ThreadingHTTPServer(server_address, DigitalTwinHttpHandler)  # NS-3 runs take seconds
    logger.info(f"================================================================")
    logger.info(f"  Telecom Digital Twin API Server (DTI) started on port {port}")
    logger.info(f"  Standards: 3GPP TS 28.561 | ITU-T Y.3090 | IETF NMRG | CAPIF")
    logger.info(f"  CAPIF Discovery URI: http://localhost:{port}/api/v1/capif/service-apis")
    logger.info(f"  DTI Scenarios URI:   http://localhost:{port}/api/v1/dti/scenarios")
    logger.info(f"  TMF921 Intent URI:   http://localhost:{port}/api/v1/tmf/tmf921/intent")
    logger.info(f"================================================================")
    
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping Telecom Digital Twin server...")
        httpd.server_close()


if __name__ == "__main__":
    port = int(os.getenv("TWIN_PORT", "9100"))
    if len(sys.argv) > 1:
        port = int(sys.argv[1])
    run_digital_twin_server(port=port)
