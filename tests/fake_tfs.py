"""
A small TeraFlowSDN for tests, CI and trying things out
=======================================================
It holds an invented operator network and answers the twin's requests in TeraFlowSDN's own shapes:
links, services and connections name devices and ports by uuid, names are in the device records,
inventory attributes are JSON in a string, and every cable is two links, one per direction.
It writes down the method and path of every request it gets.

    python tests/fake_tfs.py --site-plan > site_plan.json
    python tests/fake_tfs.py --port 8088 &
    TERAFLOW_URL=http://127.0.0.1:8088 TWIN_SITE_PLAN=site_plan.json python src/tfs_digital_twin_api.py

Every vendor, device and place in it is made up.
"""
from __future__ import annotations

import argparse
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote


def uid(kind: str, name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"fake-tfs/{kind}/{name}"))


CONTEXT = {"context_uuid": {"uuid": uid("context", "admin")}}
TOPOLOGY = {"context_id": CONTEXT, "topology_uuid": {"uuid": uid("topology", "admin")}}


def rule(key: str, value: Any) -> Dict[str, Any]:
    return {"action": "CONFIGACTION_SET",
            "custom": {"resource_key": key, "resource_value": value if isinstance(value, str) else json.dumps(value)}}


def inventory(vendor: str, model: str) -> List[Dict[str, Any]]:
    """What TeraFlowSDN keeps of a device's inventory: every attribute is JSON in a string."""
    return [{"component_uuid": {"uuid": uid("component", f"{vendor}/{model}")}, "name": "Chassis", "type": "CHASSIS", "parent": "",
             "attributes": {"mfg-name": json.dumps(vendor), "part-no": json.dumps(model)}},
            {"component_uuid": {"uuid": uid("component", f"{vendor}/{model}/optic")}, "name": "optic-1", "type": "TRANSCEIVER", "parent": "Chassis",
             "attributes": {"mfg-name": json.dumps("Another Maker"), "part-no": json.dumps("optic")}}]


def rfc8561(port: str, ghz: float, channel_mhz: float) -> Dict[str, Any]:
    """A radio carrier as RFC 8561 describes it: frequencies in kHz."""
    prefix = "ietf-microwave-radio-link:"
    return rule("/microwave-radio-link", {"ietf-interfaces:interfaces": {"interface": [
        {"name": port, "type": "iana-if-type:microwaveCarrierTermination", prefix + "tx-enabled": True,
         prefix + "tx-frequency": round(ghz * 1e6), prefix + "channel-separation": round(channel_mhz * 1000)}]}})


class Network:
    """TeraFlowSDN's records of a network, built from short descriptions."""

    def __init__(self) -> None:
        self.devices: List[Dict[str, Any]] = []
        self.links: List[Dict[str, Any]] = []
        self.optical_links: List[Dict[str, Any]] = []
        self.services: List[Dict[str, Any]] = []
        self.connections: List[Dict[str, Any]] = []

    def endpoint_id(self, port: str) -> Dict[str, Any]:
        """ "pe-1:eth1" """
        device = port.split(":", 1)[0]
        return {"device_id": {"device_uuid": {"uuid": uid("device", device)}}, "endpoint_uuid": {"uuid": uid("endpoint", port)},
                "topology_id": TOPOLOGY}

    def device(self, name: str, device_type: str, driver: Any = "DEVICEDRIVER_UNDEFINED", ports: Optional[Dict[str, str]] = None,
               rules: Sequence[Dict[str, Any]] = (), components: Sequence[Dict[str, Any]] = (),
               at: Optional[Tuple[float, float]] = None) -> Dict[str, Any]:
        """ports: name -> TeraFlowSDN's end point type"""
        where = {"gps_position": {"latitude": at[0], "longitude": at[1]}} if at else {}
        record = {
            "device_id": {"device_uuid": {"uuid": uid("device", name)}}, "name": name, "device_type": device_type,
            "device_drivers": [driver], "device_operational_status": "DEVICEOPERATIONALSTATUS_ENABLED", "controller_id": {},
            "components": list(components), "device_config": {"config_rules": [rule("_connect/address", "192.0.2.1"), *rules]},
            "device_endpoints": [{"endpoint_id": self.endpoint_id(f"{name}:{port}"), "name": port, "endpoint_type": kind,
                                  "endpoint_location": where, "capabilities": {}, "kpi_sample_types": []}
                                 for port, kind in (ports or {}).items()]}
        self.devices.append(record)
        return record

    def device_port(self, device: str, port: str, kind: str) -> None:
        """One more port of a device."""
        record = next(d for d in self.devices if d["name"] == device)
        record["device_endpoints"].append({"endpoint_id": self.endpoint_id(f"{device}:{port}"), "name": port, "endpoint_type": kind,
                                           "endpoint_location": {}, "capabilities": {}, "kpi_sample_types": []})

    def link(self, a: str, b: str, link_type: Any = "LINKTYPE_UNKNOWN", gbps: float = 0.0, both: bool = True) -> None:
        for one, other in ((a, b), (b, a)) if both else ((a, b),):
            name = f"{one.replace(':', '/')}=={other.replace(':', '/')}"
            self.links.append({
                "link_id": {"link_uuid": {"uuid": uid("link", name)}}, "name": name, "link_type": link_type,
                "link_endpoint_ids": [self.endpoint_id(one), self.endpoint_id(other)],
                "attributes": {"is_bidirectional": False, "total_capacity_gbps": gbps, "used_capacity_gbps": 0.0}})

    def optical_link(self, a: str, b: str, back_from: str, back_to: str, length: float = 0.0) -> None:
        """A fibre from port a to port b, and the one back between two other ports: TeraFlowSDN lists both apart from its links."""
        for one, other, peer, far in ((a, b, back_to, back_from), (back_from, back_to, b, a)):
            name = f"{one.replace(':', '/')}->{other.replace(':', '/')}"
            out, into, local, remote = (port.split(":")[1] for port in (one, other, peer, far))
            self.optical_links.append({
                "link_id": {"link_uuid": {"uuid": uid("optical-link", name)}}, "name": name,
                "link_endpoint_ids": [self.endpoint_id(one), self.endpoint_id(other)],
                "optical_details": {"length": length, "src_port": out, "dst_port": into, "local_peer_port": local, "remote_peer_port": remote,
                                    "used": False, "c_slots": {}, "l_slots": {}, "s_slots": {}}})

    def service(self, name: str, a: str, b: str, mbps: float = 0.0, path: Sequence[str] = (), latency_ms: float = 0.0,
                status: Any = "SERVICESTATUS_ACTIVE", service_type: str = "SERVICETYPE_L3NM") -> Dict[str, Any]:
        """path: the ports TeraFlowSDN's path computation went through, in and out of every device"""
        service_id = {"context_id": CONTEXT, "service_uuid": {"uuid": uid("service", name)}}
        constraints = [{"action": "CONSTRAINTACTION_SET", "endpoint_location": {"endpoint_id": self.endpoint_id(a), "location": {"region": "west"}}}]
        if mbps:
            constraints.append({"action": "CONSTRAINTACTION_SET", "sla_capacity": {"capacity_gbps": mbps / 1000}})
        if latency_ms:
            constraints.append({"action": "CONSTRAINTACTION_SET", "sla_latency": {"e2e_latency_ms": latency_ms}})
        record = {"service_id": service_id, "name": name, "service_type": service_type, "service_constraints": constraints,
                  "service_status": {"service_status": status}, "service_config": {"config_rules": []},
                  "service_endpoint_ids": [self.endpoint_id(a), self.endpoint_id(b)]}
        self.services.append(record)
        if path:
            self.connections.append({"connection_id": {"connection_uuid": {"uuid": uid("connection", name)}}, "service_id": service_id,
                                     "path_hops_endpoint_ids": [self.endpoint_id(p) for p in path], "sub_service_ids": [], "settings": {}})
        return record

    def descriptors(self) -> Dict[str, Any]:
        """The network as an offline descriptor file (TWIN_DESCRIPTORS)."""
        return {"devices": self.devices, "links": self.links, "optical_links": self.optical_links, "services": self.services,
                "connections": self.connections}

    def topology_details(self) -> Dict[str, Any]:
        bare = [{k: v for k, v in d.items() if k != "device_config"} for d in self.devices]     # it leaves the rules out
        return {"topology_id": TOPOLOGY, "name": "admin", "devices": bare, "links": self.links, "optical_links": self.optical_links}

    def rfc8345(self) -> List[Dict[str, Any]]:
        """TeraFlowSDN's libyang renderer: names only, as urn:tfs:<kind>:<name>, and no types."""
        names = {uid("endpoint", f"{d['name']}:{p['name']}"): (d["name"], p["name"]) for d in self.devices for p in d["device_endpoints"]}

        def end(endpoint_id: Dict[str, Any], side: str) -> Dict[str, str]:
            device, port = names[endpoint_id["endpoint_uuid"]["uuid"]]
            return {f"{side}-node": f"urn:tfs:node:{device}", f"{side}-tp": f"urn:tfs:tp:{port}"}
        return [{"ietf-network:networks": {"network": [{
            "network-id": "urn:tfs:network:admin",
            "node": [{"node-id": f"urn:tfs:node:{d['name']}", "ietf-l3-unicast-topology:l3-node-attributes": {"name": d["name"]}}
                     for d in self.devices],
            "ietf-network-topology:link": [{"link-id": f"urn:tfs:link:{lk['name']}", "source": end(lk["link_endpoint_ids"][0], "source"),
                                            "destination": end(lk["link_endpoint_ids"][1], "dest")} for lk in self.links]}]}}]


def operator_network() -> Network:
    """
    Two sites on an IP core with two ways through it, and everything else an operator may have:

      dc-west - radio-1 ~ radio-2 - pe-west - p-north - pe-east - mw-1 ~ mw-2 - campus-east
                                       \\- p-south - tp-1 = tp-2 -/ |  \\- cable-1 (coax)
                                                                  olt-1 - ont-1, ont-2 (PON)
      beacon-1, of a type nobody knows, hangs on p-north.
    """
    net = Network()
    router = {"components": inventory("Halden Networks", "HR-900")}
    net.device("dc-west", "emu-datacenter", ports={"eth1": "copper"})
    net.device("campus-east", "emu-datacenter", ports={"eth1": "copper"})
    for name, port, peer in (("radio-1", "eth1", "dc-west"), ("radio-2", "eth1", "pe-west")):
        net.device(name, "ceragon-wireless", "DEVICEDRIVER_CERAGON", {"rf-sector-1": "radio-e-band", port: "ethernet-10g"},
                   rules=[rule("/device/hardware_info", {"vendor": "Ceragon", "model": "IP-50E", "node_name": name})])
    net.device("pe-west", "packet-router", "DEVICEDRIVER_OPENCONFIG", {p: "copper/internal" for p in ("acc", "n", "s")}, **router)
    net.device("p-north", "packet-router", "DEVICEDRIVER_OPENCONFIG", {p: "copper/internal" for p in ("w", "e", "x")}, **router)
    net.device("p-south", "packet-router", "DEVICEDRIVER_OPENCONFIG", {p: "copper/internal" for p in ("w", "e")}, **router)
    net.device("pe-east", "packet-router", "DEVICEDRIVER_OPENCONFIG",
               {"n": "copper/internal", "s": "copper/internal", "mw": "copper", "pon": "optical", "cable": "coax"}, **router)
    net.device("tp-1", "emu-optical-transponder", ports={"client": "optical", "line": "optical"})
    net.device("tp-2", "emu-optical-transponder", ports={"client": "optical", "line": "optical"})
    for name, at in (("mw-1", (46.0000, 8.0000)), ("mw-2", (46.0500, 8.0500))):
        net.device(name, "microwave-radio-system", "DEVICEDRIVER_ONF_TR_532", {"eth1": "copper", "air": "microwave"},
                   rules=[rule("/device/hardware_info", {"vendor": "Skylark Radio", "model": "SR-18"}), rfc8561("air", 18.2, 56)], at=at)
    net.device("olt-1", "optical-olt", "DEVICEDRIVER_NCE", {"up": "optical", "pon-1": "optical"})
    net.device("ont-1", "optical-ont", "DEVICEDRIVER_NCE", {"pon": "optical", "lan": "copper"})
    net.device("ont-2", "optical-ont", "DEVICEDRIVER_NCE", {"pon": "optical", "lan": "copper"})
    net.device("cable-1", "client", "DEVICEDRIVER_RESTCONF_OPENCONFIG", {"wan": "coax", "lan": "copper"})
    net.device("beacon-1", "timing-beacon", ports={"eth1": "port-dataplane"})

    net.link("dc-west:eth1", "radio-1:eth1")
    net.link("radio-1:rf-sector-1", "radio-2:rf-sector-1")
    net.link("radio-2:eth1", "pe-west:acc", "LINKTYPE_COPPER", 10)
    net.link("pe-west:n", "p-north:w", "LINKTYPE_FIBER", 10)
    net.link("p-north:e", "pe-east:n", "LINKTYPE_FIBER", 10)
    net.link("pe-west:s", "p-south:w", "LINKTYPE_FIBER", 10)
    net.link("p-south:e", "tp-1:client", "LINKTYPE_FIBER", 10)
    net.link("tp-1:line", "tp-2:line", gbps=100)
    net.link("tp-2:client", "pe-east:s", "LINKTYPE_FIBER", 10)
    net.link("pe-east:mw", "mw-1:eth1", "LINKTYPE_COPPER", 1)
    net.link("mw-1:air", "mw-2:air", "LINKTYPE_RADIO")
    net.link("mw-2:eth1", "campus-east:eth1", "LINKTYPE_COPPER", 1)
    net.link("pe-east:pon", "olt-1:up", "LINKTYPE_FIBER", 10)
    net.link("olt-1:pon-1", "ont-1:pon")
    net.link("olt-1:pon-1", "ont-2:pon")
    net.link("pe-east:cable", "cable-1:wan")
    net.link("beacon-1:eth1", "p-north:x")

    west = ["dc-west:eth1", "radio-1:eth1", "radio-1:rf-sector-1", "radio-2:rf-sector-1", "radio-2:eth1", "pe-west:acc"]
    north = ["pe-west:n", "p-north:w", "p-north:e", "pe-east:n"]
    south = ["pe-west:s", "p-south:w", "p-south:e", "tp-1:client", "tp-1:line", "tp-2:line", "tp-2:client", "pe-east:s"]
    east = ["pe-east:mw", "mw-1:eth1", "mw-1:air", "mw-2:air", "mw-2:eth1", "campus-east:eth1"]
    net.service("cam-1", "dc-west:eth1", "campus-east:eth1", 150, west + north + east, latency_ms=5)
    net.service("backup", "dc-west:eth1", "campus-east:eth1", 50, west + south + east)
    net.service("home-1", "dc-west:eth1", "ont-1:lan", 100, west + north + ["pe-east:pon", "olt-1:up", "olt-1:pon-1", "ont-1:pon"])
    net.service("upload-2", "ont-2:lan", "dc-west:eth1", 40)                   # no path in TeraFlowSDN
    net.service("tv", "dc-west:eth1", "cable-1:lan", 60)
    net.service("planned-1", "dc-west:eth1", "campus-east:eth1", 500, status="SERVICESTATUS_PLANNED")
    net.service("no-rate", "dc-west:eth1", "campus-east:eth1")
    return net


# What the operator of the invented network knows and TeraFlowSDN does not hold
SITE_PLAN = {
    "design_rain_mmh": 0,
    "links": {"radio-1|radio-2": {"distance_m": 1500},
              "pe-west|p-north": {"length_m": 60000}, "p-north|pe-east": {"length_m": 45000},
              "pe-west|p-south": {"length_m": 120000}, "tp-1|tp-2": {"length_m": 95000},
              "olt-1|ont-1": {"length_m": 8000}, "olt-1|ont-2": {"length_m": 8000}}}


class FakeTfs:
    """The network behind TeraFlowSDN's northbound routes, on 127.0.0.1 unless told otherwise."""

    def __init__(self, network: Optional[Network] = None, host: str = "127.0.0.1", port: int = 0):
        self.network = network or operator_network()
        self.requests: List[Tuple[str, str]] = []       # (method, path), in order
        self.silent = False                             # answer 503 to everything, as a controller that restarts
        self.lacks = ""                                 # answer 404 to the paths that end like this
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append((self.command, unquote(self.path)))
                path = unquote(self.path).rstrip("/")
                body = None if fake.silent or (fake.lacks and path.endswith(fake.lacks)) else fake.reply(path)
                status = 503 if fake.silent else (404 if body is None else 200)
                data = json.dumps(body if body is not None else {"error": "not found"}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_PUT = do_POST = do_DELETE = do_PATCH = answer       # noqa: N815

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def reply(self, path: str) -> Any:
        net, context = self.network, "/tfs-api/context/"
        fixed = {"/tfs-api/contexts": {"contexts": [{"context_id": CONTEXT, "name": "admin"}]},
                 "/tfs-api/context/admin/topology_details/admin": net.topology_details(),
                 "/tfs-api/devices": {"devices": net.devices}, "/tfs-api/links": {"links": net.links},
                 "/restconf/data/ietf-network:networks": net.rfc8345()}
        if path in fixed:
            return fixed[path]
        if path.startswith("/tfs-api/device/"):
            ref = path[len("/tfs-api/device/"):]
            return next((d for d in net.devices if ref in (d["name"], d["device_id"]["device_uuid"]["uuid"])), None)
        if path.startswith(context) and path.endswith("/services"):
            return {"services": net.services}
        if path.startswith(context) and path.endswith("/connections"):
            ref = path.split("/service/", 1)[1][:-len("/connections")]
            return {"connections": [c for c in net.connections if c["service_id"]["service_uuid"]["uuid"] in (ref, uid("service", ref))]}
        return None

    def methods(self) -> List[str]:
        return sorted({method for method, _ in self.requests})

    def __enter__(self) -> "FakeTfs":
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument("--site-plan", action="store_true", help="print the site plan of the invented network and stop")
    args = parser.parse_args()
    if args.site_plan:
        print(json.dumps(SITE_PLAN, indent=1))
        raise SystemExit
    print(f"An invented operator network in TeraFlowSDN's shapes on http://{args.host}:{args.port}", flush=True)
    FakeTfs(host=args.host, port=args.port).httpd.serve_forever()
