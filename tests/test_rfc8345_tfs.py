"""
The twin reads TeraFlowSDN's RFC 8345 reply as TeraFlowSDN sends it, and falls back to offline
descriptors only when asked to.

The fixtures follow TeraFlowSDN's libyang renderer for ietf-network: a JSON list with one
ietf-network:networks document per context and topology; identifiers written as
urn:tfs:<kind>:<name>; a node's name in its L3 attributes; a termination point only for an
interface with an IP address (addresses left out here), so a radio sector shows only at link ends.
All names are made up.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import tfs_digital_twin_api as twin_api  # noqa: E402
from rfc8345_import import to_twin_topology  # noqa: E402
from tfs_api_client import TfsApiClient  # noqa: E402

NETWORKS_PATH = "/restconf/data/ietf-network:networks/"
NETWORK_TYPES = {"ietf-l3-unicast-topology:l3-unicast-topology": {}, "ietf-l3-isis-topology:isis-topology": {}}


def _doc(*networks):
    return {"ietf-network:networks": {"network": list(networks)}}


def _network(name, nodes=(), links=()):
    net = {"network-id": f"urn:tfs:network:{name}", "network-types": NETWORK_TYPES}
    if nodes:
        net["node"] = list(nodes)
    if links:
        net["ietf-network-topology:link"] = list(links)
    return net


def _node(name, *ip_interfaces):
    node = {"node-id": f"urn:tfs:node:{name}", "ietf-l3-unicast-topology:l3-node-attributes": {"name": name}}
    if ip_interfaces:
        node["ietf-network-topology:termination-point"] = [
            {"tp-id": f"urn:tfs:tp:{ifname}",
             "ietf-l3-unicast-topology:l3-termination-point-attributes": {"interface-name": ifname}}
            for ifname in ip_interfaces]
    return node


def _link(a, a_tp, b, b_tp):
    return {"link-id": f"urn:tfs:link:{a}=={b}",
            "source": {"source-node": f"urn:tfs:node:{a}", "source-tp": f"urn:tfs:tp:{a_tp}"},
            "destination": {"dest-node": f"urn:tfs:node:{b}", "dest-tp": f"urn:tfs:tp:{b_tp}"}}


# A controller with one context and its default topology, and no devices yet
EMPTY_TFS = [_doc(_network("admin"))]

ADMIN = _network(
    "admin",
    nodes=[_node("pe-1", "eth1"), _node("mw-a", "eth1"), _node("mw-b"), _node("pe-2", "eth1")],
    links=[
        _link("pe-1", "eth1", "mw-a", "eth1"),
        _link("mw-a", "rf-sector-1", "mw-b", "rf-sector-1"),
        _link("mw-b", "rf-sector-1", "mw-a", "rf-sector-1"),   # the reverse, as a second link
        _link("mw-b", "eth1", "pe-2", "eth1"),
        _link("pe-2", "eth2", "core-x", "eth1"),   # a device outside this topology
    ])
OTHER = _network("inter-domain", nodes=[_node("abstract-1")])
POPULATED_TFS = [_doc(OTHER), _doc(ADMIN)]

DESCRIPTORS = {"devices": [{"device_id": {"device_uuid": {"uuid": "demo-radio"}}, "name": "demo-radio",
                            "device_type": "ceragon-wireless"}], "links": []}


# The same kind of network as TeraFlowSDN's TFS API gives it: uuids for devices and endpoints, names
# beside them, enums by name, and links that name their ends by endpoint uuid.
def _uid(kind, name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"twin-test/{kind}/{name}"))


def _endpoint_id(device, port):
    return {"device_id": {"device_uuid": {"uuid": _uid("device", device)}},
            "endpoint_uuid": {"uuid": _uid("endpoint", f"{device}/{port}")}}


def _tfs_device(name, device_type, driver, *ports):
    return {"device_id": {"device_uuid": {"uuid": _uid("device", name)}}, "name": name,
            "device_type": device_type, "device_drivers": [driver],
            "device_operational_status": "DEVICEOPERATIONALSTATUS_ENABLED",
            "device_endpoints": [{"endpoint_id": _endpoint_id(name, port), "name": port} for port in ports],
            "device_config": {"config_rules": []}}


def _tfs_link(a, a_port, b, b_port):
    name = f"{a}/{a_port}=={b}/{b_port}"
    return {"link_id": {"link_uuid": {"uuid": _uid("link", name)}}, "name": name,
            "link_endpoint_ids": [_endpoint_id(a, a_port), _endpoint_id(b, b_port)],
            "attributes": {"is_bidirectional": True, "total_capacity_gbps": 0.0, "used_capacity_gbps": 0.0}}


TOPOLOGY_ID = {"context_id": {"context_uuid": {"uuid": _uid("context", "admin")}},
               "topology_uuid": {"uuid": _uid("topology", "admin")}}
TOPOLOGY_DETAILS = {
    "topology_id": TOPOLOGY_ID, "name": "admin",
    "devices": [_tfs_device("pe-1", "packet-router", "DEVICEDRIVER_OPENCONFIG", "eth1"),
                _tfs_device("mw-a", "ceragon-wireless", "DEVICEDRIVER_CERAGON", "eth1", "rf-sector-1"),
                _tfs_device("mw-b", "emu-packet-router", "DEVICEDRIVER_UNDEFINED", "eth1", "rf-sector-1"),
                _tfs_device("pe-2", "packet-router", "DEVICEDRIVER_OPENCONFIG", "eth1")],
    "links": [_tfs_link("pe-1", "eth1", "mw-a", "eth1"),
              _tfs_link("mw-a", "rf-sector-1", "mw-b", "rf-sector-1"),
              _tfs_link("mw-b", "eth1", "pe-2", "eth1")],
}
# .../topology/admin answers with ids only
TOPOLOGY_IDS = {"topology_id": TOPOLOGY_ID, "name": "admin",
                "device_ids": [d["device_id"] for d in TOPOLOGY_DETAILS["devices"]],
                "link_ids": [link["link_id"] for link in TOPOLOGY_DETAILS["links"]]}
DETAILS_PATH = "/tfs-api/context/admin/topology_details/admin"


class TestTfsReplyShapes(unittest.TestCase):
    def test_empty_controller_is_an_empty_topology(self):
        self.assertEqual(to_twin_topology(EMPTY_TFS), ([], []))

    def test_populated_controller(self):
        devices, links = to_twin_topology(POPULATED_TFS)
        self.assertEqual([d["uuid"] for d in devices], ["mw-a", "mw-b", "pe-1", "pe-2"])  # admin, plain names
        self.assertEqual([d["name"] for d in devices], ["mw-a", "mw-b", "pe-1", "pe-2"])
        radios = {d["uuid"] for d in devices if d["is_ceragon"]}
        self.assertEqual(radios, {"mw-a", "mw-b"})   # mw-b has no termination point: from its link ends
        self.assertEqual(next(d for d in devices if d["uuid"] == "mw-a")["endpoints"][0]["name"], "eth1")
        self.assertEqual(len(links), 3)                     # reverse duplicate and outside link dropped
        radio = next(l for l in links if l["is_wireless"])
        self.assertEqual((radio["uuid"], radio["src_uuid"], radio["dst_uuid"]), ("mw-a==mw-b", "mw-a", "mw-b"))
        self.assertEqual((radio["src_endpoint"], radio["delay"]), ("rf-sector-1", "0.5ms"))
        self.assertEqual({l["capacity_source"] for l in links}, {"default"})   # no TE attributes in this reply
        wired = [l for l in links if not l["is_wireless"]]
        self.assertEqual({(l["src_uuid"], l["dst_uuid"]) for l in wired}, {("pe-1", "mw-a"), ("mw-b", "pe-2")})
        for link in links:   # links point at the devices as listed
            self.assertEqual(devices[link["src_index"]]["uuid"], link["src_uuid"])
            self.assertEqual(devices[link["dst_index"]]["uuid"], link["dst_uuid"])

    def test_rfc8040_document_reads_the_same(self):
        self.assertEqual(to_twin_topology(_doc(OTHER, ADMIN)), to_twin_topology(POPULATED_TFS))

    def test_choosing_the_network(self):
        for network_id in ("inter-domain", "urn:tfs:network:inter-domain"):
            devices, _ = to_twin_topology(POPULATED_TFS, network_id=network_id)
            self.assertEqual([d["uuid"] for d in devices], ["abstract-1"])
        with self.assertRaises(ValueError):
            to_twin_topology(POPULATED_TFS, network_id="missing")
        devices, _ = to_twin_topology([_doc(OTHER)])        # no admin topology: the first network
        self.assertEqual([d["uuid"] for d in devices], ["abstract-1"])

    def test_a_cable_to_a_radio_is_a_cable_whatever_the_names_say(self):
        # Two hops in a row: the radios on the middle mast (radio-2, radio-3) are joined by a cable
        relay = _network("admin", nodes=[_node(n) for n in ("pe-1", "radio-1", "radio-2", "radio-3", "radio-4")], links=[
            _link("pe-1", "eth1", "radio-1", "eth1"), _link("radio-1", "rf-sector-1", "radio-2", "rf-sector-1"),
            _link("radio-2", "eth1", "radio-3", "eth1"), _link("radio-3", "rf-sector-2", "radio-4", "port-9")])
        devices, links = to_twin_topology([_doc(relay)])
        self.assertEqual({(l["src_uuid"], l["dst_uuid"]) for l in links if l["is_wireless"]},
                         {("radio-1", "radio-2"), ("radio-3", "radio-4")})   # any sector, at either end
        self.assertEqual({d["uuid"] for d in devices if d["is_ceragon"]}, {"radio-1", "radio-2", "radio-3"})

    def test_a_link_name_counts_when_no_radio_sector_shows(self):
        net = _network("admin", nodes=[_node("a"), _node("b")], links=[{**_link("a", "p1", "b", "p2"), "link-id": "mmwave-7"}])
        self.assertTrue(to_twin_topology([_doc(net)])[1][0]["is_wireless"])

    def test_link_ends_may_name_their_nodes_plainly(self):
        link = {"link-id": "l1", "source": {"source-node": "a", "source-tp": "p1"}, "destination": {"dest-node": "b", "dest-tp": "p2"}}
        _, links = to_twin_topology([_doc(_network("admin", nodes=[_node("a"), _node("b")], links=[link]))])
        self.assertEqual([(l["src_uuid"], l["dst_uuid"]) for l in links], [("a", "b")])

    def test_malformed_lists_are_rejected(self):
        for net in ({"network-id": "admin", "node": {"node-id": "a"}},
                    {"network-id": "admin", "node": [["a"]]},
                    {"network-id": "admin", "ietf-network-topology:link": "a==b"}):
            with self.assertRaises(ValueError):
                to_twin_topology([_doc(net)])


class _StubNbi:
    """A local stand-in for TeraFlowSDN's NBI: fixed replies by path, and the paths asked for."""

    def __init__(self, routes, default=(404, {"error": "not found"})):
        self.routes, self.default, self.paths = routes, default, []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                stub.paths.append(self.path)
                status, body = stub.routes.get(self.path, stub.default)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _client(url, descriptors=None):
    with mock.patch.dict(os.environ):
        os.environ.pop("TERAFLOW_URL", None)
        return TfsApiClient(rest_url=url, timeout=5, descriptor_fallback_path=descriptors)


class TestTwinSyncFromTfs(unittest.TestCase):
    def setUp(self):
        self._source = twin_api.TOPOLOGY_SOURCE
        twin_api.TOPOLOGY_SOURCE = "rfc8345"
        self._tmp = tempfile.TemporaryDirectory()
        self.descriptors = os.path.join(self._tmp.name, "descriptors.json")
        with open(self.descriptors, "w", encoding="utf-8") as f:
            json.dump(DESCRIPTORS, f)

    def tearDown(self):
        twin_api.TOPOLOGY_SOURCE = self._source
        self._tmp.cleanup()

    def _twin(self, client):
        return twin_api.NetworkDigitalTwinInstance("t1", "test", "unit", client)

    def test_populated_controller_and_plain_names_toward_the_tfs_api(self):
        with _StubNbi({NETWORKS_PATH: (200, POPULATED_TFS)}) as nbi:
            res = self._twin(_client(nbi.url)).sync_from_physical()
        self.assertEqual((res["topology_source"], res["nodes_count"], res["links_count"]), ("rfc8345", 4, 3))
        self.assertIn("/tfs-api/device/mw-a", nbi.paths)          # telemetry asked by TFS device name
        self.assertFalse([p for p in nbi.paths if "urn:" in p])
        self.assertEqual([p for p in nbi.paths if "/topology" in p], [DETAILS_PATH])   # for the optical links; no fallback to the TFS API

    def test_empty_controller_never_brings_in_the_descriptors(self):
        with _StubNbi({NETWORKS_PATH: (200, EMPTY_TFS)}) as nbi:
            twin = self._twin(_client(nbi.url, descriptors=self.descriptors))   # fallback switched on
            res = twin.sync_from_physical()
        self.assertEqual((res["topology_source"], res["nodes_count"]), ("rfc8345", 0))
        self.assertEqual(twin.state, twin_api.NDTIState.SYNCHRONIZED)

    def test_controller_down_without_descriptors_leaves_the_twin_unsynchronized(self):
        with _StubNbi({}, default=(503, {"error": "unavailable"})) as nbi:
            twin = self._twin(_client(nbi.url))
            with self.assertRaises(RuntimeError):
                twin.sync_from_physical()
        self.assertEqual(twin.state, twin_api.NDTIState.INITIALIZING)
        self.assertEqual(twin.topology_source, "none")
        self.assertEqual(twin.topology_shadow, {})

    def test_http_callers_hear_why_a_sync_failed_and_how_old_the_topology_is(self):
        routes = {NETWORKS_PATH: (200, POPULATED_TFS)}
        handler = twin_api.DigitalTwinHttpHandler
        with _StubNbi(routes, default=(503, {"error": "unavailable"})) as nbi, \
                mock.patch.object(handler, "ndti_manager", {}), mock.patch.object(handler, "log_message", lambda *a: None), \
                mock.patch.object(handler, "tfs_client", _client(nbi.url)):
            twin = handler.ndti_manager[handler.default_ndti_id] = self._twin(_client(nbi.url))
            httpd = HTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)

            def call(path, post=True):
                req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}{path}", data=b"{}" if post else None)
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.load(resp)
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code, json.load(e)

            self.assertEqual(call("/api/v1/dti/sync")[0], 200)
            synced_at = twin.last_sync_time
            self.assertIsNone(call("/healthz", post=False)[1]["last_sync_error"])
            routes.clear()                                                   # TeraFlowSDN goes away
            for path in ("/api/v1/dti/sync", "/api/v1/dti/instances"):
                status, body = call(path)
                self.assertEqual(status, 502)
                self.assertIn("HTTP 503", body["error"])
            health = call("/healthz", post=False)[1]
            self.assertIn("HTTP 503", health["last_sync_error"])
            self.assertEqual((health["topology_source"], health["last_sync_timestamp"]), ("rfc8345", synced_at))
            self.assertEqual(len(twin.topology_shadow["nodes"]), 4)          # it keeps what it had
            routes[NETWORKS_PATH] = (200, EMPTY_TFS)                         # and takes the live network again
            self.assertEqual(call("/api/v1/dti/sync")[1]["nodes_count"], 0)
            self.assertIsNone(call("/healthz", post=False)[1]["last_sync_error"])

    def test_controller_down_with_descriptors_says_so(self):
        with _StubNbi({}, default=(503, {"error": "unavailable"})) as nbi:
            res = self._twin(_client(nbi.url, descriptors=self.descriptors)).sync_from_physical()
        self.assertEqual((res["topology_source"], res["nodes_count"]), ("descriptors", 1))
        self.assertFalse([p for p in nbi.paths if "/device/" in p])          # a silent controller costs no timeout per device


class TestTfsApiReader(unittest.TestCase):
    """The TFS-API reader, the twin's fallback from RFC 8345, sees a populated controller."""

    def setUp(self):
        self._source = twin_api.TOPOLOGY_SOURCE

    def tearDown(self):
        twin_api.TOPOLOGY_SOURCE = self._source

    def test_devices_and_links_from_topology_details(self):
        routes = {DETAILS_PATH: (200, TOPOLOGY_DETAILS), "/tfs-api/context/admin/topology/admin": (200, TOPOLOGY_IDS)}
        with _StubNbi(routes) as nbi:
            devices, links = _client(nbi.url).get_topology_model()
        self.assertEqual([d["name"] for d in devices], ["mw-a", "mw-b", "pe-1", "pe-2"])
        # mw-a by type and driver, mw-b only by its radio sector port
        self.assertEqual({d["name"] for d in devices if d["is_ceragon"]}, {"mw-a", "mw-b"})
        names = {d["uuid"]: d["name"] for d in devices}
        self.assertEqual({(names[l["src_uuid"]], names[l["dst_uuid"]]) for l in links},
                         {("pe-1", "mw-a"), ("mw-a", "mw-b"), ("mw-b", "pe-2")})
        radio = [l for l in links if l["is_wireless"]]
        self.assertEqual([(l["src_endpoint"], l["dst_endpoint"]) for l in radio], [("rf-sector-1", "rf-sector-1")])
        self.assertEqual(nbi.paths, [DETAILS_PATH])

    def _read(self, devices, links):
        with _StubNbi({DETAILS_PATH: (200, {"devices": devices, "links": links})}) as nbi:
            return _client(nbi.url).get_topology_model()

    def test_a_radio_is_known_by_its_type_or_its_driver_alone(self):
        devices, _ = self._read([_tfs_device("by-type", "ceragon-wireless", "DEVICEDRIVER_UNDEFINED", "eth1"),
                                 _tfs_device("by-driver", "packet-router", "DEVICEDRIVER_CERAGON", "eth1"),
                                 _tfs_device("router", "packet-router", "DEVICEDRIVER_OPENCONFIG", "eth1")], [])
        self.assertEqual({d["name"] for d in devices if d["is_ceragon"]}, {"by-type", "by-driver"})

    def test_cables_names_and_reverse_links(self):
        radio = lambda n: _tfs_device(n, "ceragon-wireless", "DEVICEDRIVER_CERAGON", "eth1", "rf-sector-1")  # noqa: E731
        router = lambda n: _tfs_device(n, "packet-router", "DEVICEDRIVER_OPENCONFIG", "p1", "p2")  # noqa: E731
        _, links = self._read([radio("ceragon-1"), radio("ceragon-2"), router("r1"), router("r2")], [
            _tfs_link("ceragon-1", "eth1", "ceragon-2", "eth1"), _tfs_link("ceragon-1", "rf-sector-1", "ceragon-2", "rf-sector-1"),
            _tfs_link("ceragon-2", "rf-sector-1", "ceragon-1", "rf-sector-1"),                   # the reverse, as a second link
            _tfs_link("r1", "p1", "r2", "p1"), {**_tfs_link("r1", "p2", "r2", "p2"), "name": "mmwave-7"}])
        self.assertEqual([(l["name"], l["is_wireless"]) for l in links],
                         [("ceragon-1/eth1==ceragon-2/eth1", False), ("ceragon-1/rf-sector-1==ceragon-2/rf-sector-1", True),
                          ("r1/p1==r2/p1", False), ("mmwave-7", True)])

    def test_links_that_name_no_ports_stay_apart(self):
        ends = [{"device_id": _endpoint_id(d, "p1")["device_id"]} for d in ("r1", "r2")]
        _, links = self._read([_tfs_device(d, "packet-router", "DEVICEDRIVER_OPENCONFIG", "p1") for d in ("r1", "r2")],
                              [{"name": name, "link_endpoint_ids": ends} for name in ("first", "second")])
        self.assertEqual([l["name"] for l in links], ["first", "second"])    # nothing says they are one link

    def test_rfc8345_failure_falls_back_to_the_live_controller(self):
        twin_api.TOPOLOGY_SOURCE = "rfc8345"
        routes = {NETWORKS_PATH: (500, {"error": "renderer failed"}), DETAILS_PATH: (200, TOPOLOGY_DETAILS)}
        with _StubNbi(routes) as nbi:
            res = twin_api.NetworkDigitalTwinInstance("t1", "test", "unit", _client(nbi.url)).sync_from_physical()
        self.assertEqual((res["topology_source"], res["nodes_count"], res["links_count"]), ("tfs-api", 4, 3))


class TestDescriptorFallbackIsOptIn(unittest.TestCase):
    def test_only_a_named_file(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("TWIN_DESCRIPTORS", None)
            self.assertIsNone(twin_api.offline_descriptors_path())   # the bundled file is not picked up unasked
            os.environ["TWIN_DESCRIPTORS"] = " descriptors.json "
            self.assertEqual(twin_api.offline_descriptors_path(), "descriptors.json")

    def test_server_arms_the_fallback_only_when_asked(self):
        armed = []

        class Client:
            def __init__(self, rest_url, descriptor_fallback_path=None):
                armed.append(descriptor_fallback_path)

            def get_rfc8345_networks(self):
                raise RuntimeError("down")

            def get_topology_model(self):
                raise RuntimeError("down")

        class Server:
            def __init__(self, *args):
                pass

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        handler = twin_api.DigitalTwinHttpHandler
        with mock.patch.object(twin_api, "TfsApiClient", Client), \
                mock.patch.object(twin_api, "ThreadingHTTPServer", Server), \
                mock.patch.object(handler, "ndti_manager", {}), \
                mock.patch.object(handler, "tfs_client", None), \
                mock.patch.dict(os.environ):
            os.environ.pop("TWIN_DESCRIPTORS", None)
            twin_api.run_digital_twin_server(port=0)
            os.environ["TWIN_DESCRIPTORS"] = "descriptors.json"
            twin_api.run_digital_twin_server(port=0)
            state = handler.ndti_manager[handler.default_ndti_id].state
        self.assertEqual(armed, [None, "descriptors.json"])
        self.assertEqual(state, twin_api.NDTIState.INITIALIZING)   # started, unsynchronized


if __name__ == "__main__":
    unittest.main()
