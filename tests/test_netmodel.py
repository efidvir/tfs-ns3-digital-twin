"""
The neutral model: what TeraFlowSDN holds, from any vendor, read both ways (its own API and
RFC 8345), and written as an NS-3 scenario. The controller is tests/fake_tfs.py: an invented
operator network in TeraFlowSDN's own shapes.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "tests")]

from fake_ns3 import FakeNs3  # noqa: E402
from fake_tfs import SITE_PLAN, FakeTfs, Network as TfsNetwork, inventory, operator_network, rfc8561, rule  # noqa: E402
from netmodel import kinds, radio  # noqa: E402
from netmodel.equipment import Equipment, OUR_FOLDER, product_name  # noqa: E402
from netmodel.model import KINDS, Node, unique_names  # noqa: E402
from netmodel.plan import SitePlan  # noqa: E402
from netmodel.reader import read_network, read_services  # noqa: E402
from netmodel.records import TfsRecords  # noqa: E402
from netmodel.report import link_results, service_results  # noqa: E402
from netmodel.scenario import RADIO_OPTIONS, Conditions, plan_timing, too_much_traffic, write  # noqa: E402
from tfs_api_client import TfsApiClient  # noqa: E402
from tfs_digital_twin_api import NetworkDigitalTwinInstance  # noqa: E402

# TeraFlowSDN's device types (src/common/DeviceTypes.py) and the kind each one is
DEVICE_TYPES = {
    "network": "site", "emu-client": "site", "emu-computer": "site", "emu-datacenter": "site", "emu-virtual-machine": "site",
    "emu-ip-sdn-controller": "controller", "emu-microwave-radio-system": "radio", "emu-open-line-system": "optical",
    "emu-optical-roadm": "optical", "emu-optical-transponder": "optical", "emu-optical-openroadm": "optical",
    "emu-optical-splitter": "optical", "emu-p4-switch": "switch", "emu-packet-firewall": "firewall",
    "emu-packet-radio-router": "radio", "emu-packet-router": "router", "emu-packet-switch": "switch", "emu-xr-constellation": "optical",
    "oran-du": "site", "oran-cu": "site", "oran-cn": "site", "client": "site", "datacenter": "site", "ip-sdn-controller": "controller",
    "nce": "controller", "microwave-radio-system": "radio", "open-line-system": "optical", "optical-olt": "olt", "optical-ont": "ont",
    "optical-fgotn": "optical", "optical-roadm": "optical", "optical-transponder": "optical", "p4-switch": "switch",
    "packet-firewall": "firewall", "packet-pop": "router", "packet-radio-router": "radio", "packet-router": "router",
    "packet-switch": "switch", "xr-constellation": "optical", "smartnic": "switch", "qkd-node": "optical", "openroadm": "optical",
    "morpheus": "site", "openflow-ryu-controller": "controller", "dscm": "optical", "ceragon-wireless": "radio",
    "teraflowsdn": "controller", "ietf-slice": "controller"}
# and its drivers, in the order of the enum in proto/context.proto
DRIVERS = ("UNDEFINED OPENCONFIG TRANSPORT_API P4 IETF_NETWORK_TOPOLOGY ONF_TR_532 XR IETF_L2VPN GNMI_OPENCONFIG OPTICAL_TFS IETF_ACTN OC "
           "QKD IETF_L3VPN IETF_SLICE NCE SMARTNIC MORPHEUS RYU GNMI_NOKIA_SRLINUX OPENROADM RESTCONF_OPENCONFIG CERAGON").split()


def read(network, plan=None, source="tfs-api", equipment=None, services=True, lacks=""):
    """The network as the twin reads it from a controller that holds `network`."""
    with FakeTfs(network) as tfs, mock.patch.dict(os.environ):
        os.environ.pop("TERAFLOW_URL", None)
        client = TfsApiClient(rest_url=tfs.url, timeout=5)
        tfs.lacks = lacks
        if source == "rfc8345":
            topology = NetworkDigitalTwinInstance("t", "test", "unit", client)._rfc8345_topology()
        else:
            topology = dict(zip(("nodes", "links"), client.get_topology_model()))
        records, plan = TfsRecords(client, strict=True), SitePlan(plan)
        net = read_network(topology, records, plan, equipment, source=source, synced_at=1.0)
        if services:
            read_services(net, records.services(), records, plan)
        assert tfs.methods() == ["GET"]
    return net


def simulate(net, rain=0):
    """(the services' results by name, the links' by their ends), with the arithmetic of the fake engine"""
    scenario = write(net, Conditions(rain_mmh=rain))
    report = FakeNs3().run(scenario.text)
    assert not report["errors"], report["errors"]
    return ({s["service"]: s for s in service_results(scenario, report)}, {(lk["from"], lk["to"]): lk for lk in link_results(scenario, report)})


def assumed(net, about):
    return [a.assumed for a in net.assumptions if a.about == about]


def lines(text, word):
    return [line for line in text.splitlines() if line.startswith(word + " ")]


def pair(a_type="emu-datacenter", b_type="emu-datacenter", a_port="port", b_port="port", link_type="LINKTYPE_UNKNOWN", gbps=0.0, **names):
    """Two devices and a link."""
    net = TfsNetwork()
    net.device("a", a_type, ports={names.get("a_name", "p1"): a_port})
    net.device("b", b_type, ports={names.get("b_name", "p1"): b_port})
    net.link(f"a:{names.get('a_name', 'p1')}", f"b:{names.get('b_name', 'p1')}", link_type, gbps)
    return net


def only_link(net):
    link, = net.links.values()
    return link


class KindsTests(unittest.TestCase):
    def test_every_device_type_of_teraflowsdn_has_its_kind(self):
        net = TfsNetwork()
        for i, tfs_type in enumerate(DEVICE_TYPES):
            net.device(f"d{i}", tfs_type)
        read_back = read(net)
        self.assertEqual({n.tfs_type: n.kind for n in read_back.nodes.values()}, DEVICE_TYPES)
        self.assertLessEqual(set(DEVICE_TYPES.values()) | {"other"}, set(KINDS))

    def test_every_driver_of_teraflowsdn_has_a_kind_when_the_type_says_nothing(self):
        self.assertEqual([name for name, _ in kinds.DRIVERS], [f"DEVICEDRIVER_{d}" for d in DRIVERS])
        for number, driver in enumerate(DRIVERS):
            kind = kinds.kind_of("a-new-type", [kinds.driver_name(number)])
            self.assertEqual(kind, kinds.kind_of(None, [f"DEVICEDRIVER_{driver}"]))
            self.assertIn(kind, KINDS if driver != "UNDEFINED" else (None,), driver)       # UNDEFINED is the emulated driver
        self.assertEqual([kinds.KIND_OF_DRIVER[f"DEVICEDRIVER_{d}"] for d in ("CERAGON", "ONF_TR_532", "OPENCONFIG", "OPENROADM")],
                         ["radio", "radio", "router", "optical"])

    def test_the_type_wins_over_the_driver_and_a_radio_port_over_both(self):
        net = TfsNetwork()
        net.device("olt", "optical-olt", "DEVICEDRIVER_OPENCONFIG")
        net.device("by-driver", "packet-router", "DEVICEDRIVER_CERAGON")
        net.device("by-port", "emu-packet-router", ports={"rf-sector-1": "radio-v-band"})
        self.assertEqual({n.name: n.kind for n in read(net).nodes.values()}, {"olt": "olt", "by-driver": "radio", "by-port": "radio"})

    def test_a_type_nobody_knows_stays_and_is_reported(self):
        net = TfsNetwork()
        net.device("x-1", "timing-beacon")
        for source in ("tfs-api", "rfc8345"):
            read_back = read(net, source=source)
            self.assertEqual(read_back.nodes["x-1"].kind, "other")
            self.assertEqual(assumed(read_back, "x-1"), ["a plain node: its type 'timing-beacon' is new to the twin"])

    def test_exported_descriptors_number_their_enums(self):
        net = TfsNetwork()          # GET /tfs-api/dummy_contexts writes enums as numbers
        net.device("mw", "a-new-type", 5, {"p1": "port"})
        net.device("r", "packet-router", 1, {"p1": "port"})
        net.link("mw:p1", "r:p1", 2)
        net.service("s", "mw:p1", "r:p1", 10, status=2)
        net.service("planned", "mw:p1", "r:p1", 10, status=1)
        read_back = read(net)
        self.assertEqual((read_back.nodes["mw"].kind, only_link(read_back).medium, list(read_back.services)), ("radio", "fibre", ["s"]))


class MediumTests(unittest.TestCase):
    """The medium of a link: the first that answers."""

    def medium(self, network, plan=None):
        link = only_link(read(network, plan))
        return link.medium, link.origin["medium"]

    def test_the_site_plan_comes_first(self):
        fibre = pair(link_type="LINKTYPE_FIBER", a_port="copper")
        self.assertEqual(self.medium(fibre, {"links": {"b|a": {"medium": "satellite"}}}), ("satellite", "site plan"))

    def test_then_the_link_type(self):
        for link_type, medium in (("LINKTYPE_COPPER", "copper"), ("LINKTYPE_FIBER", "fibre"), ("LINKTYPE_RADIO", "microwave"),
                                  ("LINKTYPE_VIRTUAL", "virtual"), (1, "copper")):
            self.assertEqual(self.medium(pair(link_type=link_type, a_port="coax")), (medium, "TeraFlowSDN link type"))

    def test_then_the_port_types(self):
        for port, medium in (("copper/internal", "copper"), ("optical/line", "fibre"), ("10GBASE-LR", "fibre"), ("gpon", "pon"), ("coax", "coax"),
                             ("radio-mw", "microwave"), ("radio-e-band", "millimetre-wave"), ("radio-v-band", "millimetre-wave"), ("satellite", "satellite")):
            for link_type in ("LINKTYPE_UNKNOWN", "LINKTYPE_REMOTE"):
                self.assertEqual(self.medium(pair(b_port=port, link_type=link_type)), (medium, "TeraFlowSDN port types"), port)

    def test_then_a_radio_sector_port(self):
        self.assertEqual(self.medium(pair("emu-packet-router", a_name="rf-sector-1")), ("microwave", "TeraFlowSDN radio port"))

    def test_then_the_devices_at_both_ends(self):
        for a, b, medium in (("microwave-radio-system", "emu-packet-radio-router", "microwave"), ("optical-olt", "optical-ont", "pon"),
                             ("optical-roadm", "optical-transponder", "fibre"), ("optical-olt", "emu-optical-splitter", "pon")):
            self.assertEqual(self.medium(pair(a, b)), (medium, "the devices at both ends"))

    def test_and_else_it_is_a_plain_cable_with_an_assumption(self):
        net = read(pair("packet-router", "packet-switch"))
        self.assertEqual((only_link(net).medium, only_link(net).origin["medium"]), ("unknown", "assumed"))
        self.assertIn("a plain cable: nobody says what the link is", assumed(net, only_link(net).name))

    def test_the_fibre_between_an_olt_and_its_onts_is_a_pon(self):
        self.assertEqual(self.medium(pair("optical-olt", "optical-ont", link_type="LINKTYPE_FIBER"))[0], "pon")

    def test_an_ethernet_cable_between_two_radios_on_a_mast_is_no_hop(self):
        self.assertEqual(self.medium(pair("ceragon-wireless", "ceragon-wireless", "ethernet-10g", "ethernet-10g"))[0], "unknown")

    def test_management_links_and_loops_carry_no_service(self):
        net = pair("packet-router", "packet-router", link_type="LINKTYPE_MANAGEMENT")
        net.link("a:p1", "a:p1")
        read_back = read(net)
        self.assertEqual(read_back.links, {})
        self.assertIn("is a management link", read_back.notes[0])
        self.assertIn("joins a to itself", read_back.notes[1])


class RatesAndLengthsTests(unittest.TestCase):
    def test_the_rate_comes_from_plan_controller_medium_port_or_default(self):
        cases = [
            (pair(gbps=2.5), {"links": {"a|b": {"rate_mbps": 100, "rate_back_mbps": 20}}}, (100, 20), "site plan"),
            (pair(gbps=2.5), {"links": {"b|a": {"rate_mbps": 100, "rate_back_mbps": 20}}}, (20, 100), "site plan"),
            (pair(gbps=2.5), None, (2500, 2500), "TeraFlowSDN capacity"),
            (pair(a_port="ethernet-10g", b_port="ethernet-100m"), None, (100, 100), "TeraFlowSDN port types"),
            (pair(), {"wire_rate_gbps": 40}, (40000, 40000), "assumed"),
            (pair(), None, (10000, 10000), "assumed"),
        ]
        for network, plan, rates, origin in cases:
            link = only_link(read(network, plan))
            self.assertEqual(((link.rate_ab_mbps, link.rate_ba_mbps), link.origin["rate_mbps"]), (rates, origin))

    def test_length_from_plan_positions_or_default(self):
        net = TfsNetwork()
        net.device("a", "packet-router", ports={"p1": "optical"}, at=(45.0, 7.0))
        net.device("b", "packet-router", ports={"p1": "optical"}, at=(45.0, 8.0))
        net.link("a:p1", "b:p1", gbps=10)
        link = only_link(read(net))
        self.assertAlmostEqual(link.length_m, 78626, delta=100)                 # a degree of longitude at 45 degrees
        self.assertAlmostEqual(link.delay_us, 78.6 * 4.9, delta=1)
        self.assertIn("as long as the straight line between its ends", assumed(read(net), link.name))
        self.assertEqual(only_link(read(net, {"links": {"a|b": {"length_m": 90000}}})).delay_us, 441.0)
        short = read(pair(gbps=1))
        self.assertEqual((only_link(short).length_m, assumed(short, only_link(short).name)[-1]), (1000, "1 km long"))

    def test_what_nobody_says_of_a_cable_is_told(self):
        net = read(pair())
        self.assertEqual(assumed(net, only_link(net).name), ["a plain cable: nobody says what the link is", "1 km long",
                                                             "10000 Mbps each way: TeraFlowSDN gives no capacity"])

    def test_the_site_plan_sets_delay_loss_and_state(self):
        net = pair(gbps=1)
        net.service("s", "a:p1", "b:p1", 100)
        read_back = read(net, {"links": {"a|b": {"delay_us": 70, "loss_pct": 0.5}}})
        self.assertEqual((only_link(read_back).delay_us, only_link(read_back).origin["loss_pct"]), (70, "site plan"))
        self.assertEqual(lines(write(read_back, Conditions()).text, "wire"), ["wire a b rate=1000Mbps delay=70us loss=0.5 queue=6250kB medium=unknown"])
        down = read(net, {"links": {"a|b": {"state": "down"}}})
        self.assertEqual((only_link(down).up, down.services["s"].down), (False, "no way from a to b"))

    def test_the_site_plan_changes_the_direction_it_names(self):
        coax = pair("packet-router", "client", a_port="coax")                       # 1000 Mbps there, 100 back
        for source in ("tfs-api", "rfc8345"):
            for name, said, rates in (("a|b", {"rate_mbps": 500}, (500, 100)), ("a|b", {"rate_back_mbps": 50}, (1000, 50)),
                                      ("b|a", {"rate_mbps": 50}, (1000, 50)), ("a/p1==b/p1", {"rate_back_mbps": 50}, (1000, 50)),
                                      ("b/p1==a/p1", {"rate_mbps": 50}, (1000, 50))):           # TeraFlowSDN's link for the way back
                link = only_link(read(coax, {"links": {name: said}}, source))
                self.assertEqual((link.rate_ab_mbps, link.rate_ba_mbps), rates, (source, name, said))
        net = read(coax, {"links": {"a|b": {"rate_mbps": 500}}})
        self.assertIn("generic coax values: 100 Mbps towards the network, 2500 us to wait for a turn to send", assumed(net, "a/p1==b/p1"))
        alike = only_link(read(pair(gbps=10), {"links": {"a|b": {"rate_mbps": 500}}}))          # as fast both ways, and it stays so
        self.assertEqual((alike.rate_ab_mbps, alike.rate_ba_mbps), (500, 500))
        alike = only_link(read(pair(gbps=10), {"links": {"a|b": {"rate_back_mbps": 500}}}))     # unless the way back is named
        self.assertEqual((alike.rate_ab_mbps, alike.rate_ba_mbps), (10000, 500))

    def test_keys_of_the_site_plan_nobody_reads_are_told(self):
        said = {"links": {"a|b": {"lenght_m": 60000, "r001_mmh": 42, "_comment": "x"}}, "nodes": {"a": {"forwarding": 5}}}
        self.assertEqual(read(pair(), said).notes, ['site plan nodes."a".forwarding is not known to the twin', 'site plan links."a|b".lenght_m is not known to the twin'])

    def test_a_mistake_in_the_site_plan_is_named(self):
        for plan, message in (({"links": {"a|b": {"length_m": "far"}}}, 'links."a|b".length_m must be a number'),
                              ({"links": {"a|b": {"loss_pct": 150}}}, 'links."a|b".loss_pct must be a number from 0 to 100'),
                              ({"links": {"a|b": {"radio": {"max_modulation": "5QAM"}}}}, 'links."a|b".radio.max_modulation must be BPSK to 4096QAM'),
                              ({"links": {"a|b": {"radio": {"frequency_mhz": 18}}}}, 'links."a|b".radio.frequency_mhz must be a number from 1000'),
                              ({"links": {"a|b": "60km"}}, 'links."a|b" must be an object'), ({"links": ["a|b"]}, "site plan links must be an object"),
                              ({"wire_rate_gbps": 0}, "wire_rate_gbps must be a number above 0"), ({"wire_rate_gbps": "ten"}, "wire_rate_gbps must be"),
                              ({"links": {"a|b": {"medium": "glass"}}}, 'links."a|b".medium must be one of fibre'),
                              ({"links": {"a|b": {"radio": {"power": 3}}}}, "unknown site plan links"),
                              ({"links": {"a|b": {"rate_mbps": 0}}}, '"state": "down"'),
                              ({"nodes": {"a": {"profile": "nobody"}}}, "a names the profile 'nobody'")):
            with self.assertRaisesRegex(ValueError, re.escape(message)):
                read(pair(), plan)
        self.assertEqual(read(pair(), {"links": {"a|z": {"length_m": 5, "r001_mmh": 42}}}).notes, ['site plan: links."a|z" fits nothing in the network'])


class TwoLinksPerCableTests(unittest.TestCase):
    """TeraFlowSDN holds every cable as two links, one per direction, each with its own name, uuid and capacity."""

    def cable(self, there=10.0, back=0.1):
        net = TfsNetwork()
        for name in ("a", "b"):
            net.device(name, "packet-router", ports={"p1": "optical"})
        net.link("a:p1", "b:p1", "LINKTYPE_FIBER", there, both=False)
        net.link("b:p1", "a:p1", "LINKTYPE_FIBER", back, both=False)
        net.service("back", "b:p1", "a:p1", 400, ["b:p1", "a:p1"])
        return net

    def test_each_direction_has_its_own_capacity(self):
        for source in ("tfs-api", "rfc8345"):
            for there, back, rates in ((10, 0.1, (10000, 100)), (10, 0, (10000, 10000)), (0, 0.1, (100, 100))):
                link = only_link(read(self.cable(there, back), source=source))
                self.assertEqual(((link.rate_ab_mbps, link.rate_ba_mbps), link.origin["rate_back_mbps"]), (rates, "TeraFlowSDN capacity"))
            services, links = simulate(read(self.cable(), source=source))
            self.assertAlmostEqual(services["back"]["throughput_mbps"], 100 * 1400 / 1430, delta=0.1)
            self.assertEqual((links["b", "a"]["overloaded"], links["a", "b"]["overloaded"]), (True, False))

    def test_the_bandwidth_of_rfc_8795_where_the_controllers_own_api_has_none(self):
        net = self.cable(0, 0)
        doc = net.rfc8345()
        for link, kbps in zip(doc[0]["ietf-network:networks"]["network"][0]["ietf-network-topology:link"], (2500000, 40000)):
            link["ietf-te-topology:te"] = {"te-link-attributes": {"max-link-bandwidth": {"te-bandwidth": {"ietf-eth-te-topology:eth-bandwidth": kbps}}}}
        with mock.patch.object(TfsNetwork, "rfc8345", lambda self: doc):
            link = only_link(read(net, source="rfc8345"))
        self.assertEqual((link.rate_ab_mbps, link.rate_ba_mbps, link.origin["rate_mbps"]), (2500, 40, "TeraFlowSDN capacity"))

    def test_both_names_and_uuids_find_the_cable(self):
        net = self.cable()
        for source in ("tfs-api", "rfc8345"):
            read_back = read(net, source=source)
            for lk, from_b in zip(net.links, (False, True)):
                for ref in (lk["name"], lk["link_id"]["link_uuid"]["uuid"])[:1 if source == "rfc8345" else 2]:          # RFC 8345 has names only
                    link = read_back.link(ref)
                    self.assertEqual((link, read_back.named_from_b(ref, link)), (only_link(read_back), from_b))
        self.assertEqual(read(net, {"links": {"b/p1==a/p1": {"length_m": 7}}}).links["a/p1==b/p1"].length_m, 7)


class OpticalLinksTests(unittest.TestCase):
    """TeraFlowSDN lists the fibres between optical devices apart from its links, and RFC 8345 does not carry them."""

    def line(self, length=0.0):
        net = TfsNetwork()
        for name, tfs_type in (("T1", "optical-transponder"), ("R1", "optical-roadm"), ("R2", "optical-roadm"), ("T2", "optical-transponder")):
            net.device(name, tfs_type, "DEVICEDRIVER_OC", {p: "optical" for p in ("1", "2", "3", "4", "in-1", "out-1", "in-2", "out-2")})
        net.optical_link("T1:1", "R1:in-1", "R1:out-1", "T1:1", length)             # a ROADM sends and receives at different ports
        for i in ("1", "2"):
            net.optical_link(f"R1:{i}", f"R2:in-{i}", f"R2:out-{i}", f"R1:{i}", length)
        net.optical_link("R2:3", "T2:1", "T2:2", "R2:4", length)
        net.service("wave", "T1:2", "T2:3", 100000, ["T1:2", "T1:1", "R1:in-1", "R1:2", "R2:in-2", "R2:3", "T2:1", "T2:3"])
        net.service("back", "T2:3", "T1:2", 1000, ["T2:3", "T2:2", "R2:4", "R2:out-2", "R1:2", "R1:out-1", "T1:1", "T1:2"])
        return net

    def test_they_are_fibres_and_both_directions_are_one(self):
        for source in ("tfs-api", "rfc8345"):
            net = read(self.line(80), source=source)
            self.assertEqual([(lk.a, lk.b, lk.medium, lk.length_m, lk.delay_us) for lk in net.links.values()],
                             [(a, b, "fibre", 80000, 392) for a, b in (("T1", "R1"), ("R1", "R2"), ("R1", "R2"), ("R2", "T2"))])
            self.assertEqual(net.links["T1/1->R1/in-1"].origin["medium"], "TeraFlowSDN optical link")
            self.assertEqual(net.link("R1/out-1->T1/1").name, "T1/1->R1/in-1")
            self.assertEqual(assumed(net, "T1/1->R1/in-1"), ["80 km long: TeraFlowSDN holds the length 80 and no unit", "400000 Mbps each way: TeraFlowSDN gives no capacity"])
            for service in net.services.values():                                   # over the second of the two fibres, there and back
                self.assertEqual((service.origin["path"], service.links[::1 if service.name == "wave" else -1]),
                                 ("TeraFlowSDN", ["T1/1->R1/in-1", "R1/2->R2/in-2", "R2/3->T2/1"]))
            services, _ = simulate(net)
            self.assertEqual((services["wave"]["state"], services["wave"]["loss_pct"], services["back"]["loss_pct"]), ("up", 0, 0))
        self.assertEqual(assumed(read(self.line()), "T1/1->R1/in-1")[0], "1 km long")                    # a length of 0 is none
        self.assertEqual(read(self.line(), {"optical_rate_gbps": 100}).links["T1/1->R1/in-1"].rate_ab_mbps, 100000)

    def test_when_they_cannot_be_read_the_notes_say_so(self):
        net = read(self.line(), source="rfc8345", lacks="topology_details/admin")
        self.assertEqual(net.links, {})
        self.assertIn("TeraFlowSDN's optical links are missing, its own API did not answer for them", net.notes[0])


class SharedMediumTests(unittest.TestCase):
    """PON and coax: one medium for all ends behind a port, with the wait for a grant on the way back."""

    def pon(self, rates=(0.0, 0.0), splitter=False, from_the_ends=False):
        net = TfsNetwork()
        net.device("dc", "emu-datacenter", ports={"e": "copper"})
        net.device("olt", "optical-olt", ports={"up": "optical", "pon": "optical"})
        net.link("dc:e", "olt:up", "LINKTYPE_FIBER", 10)
        if splitter:
            net.device("split", "emu-optical-splitter", ports={"in": "optical", "1": "optical", "2": "optical"})
            net.link("olt:pon", "split:in")
        for i, gbps in enumerate(rates, start=1):
            net.device(f"ont-{i}", "optical-ont", ports={"pon": "optical"})
            ends = (f"split:{i}" if splitter else "olt:pon", f"ont-{i}:pon")
            net.link(*(ends[::-1] if from_the_ends else ends), gbps=gbps)
            net.service(f"down-{i}", "dc:e", f"ont-{i}:pon", 300)
            net.service(f"up-{i}", f"ont-{i}:pon", "dc:e", 300)
        return net

    def test_an_end_that_gets_less_is_the_only_one_that_does(self):
        for rates in ((2.5, 0.1), (0.1, 2.5)):
            net = read(self.pon(rates))
            self.assertIn("wire olt olt.split1 rate=2500Mbps rateback=1244Mbps ", write(net, Conditions()).text)
            services, links = simulate(net)
            for i, gbps in enumerate(rates, start=1):
                got = 300 if gbps > 1 else 100 * 1400 / 1430
                self.assertAlmostEqual(services[f"down-{i}"]["throughput_mbps"], got, delta=0.1)
                self.assertAlmostEqual(services[f"up-{i}"]["throughput_mbps"], got, delta=0.1)
                down = links["olt", f"ont-{i}"]
                self.assertEqual((down["rate_mbps"], down["overloaded"], down["load_pct"] > 99), (gbps * 1000, gbps < 1, gbps < 1))

    def test_a_splitter_that_is_a_device_changes_nothing(self):
        short = {"olt|ont-1": 5000, "olt|ont-2": 5000}
        parts = {"olt|split": 4000, "split|ont-1": 1000, "split|ont-2": 1000}
        results = []
        for splitter, metres in ((False, short), (True, parts)):
            net = read(self.pon(splitter=splitter), {"links": {name: {"length_m": m} for name, m in metres.items()}})
            self.assertEqual(sum(a.assumed.count("us to wait for a turn") for a in net.assumptions), 2)     # once for each end
            for service in net.services.values():
                service.rate_mbps = 700.0 if service.name.startswith("up") else 100.0                       # 2 x 700 on 1244 towards the network
            results.append((net, *simulate(net)))
        (_, services, links), (net, with_device, its_links) = results
        for name, service in services.items():
            self.assertAlmostEqual(service["mean_delay_ms"], with_device[name]["mean_delay_ms"], places=6)
            self.assertAlmostEqual(service["throughput_mbps"], with_device[name]["throughput_mbps"], places=3)
        shared = "rate=2488Mbps rateback=1244Mbps delay={}us queue=15550kB queueback=7775kB medium=pon"          # the buffers of OLT and ONTs: a splitter has none
        self.assertEqual(lines(write(net, Conditions()).text, "wire")[1], "wire olt split " + shared.format(24.6))
        self.assertIn("wire olt olt.split1 " + shared.format(0), write(read(self.pon()), Conditions()).text)
        limited = [line for line in lines(write(read(self.pon((2.5, 0.1), splitter=True)), Conditions()).text, "wire") if " ont-2 " in line]
        self.assertEqual([re.search("rate=.*", line).group() for line in limited],
                         ["rate=100Mbps delay=9.9us queue=625kB medium=pon", "rate=100Mbps delay=509.9us queue=625kB medium=pon"])
        for up in (links["ont-1", "olt"], its_links["ont-1", "split"]):              # its half of what the shared fibre carries
            self.assertAlmostEqual(up["carried_mbps"], 622, delta=1)
            self.assertEqual((round(up["load_pct"]), up["overloaded"]), (100, True))
        self.assertAlmostEqual(its_links["split", "olt"]["carried_mbps"], 1244, delta=0.1)
        self.assertAlmostEqual(links["olt", "ont-1"]["load_pct"], 100 * 200 * 1430 / 1400 / 2488, delta=0.01)        # that of both ends

    def test_it_does_not_matter_from_which_end_a_link_is_drawn(self):
        one, other = (write(read(self.pon(from_the_ends=drawn)), Conditions()).text for drawn in (False, True))
        self.assertEqual(one, other)

    def test_loss_is_on_the_part_of_the_end(self):
        text = write(read(self.pon(), {"links": {"olt|ont-1": {"loss_pct": 2}}}), Conditions()).text
        self.assertEqual([" loss=2 " in line for line in lines(text, "wire")], [False, False, True, True, False, False])


class EquipmentTests(unittest.TestCase):
    def node(self, **known):
        return Node("n", **{"kind": "router", **known})

    def partner(self, *profiles):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        Path(folder, "partner.json").write_text(json.dumps({"profiles": list(profiles)}), encoding="utf-8")
        return Equipment(folder)

    @staticmethod
    def profile(name, kind="router", forwarding=1, **applies_to):
        return {"id": name, "kind": kind, "applies_to": applies_to, "simulation": {"forwarding_us": forwarding}, "basis": "a test"}

    def test_every_kind_and_medium_has_a_generic_profile_without_figures_of_a_vendor(self):
        ours = Equipment()
        self.assertEqual(ours.problems, [])
        for kind in KINDS:
            if kind != "radio":
                self.assertEqual(ours.for_node(self.node(kind=kind)).kind, kind)
        for medium in ("fibre", "copper", "coax", "pon", "microwave", "millimetre-wave", "satellite", "virtual", "unknown"):
            self.assertEqual(ours.for_medium(medium).medium, medium)
        self.assertEqual([ours.for_band(b).radio["band"] for b in ("MW", "E", "V")], ["MW", "E", "V"])
        text = (OUR_FOLDER / "generic.json").read_text(encoding="utf-8")
        self.assertNotRegex(text, r'"(vendor|model)"')

    def test_our_file_says_what_the_ns3_module_knows(self):
        source = (ROOT / "ns3_ceragon/contrib/ceragon/model/ceragon-portfolio.cc").read_text(encoding="utf-8")
        catalogue = {m[0]: m for m in re.findall(
            r'Spec\("([^"]+)", "([^"]+)", "[^"]+", \w+,\s*\{([A-Z_]+)[^}]*\},\s*([\d.]+),\s*"\w+",\s*"(\w+)"', source)}
        radios = {p.radio["product"]: p.radio for p in Equipment().profiles if p.radio.get("product")}
        self.assertEqual(len(catalogue), 31)
        self.assertEqual(set(radios) - set(catalogue), {"IP-20", "IP-50", "IP-100", "EtherHaul", "MultiHaul-TG"})      # the families
        for model, (_, _, band, gbps, duplex) in catalogue.items():
            self.assertEqual((radios[model]["band"], radios[model]["capacity_mbps"], radios[model]["duplex"]),
                             ({"V_BAND": "V", "E_BAND": "E"}.get(band, "MW"), float(gbps) * 1000, duplex.lower()), model)

    def test_model_names_find_the_product_the_longest_first(self):
        ours = Equipment()
        for model, product in (("IP-20C", "IP-20C"), ("FibeAir IP-20C-HP", "IP-20C-HP"), ("ip50exa", "IP-50EXA"), ("MultiHaul TG T261", "MH-T261"),
                               ("IP-50XYZ", "IP-50"), ("EH-9010FX", "EtherHaul"), ("MX-T280", None), ("SR-18", None)):
            profile = ours.for_node(self.node(kind="radio", model=model))
            self.assertEqual(profile and profile.radio["product"], product, model)
        for vendor, ours_it_is in ((None, True), ("Ceragon Networks", True), ("Siklu", True), ("Halden Networks", False)):
            self.assertEqual(ours.for_node(self.node(kind="radio", vendor=vendor, model="IP-20C")) is not None, ours_it_is, vendor)

    def test_a_product_is_written_as_the_ns3_module_finds_it(self):
        ours = Equipment()
        for model, written in (("IP 20C", "IP-20C"), ("ip50e", "ip50e"), ("FibeAir IP20C", "FibeAir-IP20C"), ("EH-9010FX", "EH-9010FX"), ("MultiHaul TG T261", "MultiHaul-TG-T261"),
                               ("T265", "T265"), ("TG T265", "MH-T265"), ("MHT261", "MH-T261"), ("MultiHaulTG", "MultiHaul-TG"), ("etherhaul", "EtherHaul"),
                               ("IP20ALH", "IP-20A-LH"), ("IP-20C #2", "IP-20C")):
            profile = ours.for_node(self.node(kind="radio", vendor="Ceragon", model=model))
            self.assertEqual(product_name(profile, model), written)
        source = (ROOT / "ns3_ceragon/contrib/ceragon/model/ceragon-portfolio.cc").read_text(encoding="utf-8")
        aliases = {name for names in re.findall(r"\{((?:\"[^\"]+\"(?:,\s*)?)+)\}, (?:false|true)|\{((?:\"[^\"]+\"(?:,\s*)?)+)\}\)\)", source)
                   for name in re.findall(r'"([^"]+)"', "".join(names))}
        self.assertGreaterEqual(aliases, {"T261", "TG265", "EVOLUTION LH", "EH-8010"})
        for alias in aliases:
            profile = ours.for_node(self.node(kind="radio", model=alias))
            if profile:
                self.assertIn(product_name(profile, alias), ("-".join(alias.split()), profile.radio["product"]), alias)

    def test_the_most_specific_profile_wins(self):
        everything = {"model": "HR-900", "vendor": "halden", "drivers": ["DEVICEDRIVER_OPENCONFIG"], "device_types": ["packet-router"]}
        node = self.node(vendor="Halden Networks", model="HR-900 rev B", drivers=["DEVICEDRIVER_OPENCONFIG"], tfs_type="packet-router")
        # least specific last in this list, first in the file: the order in the file does not decide
        profiles = [self.profile(f"by-{name}", **{name: value}) for name, value in everything.items()] + [self.profile("by-kind")]
        while profiles:
            self.assertEqual(self.partner(*reversed(profiles)).for_node(node).id, profiles[0]["id"])
            profiles.pop(0)
        self.assertEqual(Equipment().for_node(node).id, "router")

    def test_every_condition_has_to_hold(self):
        both = self.profile("both", vendor="halden", model="HR-900")
        self.assertEqual(self.partner(both).for_node(self.node(vendor="Other", model="HR-900")).id, "router")
        self.assertEqual(self.partner(both).for_node(self.node(vendor="HALDEN", model="hr-900")).id, "both")
        for pattern in ("HR_900", "HR 900"):
            self.assertEqual(self.partner(self.profile("x", model=pattern)).for_node(self.node(model="HR_900")).id, "x")

    def test_a_partners_folder_wins_over_ours(self):
        mine = self.profile("mine", "radio", vendor="ceragon")                      # less specific than our file's model
        node = self.node(kind="radio", vendor="Ceragon", model="IP-50E")
        self.assertEqual((Equipment().for_node(node).id, self.partner(mine).for_node(node).id), ("ceragon-ip-50e", "mine"))
        equipment = self.partner(self.profile("mine", "router"))
        self.assertEqual(equipment.simulation(equipment.for_node(self.node())), {"forwarding_us": 1, "buffer_ms": 50})      # the rest is ours

    def test_a_wrong_profile_is_left_out_and_said(self):
        equipment = self.partner(
            {"id": "a", "kind": "rooter", "basis": "x"}, {"id": "b", "kind": "router"}, {"id": "c", "kind": "router", "basis": "x", "simulaton": {}},
            {"id": "d", "kind": "router", "basis": "x", "simulation": {"forwarding_us": "fast"}}, {"id": "e", "kind": "radio", "basis": "x"},
            {"id": "f", "kind": "radio", "applies_to": {"model": "x"}, "radio": {"product": "IP-99"}, "basis": "x"}, self.profile("good"))
        self.assertEqual(len(equipment.problems), 6)
        for problem, word in zip(equipment.problems, ("a kind (", "a basis", "unknown simulaton", "must be a number", "radio.band", "IP-99")):
            self.assertIn(word, problem)
        self.assertEqual(equipment.for_node(self.node()).id, "good")
        self.assertIn("no equipment folder", Equipment(str(ROOT / "nowhere")).problems[0])

    def test_values_ns3_does_not_take_leave_a_radio_out_and_are_said(self):
        def radio_profile(name, **values):
            return {"id": name, "kind": "radio", "applies_to": {"vendor": "skylark"}, "radio": values, "basis": "x"}
        wrong = [radio_profile("a", band="MW", max_modulation="5QAM"), radio_profile("b", band="MW", antenna_m=0), radio_profile("c", band="MW", carriers=2.5),
                 radio_profile("d", band="MW", channel_mhz=0), radio_profile("e", frequency_mhz=80000), radio_profile("f", band="MW", frequency_mhz=18),
                 radio_profile("g", band="MW", min_modulation="64QAM", max_modulation="16QAM"), radio_profile("h", band="V", min_modulation="QPSK", max_modulation="MCS9"),
                 self.profile("i", model="HR-("), {"id": "j", "medium": "pon", "simulation": {"rate_mbps": 0}, "basis": "x"},
                 {"id": "k", "medium": "fibre", "simulation": {"loss_pct": 101}, "basis": "x"}]
        equipment = self.partner(*wrong, radio_profile("good", band="MW", max_modulation="2048 QAM"))
        for problem, name, word in zip(equipment.problems, "abcdefghijk", (
                "max_modulation must be", "antenna_m must be a number from 0.01", "whole number", "channel_mhz must be", "radio.band is missing",
                "frequency_mhz must be a number from 1000", "no range of one family", "no range of one family", "unterminated", "rate_mbps cannot be 0",
                "loss_pct cannot be 101")):
            self.assertIn(f"profile '{name}' left out", problem)
            self.assertIn(word, problem)
        good = equipment.for_node(self.node(kind="radio", vendor="Skylark Radio"))
        self.assertEqual((len(equipment.problems), good.id, good.radio["max_modulation"]), (11, "good", "2048QAM"))

    def test_the_template_is_a_valid_file_and_no_equipment(self):
        template = json.loads((OUR_FOLDER / "TEMPLATE.json").read_text(encoding="utf-8"))
        equipment = self.partner(*template["profiles"])
        self.assertEqual(equipment.problems, [])
        self.assertEqual(equipment.for_node(self.node(vendor="My Vendor Ltd", model="Model 9100")).id, "my-routers")
        self.assertNotIn("my-routers", [p.id for p in Equipment().profiles])

    def test_a_file_can_say_what_an_unknown_type_is(self):
        net = TfsNetwork()
        net.device("x-1", "timing-beacon")
        read_back = read(net, equipment=self.partner(self.profile("beacons", "switch", 7, device_types=["timing-beacon"])))
        self.assertEqual((read_back.nodes["x-1"].kind, read_back.nodes["x-1"].params["forwarding_us"], read_back.assumptions), ("switch", 7, []))


class RadioTests(unittest.TestCase):
    def hop(self, rules_a=(), rules_b=(), type_a="microwave-radio-system", driver="DEVICEDRIVER_ONF_TR_532", port="air", kind="microwave"):
        net = TfsNetwork()
        net.device("a", type_a, driver, {port: kind}, rules=rules_a)
        net.device("b", type_a, driver, {port: kind}, rules=rules_b)
        net.link(f"a:{port}", f"b:{port}")
        return net

    def test_controller_wins_over_the_file_and_the_site_plan_over_both(self):
        hardware = rule("/device/hardware_info", {"vendor": "Skylark Radio", "model": "SR-18"})
        view = rule("/microwave-radio-link", {"ietf-interfaces:interfaces": {"interface": [{
            "name": "air", "ietf-microwave-radio-link:tx-frequency": 18200000, "ietf-microwave-radio-link:channel-separation": 28000,
            "ietf-microwave-radio-link:rtpc": {"maximum-nominal-power": 17.5},
            "ietf-microwave-radio-link:coding-modulation-mode": {"adaptive": {
                "selected-min-acm": "ietf-microwave-types:qpsk", "selected-max-acm": "ietf-microwave-types:qam-256"}}}]}})
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        Path(folder, "skylark.json").write_text(json.dumps({"profiles": [{
            "id": "sr-18", "kind": "radio", "applies_to": {"vendor": "skylark", "model": "^SR-"}, "basis": "a test",
            "radio": {"band": "MW", "frequency_mhz": 11000, "channel_mhz": 112, "carriers": 2, "antenna_m": 1.2, "capacity_mbps": 800}}]}), encoding="utf-8")
        net = read(self.hop([hardware, view], [hardware]), {"links": {"a|b": {"distance_m": 9000, "radio": {"antenna_m": 0.9}}}}, equipment=Equipment(folder))
        link = only_link(net)
        self.assertEqual({k: link.radio[k] for k in ("frequency_mhz", "channel_mhz", "tx_power_dbm", "max_modulation", "min_modulation", "carriers",
                                                     "antenna_m", "capacity_mbps", "noise_figure_db")},
                         {"frequency_mhz": 18200, "channel_mhz": 28, "tx_power_dbm": 17.5, "max_modulation": "256QAM", "min_modulation": "QPSK",
                          "carriers": 2, "antenna_m": 0.9, "capacity_mbps": 800, "noise_figure_db": 6})
        self.assertEqual((link.origin["radio.channel_mhz"], link.origin["radio.antenna_m"], link.length_m, net.assumptions),
                         ("TeraFlowSDN", "site plan", 9000, []))
        self.assertIn("radio-model sr-18-1 band=MW freq=18200 bw=28 carriers=2 maxmod=256QAM minmod=QPSK txpower=17.5 antenna=0.9 nf=6 latency=50 "
                      "capacity=800 duplex=fdd", write(net, Conditions()).text)

    def test_a_radio_without_a_file_is_a_plain_one_of_its_band_and_said_to_be(self):
        net = read(self.hop(kind="radio-e-band"))
        link = only_link(net)
        self.assertEqual((link.medium, link.profile, net.nodes["a"].profile), ("millimetre-wave", "radio-e-band", "radio-e-band"))
        self.assertEqual(assumed(net, link.name), ["a plain radio: 80 GHz, 500 MHz, up to 64QAM", "1 km long"])

    def test_our_radio_goes_by_its_product_name_with_what_the_controller_tuned(self):
        hardware = rule("/device/hardware_info", {"vendor": "Ceragon", "model": "IP 20C"})
        tuned = rule("/radio/sector[1]", {"frequency_mhz": 17900.0, "channel_bandwidth_mhz": 56})
        net = read(self.hop([hardware, tuned], [hardware], "ceragon-wireless", "DEVICEDRIVER_CERAGON", "rf-sector-1", "radio-mw"),
                   {"links": {"a|b": {"distance_m": 4000, "radio": {"tx_power_dbm": 18.0, "latency_us": 5}}}})
        text = write(net, Conditions()).text
        self.assertEqual(lines(text, "link"), ["link a b model=IP-20C distance=4000 freq=17900 bw=56 queue=1315kB"])       # 10 ms of 1052 Mbps
        self.assertEqual(lines(text, "event"), ["event 0.05 a b tx-power 18", "event 0.05 b a tx-power 18"])
        self.assertEqual(net.notes, ["a/rf-sector-1==b/rf-sector-1: IP-20C is simulated with its own latency_us, not the site plan's"])

    def test_a_radio_link_between_two_routers_takes_its_radio_from_the_site_plan(self):
        net = pair("packet-router", "packet-router", link_type="LINKTYPE_RADIO")
        plan = {"links": {"a|b": {"vendor": "Ceragon", "model": "IP-50E", "distance_m": 2000}}}
        self.assertEqual(lines(write(read(net, plan), Conditions()).text, "link"), ["link a b model=IP-50E distance=2000 queue=12500kB"])

    def test_modulations_and_limits_are_those_of_the_ns3_module(self):
        module = ROOT / "ns3_ceragon/contrib/ceragon"
        tables = re.findall(r'\{"(\w+)", (\d+), [\d.]+, ([\d.]+)\}', (module / "model/ceragon-acm.cc").read_text(encoding="utf-8"))
        self.assertEqual([name for name, _, rate in tables if rate == "0"], list(radio.QAM))
        self.assertEqual([int(bits) for _, bits, rate in tables if rate == "0"], list(range(1, 13)))
        self.assertEqual({name: float(rate) for name, _, rate in tables if rate != "0"}, dict(zip(radio.MCS, radio.MCS_MBPS)))
        constants = dict(re.findall(r"constexpr double (\w+) = ([\d.]+);", (module / "model/ceragon-acm.h").read_text(encoding="utf-8")))
        self.assertEqual(radio.QAM_SHARE, float(constants["CODE_RATE"]) / (1 + float(constants["ROLL_OFF"])))
        self.assertEqual(radio.MCS_SHARE, float(constants["MAC_EFFICIENCY_TG"]))
        for duplex, mbps in (("fdd", 3696), ("tdd", 1848)):                         # both directions of a TDD radio share the air
            self.assertAlmostEqual(radio.clear_sky_mbps({"channel_mhz": 2160, "max_modulation": "MCS12", "duplex": duplex}), mbps)
        limits = {option: (float(low), float(high)) for option, low, high in re.findall(
            r'OptNumber\(o, "(\w+)", r\.\w+, (-?[\d.]+), ([\d.]+)\)', (module / "helper/ceragon-twin-helper.cc").read_text(encoding="utf-8"))}
        self.assertEqual(limits.pop("freq"), (radio.LIMITS["frequency_mhz"][0], radio.HIGHEST_FREQUENCY_MHZ))
        self.assertEqual(limits, {RADIO_OPTIONS[name]: limit for name, limit in radio.LIMITS.items() if name != "frequency_mhz"})

    def routers(self, gbps=0.0, link_type="LINKTYPE_RADIO", back=None):
        """Two emulated routers and the radio link between them, as TeraFlowSDN may hold somebody else's radios."""
        net = TfsNetwork()
        for name in ("a", "b"):
            net.device(name, "emu-packet-router", ports={"p1": "copper"})
        net.link("a:p1", "b:p1", link_type, gbps, both=False)
        net.link("b:p1", "a:p1", link_type, gbps if back is None else back, both=False)
        net.service("video", "a:p1", "b:p1", 1000)
        return net

    def test_a_radio_nobody_describes_carries_the_capacity_somebody_holds(self):
        for gbps, plan, origin in ((2.0, None, "TeraFlowSDN capacity"), (0.0, {"rate_mbps": 2000}, "site plan"), (0.4, {"rate_mbps": 2000}, "site plan"),
                                   (0.0, {"radio": {"capacity_mbps": 2000}}, "site plan")):
            for source in ("tfs-api", "rfc8345"):
                net = read(self.routers(gbps), {"links": {"a|b": plan}} if plan else None, source)
                link = only_link(net)
                self.assertEqual((radio.clear_sky_mbps(link.radio), link.origin["rate_mbps"]), (2000, origin))
                self.assertIn(f"a plain radio: 18 GHz, 3 x 85.2 MHz, up to 1024QAM, to carry the 2000 Mbps of the link ({origin})", assumed(net, link.name))
                self.assertIn(" bw=85.2 carriers=3 ", write(net, Conditions()).text)
                self.assertEqual(net.notes, [])
        slow = only_link(read(self.routers(0.1)))
        self.assertEqual((radio.clear_sky_mbps(slow.radio), slow.radio["channel_mhz"]), (100, 12.8))
        uneven = read(self.routers(2.0, back=1.0))
        self.assertEqual(radio.clear_sky_mbps(only_link(uneven).radio), 1000)
        self.assertIn("2000 Mbps and 1000 Mbps back (TeraFlowSDN capacity): a radio link is simulated as fast both ways", uneven.notes[0])

    def test_what_is_known_of_a_radio_stays_and_a_capacity_it_cannot_carry_is_told(self):
        view = [rfc8561("air", 18.2, 56)]
        net = self.hop(view, view)
        for lk in net.links:
            lk["attributes"]["total_capacity_gbps"] = 2.0
        told = read(net)                                                            # the channel is known, the carriers are not
        self.assertEqual({k: only_link(told).radio[k] for k in ("channel_mhz", "carriers", "capacity_mbps")}, {"channel_mhz": 56, "carriers": 5, "capacity_mbps": 2000})
        self.assertIn("a plain radio: 18.2 GHz, 5 x 56 MHz, up to 1024QAM, to carry the 2000 Mbps of the link (TeraFlowSDN capacity)", assumed(told, "a/air==b/air"))
        known = read(net, {"links": {"a|b": {"radio": {"carriers": 2}}}})           # both are
        self.assertAlmostEqual(radio.clear_sky_mbps(only_link(known).radio), 876.5, places=1)
        self.assertEqual(known.notes, ["a/air==b/air: 2000 Mbps (TeraFlowSDN capacity) are not used: with the values its radio has it carries 876.5 Mbps "
                                       "in clear weather, and that is simulated"])
        hardware = [rule("/device/hardware_info", {"vendor": "Ceragon", "model": "IP-50E"})]
        ours = self.hop(hardware, hardware, "ceragon-wireless", "DEVICEDRIVER_CERAGON", "rf-sector-1", "radio-e-band")
        ours.links[0]["attributes"]["total_capacity_gbps"] = 1.0
        self.assertIn("1000 Mbps (TeraFlowSDN capacity) are not used: with the values its radio has it carries 10000 Mbps", read(ours).notes[0])

    def test_a_capacity_in_a_file_is_the_limit_of_the_equipment(self):
        hardware = [rule("/device/hardware_info", {"vendor": "Skylark Radio", "model": "SR-80"})]

        def with_file(gbps=0.0, **values):
            folder = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, folder)
            Path(folder, "x.json").write_text(json.dumps({"profiles": [{"id": "sr-80", "kind": "radio", "applies_to": {"vendor": "skylark"}, "basis": "x",
                                                                        "radio": {"band": "E", **values}}]}), encoding="utf-8")
            net = self.hop(hardware, hardware)
            net.links[0]["attributes"]["total_capacity_gbps"] = gbps
            return read(net, equipment=Equipment(folder))
        both = with_file(channel_mhz=2000, max_modulation="128QAM", capacity_mbps=8000)
        self.assertEqual((only_link(both).radio["channel_mhz"], radio.clear_sky_mbps(only_link(both).radio), both.notes), (2000, 8000, []))
        alone = with_file(capacity_mbps=8000)                                       # nothing else is known: such a radio carries it
        self.assertEqual(radio.clear_sky_mbps(only_link(alone).radio), 8000)
        self.assertIn("to carry the 8000 Mbps of the link (x.json sr-80)", assumed(alone, "a/air==b/air")[0])
        more = with_file(10.0, channel_mhz=2000, max_modulation="128QAM", capacity_mbps=8000)
        self.assertIn("10000 Mbps (TeraFlowSDN capacity) are not used", more.notes[0])

    def test_the_lowest_modulation_is_of_the_family_of_the_highest(self):
        for highest, lowest in (("MCS12", "MCS1"), ("BPSK", "BPSK"), ("2048-qam", "QPSK")):
            net = read(self.hop(), {"links": {"a|b": {"radio": {"max_modulation": highest}}}})
            self.assertEqual((only_link(net).radio["min_modulation"], net.notes), (lowest, []))
        view = rule("/microwave-radio-link", {"ietf-interfaces:interfaces": {"interface": [{
            "name": "air", "coding-modulation-mode": {"adaptive": {"selected-max-acm": "ietf-microwave-types:qam-16"}}}]}})
        net = read(self.hop([view]), {"links": {"a|b": {"radio": {"min_modulation": "64QAM"}}}})
        self.assertEqual(only_link(net).radio["min_modulation"], "QPSK")
        self.assertEqual(net.notes, ["a/air==b/air: 64QAM as its lowest modulation does not go with 16QAM as the highest: not used"])

    def test_a_radio_above_100_ghz_is_a_cable_and_stops_nothing(self):
        view = [rfc8561("air", 142.0, 2000)]
        net = read(self.hop(view, view), {"links": {"a|b": {"length_m": 500}}})
        link = only_link(net)
        self.assertEqual((link.medium, link.is_radio, link.rate_ab_mbps, link.delay_us), ("millimetre-wave", False, 9391.3, 51.67))
        self.assertIn("NS-3 has no propagation above 100 GHz", net.notes[0])
        self.assertNotIn("radio-model", write(net, Conditions(rain_mmh=60)).text)

    def test_a_value_of_the_controller_ns3_does_not_take_is_not_used_and_said(self):
        view = rule("/microwave-radio-link", {"ietf-interfaces:interfaces": {"interface": [{
            "name": "air", "channel-separation": 56000, "rtpc": {"maximum-nominal-power": "22.5"},
            "coding-modulation-mode": {"adaptive": {"selected-max-acm": "ietf-microwave-types:qam-5"}}}]}})
        net = read(self.hop([view]))
        self.assertEqual((only_link(net).radio["tx_power_dbm"], only_link(net).radio["max_modulation"]), (22.5, "1024QAM"))       # a YANG decimal is a text
        self.assertEqual(net.notes, ["a/air==b/air: max_modulation of a in TeraFlowSDN must be BPSK to 4096QAM or MCS1 to MCS12, not '5QAM': not used"])

    def test_two_different_radios_at_the_ends_of_a_hop(self):
        def named(vendor, model):
            return [rule("/device/hardware_info", {"vendor": vendor, "model": model})]
        ours, theirs = named("Ceragon", "IP-20C"), named("Skylark Radio", "SR-18")
        mixed = read(self.hop(theirs, ours))
        self.assertNotIn("product", only_link(mixed).radio)
        self.assertEqual(mixed.nodes["a"].profile, "radio-mw")                      # never taken for ours
        self.assertIn("two equal radios: Skylark Radio SR-18 and Ceragon IP-20C, which TeraFlowSDN has at its ends, do not go together",
                      assumed(mixed, "a/air==b/air"))
        both = read(self.hop(ours, named("Ceragon", "IP-20S")))
        self.assertIn("link a b modelA=IP-20C modelB=IP-20S distance=250 ", write(both, Conditions()).text)
        self.assertEqual(both.assumptions, [a for a in both.assumptions if a.assumed == "0.25 km long"])
        nameless = read(self.hop(ours))                                             # nobody says what the other one is
        self.assertEqual(only_link(nameless).radio["product"], "IP-20C")

    def test_the_room_in_front_of_the_air_is_the_radios_buffer(self):
        net = self.hop()
        net.service("s", "a:air", "b:air", 100)
        for said, queue in (({}, "queue=548kB"), ({"a": {"buffer_ms": 1}, "b": {"buffer_ms": 200}}, "queue=55kB queueback=10957kB")):
            self.assertTrue(lines(write(read(net, {"nodes": said}), Conditions()).text, "link")[0].endswith(queue), queue)
        self.assertTrue(lines(write(read(self.routers()), Conditions()).text, "link")[0].endswith(" queue=548kB"))       # of its radio, not of the router

    def test_the_hop_inside_a_microwave_network_that_is_one_device(self):
        net = TfsNetwork()          # as TeraFlowSDN shows a microwave network behind its own controller
        net.device("r1", "emu-packet-router", ports={"p": "copper"})
        net.device("r2", "emu-packet-router", ports={"p": "copper"})
        net.device("mw", "microwave-radio-system", "DEVICEDRIVER_IETF_NETWORK_TOPOLOGY", {"one": "copper", "two": "copper"})
        net.link("r1:p", "mw:one", both=False)
        net.link("mw:two", "r2:p", both=False)
        read_back = read(net)
        self.assertEqual([lk.medium for lk in read_back.links.values()], ["copper", "microwave"])
        self.assertEqual(assumed(read_back, "mw/two==r2/p")[0], "the radio hop inside mw, which TeraFlowSDN shows as one device")
        told = read(net, {"links": {"mw|r2": {"medium": "copper"}}})                # the operator knows better
        self.assertEqual([lk.medium for lk in told.links.values()], ["copper", "copper"])
        net.links[1]["attributes"]["total_capacity_gbps"] = 1.0                     # what the link carries, its hop carries
        self.assertEqual(radio.clear_sky_mbps(read(net).links["mw/two==r2/p"].radio), 1000)
        net.device("r3", "emu-packet-router", ports={"p": "copper"})
        net.device_port("mw", "three", "copper")
        net.link("mw:three", "r3:p")
        self.assertIn("mw is a microwave network shown as one device, and its radio hops are not simulated", read(net).notes[0])


class NamesAndPathsTests(unittest.TestCase):
    def test_names_that_collide_once_safe_both_stay(self):
        self.assertEqual(unique_names(["PE 1", "PE_1", "PE/1", "x"]), ["PE_1-2", "PE_1", "PE_1-3", "x"])
        net = TfsNetwork()
        for name in ("PE 1", "PE_1", "core"):
            net.device(name, "packet-router", ports={"p1": "optical", "p2": "optical"})
        net.link("PE 1:p1", "core:p1", gbps=10)
        net.link("PE_1:p1", "core:p2", gbps=1)
        net.service("s one", "PE 1:p1", "PE_1:p1", 100)
        read_back = read(net)
        self.assertEqual({n.name: n.tfs_name for n in read_back.nodes.values()}, {"PE_1-2": "PE 1", "PE_1": "PE_1", "core": "core"})
        text = write(read_back, Conditions()).text
        self.assertEqual(lines(text, "route"), ["route s_one PE_1-2 core PE_1"])
        self.assertEqual(read_back.node("PE 1").name, "PE_1-2")

    def parallel(self, path=()):
        net = TfsNetwork()
        for name in ("a", "b"):
            net.device(name, "packet-router", ports={"p1": "optical", "p2": "optical"})
        net.link("a:p1", "b:p1", gbps=10)
        net.link("a:p2", "b:p2", gbps=1)
        net.service("s", "a:p1", "b:p1", 100, path)
        return net

    def test_parallel_links_stay_apart_and_a_path_names_the_one_it_takes(self):
        for source in ("tfs-api", "rfc8345"):
            net = read(self.parallel(["a:p1", "a:p2", "b:p2", "b:p1"]), source=source)
            self.assertEqual(net.services["s"].links, ["a/p2==b/p2"])
            text = write(net, Conditions()).text
            self.assertEqual(lines(text, "wire"), ["wire a b rate=1000Mbps delay=24.9us queue=6250kB medium=fibre"])     # the other is idle
        both = read(self.parallel())
        self.assertEqual((len(both.links), both.services["s"].links, both.services["s"].routed), (2, ["a/p1==b/p1"], True))

    def test_a_service_follows_the_path_of_the_controller_in_either_direction(self):
        net = operator_network()
        back = net.connections[0]["path_hops_endpoint_ids"]
        back.reverse()
        service = read(net).services["cam-1"]
        self.assertEqual(service.path, ["dc-west", "radio-1", "radio-2", "pe-west", "p-north", "pe-east", "mw-1", "mw-2", "campus-east"])
        self.assertEqual(service.origin["path"], "TeraFlowSDN")

    def test_a_path_with_a_gap_is_not_followed_and_said(self):
        net = operator_network()
        net.connections[0]["path_hops_endpoint_ids"] = [net.endpoint_id(p) for p in ("dc-west:eth1", "pe-east:n", "campus-east:eth1")]
        read_back = read(net)
        self.assertTrue(read_back.services["cam-1"].routed)
        self.assertIn("the path in TeraFlowSDN cannot be followed on the links it holds", assumed(read_back, "cam-1")[0])

    def test_radio_links_are_numbered_before_cables(self):
        net = TfsNetwork()
        for name in ("a", "b"):
            net.device(name, "packet-router", ports={"p1": "optical", "p2": "radio-mw"})
        net.link("a:p1", "b:p1", "LINKTYPE_FIBER", 10)                              # the cable comes first in TeraFlowSDN
        net.link("a:p2", "b:p2", "LINKTYPE_RADIO")
        net.service("on-fibre", "a:p1", "b:p1", 100, ["a:p1", "b:p1"])
        net.service("on-radio", "a:p1", "b:p1", 100, ["a:p2", "b:p2"])
        self.assertEqual(lines(write(read(net), Conditions()).text, "route"), ["route on-fibre a b:2", "route on-radio a b"])

    def test_which_services_are_traffic(self):
        net = pair("packet-router", "packet-router", gbps=10)
        for status in ("ACTIVE", "UPDATING", "SLA_VIOLATED", "PLANNED", "PENDING_REMOVAL", "UNDEFINED"):
            net.service(status.lower(), "a:p1", "b:p1", 10, status=f"SERVICESTATUS_{status}")
        net.service("local", "a:p1", "a:p1", 10)
        three = net.service("three-ends", "a:p1", "b:p1", 10)
        three["service_endpoint_ids"].append(net.endpoint_id("a:p1"))
        read_back = read(net)
        self.assertEqual(list(read_back.services), ["active", "updating", "sla_violated", "three-ends"])
        self.assertEqual(read_back.left_out, [{"service": "local", "reason": "both its ends are at a"}])
        self.assertIn("traffic between the first two of its 3 end points", assumed(read_back, "three-ends"))

    def test_a_device_that_is_disabled_is_said(self):
        net = pair()
        net.devices[0]["device_operational_status"] = "DEVICEOPERATIONALSTATUS_DISABLED"
        self.assertIn("a: TeraFlowSDN has it as disabled; it is simulated as working", read(net).notes)

    def test_the_class_of_a_service_on_a_radio_link(self):
        best_effort = "best effort, DSCP 0, in the queues of radio links: TeraFlowSDN does not hold its class"
        net = read(operator_network(), {**SITE_PLAN, "services": {"cam-1": {"dscp": 46}, "nobody": {"dscp": 1}}})
        self.assertEqual((net.services["cam-1"].dscp, net.services["cam-1"].origin["dscp"], net.services["tv"].dscp), (46, "site plan", 0))
        self.assertEqual([a.about for a in net.assumptions if a.assumed == best_effort], ["backup", "home-1", "upload-2", "tv"])
        self.assertIn('site plan: services."nobody" fits nothing in the network', net.notes)
        self.assertIn("flow cam-1 dc-west campus-east 150Mbps dscp=46", write(net, Conditions()).text)
        cable = pair("packet-router", "packet-router", gbps=10)
        cable.service("s", "a:p1", "b:p1", 10)
        self.assertNotIn(best_effort, assumed(read(cable), "s"))                    # a cable has one queue for all

    def test_a_way_goes_through_a_site_only_when_there_is_no_other(self):
        net = TfsNetwork()
        for name, kind in (("a", "packet-router"), ("b", "packet-router"), ("c", "packet-router"), ("d", "packet-router"), ("site", "datacenter")):
            net.device(name, kind, ports={"p1": "optical", "p2": "optical"})
        for a, b in (("a:p1", "site:p1"), ("site:p2", "b:p1"), ("a:p2", "c:p1"), ("c:p2", "d:p1"), ("d:p2", "b:p2")):
            net.link(a, b, gbps=10)
        read_back = read(net)
        way = read_back.shortest("a", "b")
        self.assertEqual(read_back.walk("a", way), ["a", "c", "d", "b"])
        read_back.links["c/p2==d/p1"].up = False
        self.assertEqual(read_back.walk("a", read_back.shortest("a", "b")), ["a", "site", "b"])


class OperatorNetworkTests(unittest.TestCase):
    """The whole invented network: every kind of equipment in one scenario."""

    def test_both_interfaces_of_the_controller_give_the_same_scenario(self):
        texts = [write(read(operator_network(), SITE_PLAN, source), Conditions(rain_mmh=60)).text for source in ("rfc8345", "tfs-api")]
        self.assertEqual(texts[0], texts[1])

    def test_the_scenario(self):
        net = read(operator_network(), SITE_PLAN, "rfc8345")
        text = write(net, Conditions(rain_mmh=60, packet_budget=10 ** 9)).text
        self.assertEqual(lines(text, "radio-model"), [
            "radio-model radio-mw-1 band=MW freq=18200 bw=56 carriers=1 maxmod=1024QAM minmod=QPSK txpower=20 antenna=0.6 nf=6 latency=50 duplex=fdd"])
        self.assertEqual(lines(text, "link"), ["link radio-1 radio-2 model=IP-50E distance=1500 queue=12500kB",      # 10 ms at 10 Gbps
                                               "link mw-1 mw-2 model=radio-mw-1 distance=6768.6 queue=548kB"])      # and at 438 Mbps
        self.assertEqual(lines(text, "wire"), [
            "wire dc-west radio-1 rate=10000Mbps delay=5us queue=62500kB queueback=12500kB medium=copper",      # 50 ms, the radio's port 10
            "wire radio-2 pe-west rate=10000Mbps delay=15us queue=12500kB queueback=62500kB medium=copper",     # 5 us of cable, half of 20 in the router
            "wire pe-west p-north rate=10000Mbps delay=314us queue=62500kB medium=fibre",           # 60 km
            "wire p-north pe-east rate=10000Mbps delay=240.5us queue=62500kB medium=fibre",         # 45 km
            "wire pe-west p-south rate=10000Mbps delay=608us queue=62500kB medium=fibre",           # 120 km
            "wire p-south tp-1 rate=10000Mbps delay=19.9us queue=62500kB queueback=12500kB medium=fibre",
            "wire tp-1 tp-2 rate=100000Mbps delay=475.5us queue=125000kB medium=fibre",             # 95 km between the transponders
            "wire tp-2 pe-east rate=10000Mbps delay=19.9us queue=12500kB queueback=62500kB medium=fibre",
            "wire pe-east mw-1 rate=1000Mbps delay=15us queue=6250kB queueback=1250kB medium=copper",
            "wire mw-2 campus-east rate=1000Mbps delay=5us queue=1250kB queueback=6250kB medium=copper",
            "wire pe-east olt-1 rate=10000Mbps delay=19.9us queue=62500kB medium=fibre",
            "wire olt-1 olt-1.split1 rate=2488Mbps rateback=1244Mbps delay=0us queue=15550kB queueback=7775kB medium=pon",      # shared by both ONTs
            "wire olt-1.split1 ont-1 rate=100Gbps delay=49.2us queue=1000p medium=pon",
            "wire olt-1.split1 ont-1 rate=100Gbps delay=549.2us queue=1000p medium=pon",            # the way back waits 500 us for a grant
            "wire olt-1.split1 ont-2 rate=100Gbps delay=49.2us queue=1000p medium=pon",
            "wire olt-1.split1 ont-2 rate=100Gbps delay=549.2us queue=1000p medium=pon",
            "wire pe-east pe-east.split1 rate=1000Mbps rateback=100Mbps delay=0us queue=6250kB queueback=625kB medium=coax",
            "wire pe-east.split1 cable-1 rate=100Gbps delay=14us queue=1000p medium=coax",
            "wire pe-east.split1 cable-1 rate=100Gbps delay=2514us queue=1000p medium=coax"])
        self.assertEqual(lines(text, "flow")[0], "flow cam-1 dc-west campus-east 150Mbps dscp=0 size=1400 start=0.5 stop=7.5 spacing=random")
        self.assertEqual(lines(text, "route"), [
            "route cam-1 dc-west radio-1 radio-2 pe-west p-north pe-east mw-1 mw-2 campus-east",
            "route backup dc-west radio-1 radio-2 pe-west p-south tp-1 tp-2 pe-east mw-1 mw-2 campus-east",
            "route home-1 dc-west radio-1 radio-2 pe-west p-north pe-east olt-1 olt-1.split1 ont-1",
            "route upload-2 ont-2 olt-1.split1:2 olt-1 pe-east p-north pe-west radio-2 radio-1 dc-west",
            "route tv dc-west radio-1 radio-2 pe-west p-north pe-east pe-east.split1 cable-1"])
        self.assertEqual(lines(text, "rain"), ["rain 2 4 60"])                                      # from 2 s, for 4 s
        self.assertNotIn("beacon-1", text)                                                          # nothing runs over it

    def test_what_is_assumed_about_it(self):
        net = read(operator_network(), SITE_PLAN, "rfc8345")
        self.assertEqual(assumed(net, "beacon-1"), ["a plain node: its type 'timing-beacon' is new to the twin"])
        self.assertEqual(assumed(net, "pe-west"), ["generic router values: 20 us to forward a packet, 50 ms of buffer"])
        self.assertEqual(assumed(net, "mw-1/air==mw-2/air"), ["a plain radio: 18.2 GHz, 56 MHz, up to 1024QAM"])
        self.assertEqual(assumed(net, "olt-1/pon-1==ont-1/pon"), [
            "generic pon values: 2488 Mbps towards the ends, 1244 Mbps towards the network, 500 us to wait for a turn to send"])
        self.assertIn("1 km long", assumed(net, "pe-east/cable==cable-1/wan"))
        self.assertEqual(assumed(net, "radio-1/rf-sector-1==radio-2/rf-sector-1"), [])              # our radio, and the plan has the distance
        self.assertIn("TeraFlowSDN holds no path for it", assumed(net, "tv")[0])
        self.assertEqual(net.left_out, [{"service": "no-rate", "reason": "no committed bandwidth"}])
        self.assertNotIn("planned-1", net.services)
        self.assertEqual((net.nodes["pe-west"].vendor, net.nodes["pe-west"].model), ("Halden Networks", "HR-900"))   # the chassis, not its optics
        self.assertEqual(net.services["cam-1"].slos, {"max_latency_ms": 5.0})

    def test_vendor_and_model_from_the_site_plan_when_the_inventory_is_empty(self):
        net = TfsNetwork()
        net.device("r1", "packet-router")
        net.device("r2", "packet-router", components=inventory("Halden Networks", "HR-900"))
        said = {"nodes": {"r1": {"vendor": "From the plan", "model": "P-1", "forwarding_us": 7}, "r2": {"vendor": "From the plan"}}}
        nodes = read(net, said).nodes
        self.assertEqual([(n.vendor, n.model, n.origin["vendor"]) for n in nodes.values()],
                         [("From the plan", "P-1", "site plan"), ("Halden Networks", "HR-900", "TeraFlowSDN")])
        self.assertEqual(nodes["r1"].params, {"forwarding_us": 7, "buffer_ms": 50})

    def test_an_offline_descriptor_file_stands_in_for_all_of_the_controller(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(operator_network().descriptors(), f)
        self.addCleanup(os.unlink, f.name)
        with mock.patch.dict(os.environ):
            os.environ.pop("TERAFLOW_URL", None)
            client = TfsApiClient(rest_url="http://127.0.0.1:9", timeout=1, descriptor_fallback_path=f.name)
            nodes, links = client.get_topology_model()
            records = TfsRecords(client, strict=True)
            net = read_network({"nodes": nodes, "links": links}, records, SitePlan(SITE_PLAN), source="descriptors")
            read_services(net, records.services(), records)
        live = read(operator_network(), SITE_PLAN)
        self.assertEqual(write(net, Conditions()).text, write(live, Conditions()).text)


class TimingTests(unittest.TestCase):
    def network(self, mbps):
        net = pair("packet-router", "packet-router", gbps=100)
        net.service("s", "a:p1", "b:p1", mbps)
        return read(net)

    def test_little_traffic_runs_as_planned(self):
        timing = plan_timing([self.network(100)], Conditions(rain_mmh=60))
        self.assertEqual((timing.sim_time_s, timing.start_s, timing.stop_s, timing.rain_start_s, timing.rain_s, timing.sample_s, timing.shortened),
                         (8, 0.5, 7.5, 2, 4, 0.1, False))

    def test_more_packets_than_the_budget_shorten_everything_alike(self):
        light, heavy = self.network(100), self.network(8000)                # 8000 Mbps for 7 s are 5 million packets
        timing = plan_timing([light, heavy], Conditions(rain_mmh=60))
        self.assertEqual((timing.sim_time_s, timing.start_s, timing.stop_s, timing.rain_start_s, timing.rain_s), (3.2, 0.2, 3.0, 0.8, 1.6))
        self.assertTrue(timing.shortened)
        self.assertEqual(lines(write(light, Conditions(rain_mmh=60), timing).text, "rain"), ["rain 0.8 1.6 60"])    # the same storm for both

    def test_a_shorter_storm_meets_shorter_radio_buffers(self):
        """With its buffer as long as before a radio would hide what a short storm costs, and another verdict would come out."""
        net = RadioTests().hop()
        net.service("s", "a:air", "b:air", 300)
        hop = read(net)

        def radio_queue_kb(budget, rain):
            conditions = Conditions(rain_mmh=rain, packet_budget=budget)
            timing = plan_timing([hop], conditions)
            return timing, int(re.search(r"queue=(\d+)kB", lines(write(hop, conditions, timing).text, "link")[0]).group(1))
        whole, kb = radio_queue_kb(10 ** 9, 80)
        self.assertEqual((whole.rain_s, kb), (4, 548))                              # 10 ms at 438 Mbps
        half, kb = radio_queue_kb(100000, 80)
        self.assertEqual((half.rain_s, kb), (2.12, round(548 * 0.53)))
        least, kb = radio_queue_kb(1000, 80)
        self.assertEqual((least.rain_s, kb), (0.4, 143))                            # room for 100 packets in any case
        dry, kb = radio_queue_kb(1000, 0)
        self.assertEqual((dry.sim_time_s, kb), (0.4, 548))                          # and without a storm all of it, in half the time

    def test_the_shortest_time_still_has_a_storm_that_costs_what_it_would(self):
        net = RadioTests().hop()
        net.service("s", "a:air", "b:air", 300)
        cable = pair(gbps=10)
        cable.service("s", "a:p1", "b:p1", 300)
        for network, window, sim_time, storm_s, part in ((net, (2, 6), 8, 0.4, 0.1), (net, (0.75, 2.25), 3, 0.4, 4 / 15), (net, (2, 2.2), 8, 0.2, 1),
                                                         (net, (15, 45), 60, 1.5, 0.05), (cable, (2, 6), 8, 0.2, 0.05)):
            conditions = Conditions(80, window, sim_time, packet_budget=100)
            self.assertAlmostEqual(plan_timing([read(network)], conditions).rain_s, storm_s)
            self.assertIn(f" packets over links in {sim_time * part:g} s", too_much_traffic(read(network), conditions))

    def test_there_is_a_shortest_time_and_its_buffers_are_short_too(self):
        timing = plan_timing([self.network(90000)], Conditions(rain_mmh=60, packet_budget=1000))
        self.assertEqual((timing.stop_s, timing.most_buffer_ms), (0.375, 17.5))
        self.assertGreaterEqual(round(timing.sim_time_s - timing.stop_s, 4), 0.035)     # what is in a full buffer still arrives


if __name__ == "__main__":
    unittest.main()
