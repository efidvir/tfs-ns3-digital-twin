"""
From TeraFlowSDN to the neutral model
=====================================
The twin's sync gives devices and links (tfs_api_client.get_topology_model, rfc8345_import); their
records in TeraFlowSDN's own API say what they are; the equipment files say how such a thing is
simulated; the site plan adds what only the operator knows.

A value comes from the first that has it, and the model keeps which one it was:
  vendor, model       TeraFlowSDN's inventory (hardware rules, components), site plan
  medium              site plan, an optical link, link type, port types, a radio sector port, the kinds at both ends
  rates, lengths      site plan, TeraFlowSDN, equipment file, assumed
  a radio's settings  site plan, TeraFlowSDN (RFC 8561 view, the driver's rules), equipment file
A radio has no rate of its own: what is known of it decides. Where the channel or the number of carriers
is not, the radio gets those that carry the capacity somebody holds for the link.
Whatever is assumed goes to `Network.assumptions`, what is known and cannot be used to `Network.notes`.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple, Union

from . import kinds
from .equipment import PRODUCT_SETTINGS, Equipment, Profile, product_name
from .model import RADIO_MEDIA, SHARED_MEDIA, Link, Network, Node, Service, unique_names
from .paths import ASSUMED, TFS, set_path, settle
from .plan import DEFAULTS, SitePlan, new_rates
from .radio import HIGHEST_FREQUENCY_MHZ, clear_sky_mbps, give_capacity, in_words, is_range, lowest_below, wrong
from .records import TfsRecords, chassis, device_of, port_of, position, distance_m, radio_settings, rules_of, uuid_of

PLAN = "site plan"
TFS_CAPACITY = f"{TFS} capacity"
RATE_IS_SET = "total_capacity_gbps of the link in TeraFlowSDN, or site plan links.<link>.rate_mbps"
RADIO_IS_SET = "an equipment file for the radio, or site plan links.<link>.radio"


def read_network(topology: Dict[str, Any], records: TfsRecords, plan: Optional[SitePlan] = None,
                 equipment: Optional[Equipment] = None, source: Optional[str] = None,
                 synced_at: Optional[float] = None) -> Network:
    """
    topology   the twin's last sync: {"nodes": [...], "links": [...]}
    source     where it came from: "rfc8345", "tfs-api" or "descriptors"
    """
    return _Reader(topology, records, plan or SitePlan(), equipment or Equipment.from_environment(), source, synced_at).read()


# ── devices and links ────────────────────────────────────────────────────────

class _Reader:
    def __init__(self, topology: Dict[str, Any], records: TfsRecords, plan: SitePlan, equipment: Equipment,
                 source: Optional[str], synced_at: Optional[float]):
        self.devices, self.synced_links = topology.get("nodes") or [], topology.get("links") or []
        self.records, self.plan, self.equipment = records, plan, equipment
        self.typed = source != "rfc8345"        # RFC 8345 does not say what a node is, the import only marks the radios
        self.net = Network(origin=source, synced_at=synced_at, notes=list(topology.get("notes") or []))
        self.ports: Dict[str, Dict[str, Dict[str, Any]]] = {}       # device, port name -> TeraFlowSDN's record of the port

    def read(self) -> Network:
        names = unique_names([str(d.get("name") or d.get("uuid")) for d in self.devices])
        by_uuid = {}
        for device, name in zip(self.devices, names):
            self.net.nodes[name] = self._node(device, name)
            by_uuid[str(device.get("uuid") or device.get("name"))] = name
        for lk in self.synced_links:
            a, b = by_uuid.get(str(lk.get("src_uuid"))), by_uuid.get(str(lk.get("dst_uuid")))
            if a and b:
                self._link(lk, a, b)
        self._hops_inside_devices()
        self._settings_of_generic_radios()
        self.net.notes += self.records.problems + [f"equipment files: {p}" for p in self.equipment.problems]
        self.net.notes += [f"site plan: {entry} fits nothing in the network" for entry in self.plan.unmatched("nodes", "links")]
        self.net.notes += self.plan.unknown
        return self.net

    # ── one device ───────────────────────────────────────────────────────────

    def _node(self, device: Dict[str, Any], name: str) -> Node:
        record = self.records.device(device.get("uuid") or device.get("name"), device.get("name"))
        node = Node(name, tfs_name=str(device.get("name") or device.get("uuid")), synced=device,
                    uuid=uuid_of(record, "device_id", "device_uuid") or str(device.get("uuid") or ""),
                    tfs_type=record.get("device_type") or (device.get("device_type") if self.typed else None),
                    drivers=[kinds.driver_name(d) for d in record.get("device_drivers") or []])
        ports = record.get("device_endpoints") or device.get("endpoints") or []
        node.ports = {port_of(p.get("endpoint_id") or {}): str(p.get("name") or port_of(p.get("endpoint_id") or {})) for p in ports}
        self.ports[name] = dict(zip(node.ports.values(), ports))
        said = self.plan.node([node.tfs_name, name, node.uuid])
        self._identity(node, record, said)
        self._kind(node, said)
        self._profile(node, said)
        if record.get("device_operational_status") in (1, "DEVICEOPERATIONALSTATUS_DISABLED"):
            self.net.notes.append(f"{name}: TeraFlowSDN has it as disabled; it is simulated as working")
        return node

    def _identity(self, node: Node, record: Dict[str, Any], said: Dict[str, Any]) -> None:
        """Vendor and model: hardware rules, the chassis in the inventory, site plan."""
        rules = rules_of(record)
        sources = [rules.get("/device/hardware_info"), rules.get("/device/capabilities"), chassis(record),
                   rules.get("_connect/settings")]
        for key in ("vendor", "model"):
            found = next((s[key] for s in sources if isinstance(s, dict) and s.get(key)), None)
            if found or said.get(key):
                setattr(node, key, str(found or said[key]))
                node.origin[key] = TFS if found else PLAN

    def _kind(self, node: Node, said: Dict[str, Any]) -> None:
        marked = bool(node.synced.get("is_ceragon"))
        sector = any(map(kinds.is_radio_port, node.ports.values())) or (marked and not self.typed)
        by_type = kinds.kind_of(node.tfs_type, node.drivers)
        if said.get("kind"):
            node.kind, node.origin["kind"] = said["kind"], PLAN
        elif sector or kinds.CERAGON_DRIVER in node.drivers:
            node.kind, node.origin["kind"] = "radio", TFS
        elif marked and self._is_product(node):     # a radio of ours by name and model, whatever type it was given
            node.kind, node.origin["kind"] = "radio", TFS
        else:
            node.kind, node.origin["kind"] = by_type or "other", TFS if by_type else ASSUMED

    def _is_product(self, node: Node) -> bool:
        profile = self.equipment.for_node(Node(node.name, kind="radio", vendor=node.vendor, model=node.model))
        return profile is not None and bool(profile.radio.get("product"))

    def _profile(self, node: Node, said: Dict[str, Any]) -> None:
        profile = self._chosen(said, node.name) or self.equipment.for_node(node)
        if node.kind == "other" and profile is not None and profile.kind != "other":
            node.kind, node.origin["kind"] = profile.kind, _file(profile)
        if profile is not None:
            node.profile, node.origin["profile"] = profile.id, _file(profile)
            node.product = product_name(profile, node.model)
            node.params = self.equipment.simulation(profile)
            if not profile.partner and profile.generic:
                self._assume_generic(node)
        for key in ("forwarding_us", "buffer_ms"):
            if key in said:
                node.params[key], node.origin[key] = said[key], PLAN

    def _assume_generic(self, node: Node) -> None:
        where = "an equipment file for its vendor and model, or site plan nodes.<device>"
        if node.kind == "other":
            why = f"its type '{node.tfs_type}' is new to the twin" if node.tfs_type else "TeraFlowSDN does not say what it is"
            self.net.assume(node.name, f"a plain node: {why}", "site plan nodes.<device>.kind, or an equipment file that names the type")
        elif node.kind == "controller":
            self.net.assume(node.name, "a plain node: the network behind this controller is not simulated", where)
        elif node.kind != "site":
            self.net.assume(node.name, f"generic {node.kind} values: {node.params['forwarding_us']:g} us to forward a packet, "
                            f"{node.params['buffer_ms']:g} ms of buffer", where)

    def _chosen(self, said: Dict[str, Any], about: str) -> Optional[Profile]:
        """The profile the site plan names."""
        profile = self.equipment.named(said["profile"]) if said.get("profile") else None
        if said.get("profile") and profile is None:
            raise ValueError(f"site plan: {about} names the profile '{said['profile']}', which no equipment file has")
        return profile

    # ── one link ─────────────────────────────────────────────────────────────

    def _link(self, lk: Dict[str, Any], a: str, b: str) -> None:
        tfs_name = str(lk.get("name") or lk.get("uuid") or f"{a}=={b}")
        record = self.records.link(lk.get("uuid"), tfs_name)
        if a == b:
            self.net.notes.append(f"link {tfs_name} joins {a} to itself: left out")
            return
        if kinds.link_type_name(record.get("link_type")) == kinds.MANAGEMENT_LINK:
            self.net.notes.append(f"link {tfs_name} is a management link, which carries no service: left out")
            return
        name, number = tfs_name, 2
        while name in self.net.links:
            name, number = f"{tfs_name} ({number})", number + 1
        link = Link(name, a, b, a_port=_port(lk.get("src_endpoint")), b_port=_port(lk.get("dst_endpoint")), synced=lk,
                    uuid=uuid_of(record, "link_id", "link_uuid") or str(lk.get("uuid") or ""))
        said, _ = self._said(link)
        link.up = said.get("state") != "down"
        band = self._medium(link, record, said)
        self._length(link, said)
        if link.medium in RADIO_MEDIA:
            self._radio(link, band)
        else:
            self._wire(link)
        self.net.links[name] = link

    def _ends(self, link: Link) -> Tuple[Node, Node]:
        return self.net.nodes[link.a], self.net.nodes[link.b]

    def _port_records(self, link: Link) -> List[Dict[str, Any]]:
        return [self.ports[node].get(port or "", {}) for node, port in ((link.a, link.a_port), (link.b, link.b_port))]

    def _said(self, link: Link) -> Tuple[Dict[str, Any], bool]:
        """What the site plan says of a link, and whether it says it from the second end to the first."""
        a, b = self._ends(link)
        return self.plan.link([link.name, link.uuid], link.names_back, [a.tfs_name, a.name], [b.tfs_name, b.name])

    def _medium(self, link: Link, record: Dict[str, Any], said: Dict[str, Any]) -> Optional[str]:
        """Sets the medium by the first that answers, and returns the band when a radio port names it."""
        a, b = self._ends(link)
        types = [p.get("endpoint_type") for p in self._port_records(link)]
        sector = kinds.is_radio_port(link.a_port) or kinds.is_radio_port(link.b_port)
        by_kinds = kinds.medium_by_kinds(a.kind, a.tfs_type, b.kind, b.tfs_type)
        answers = [
            (said.get("medium"), PLAN),
            ("fibre" if "optical" in link.synced else None, f"{TFS} optical link"),
            (kinds.MEDIUM_OF_LINK_TYPE.get(kinds.link_type_name(record.get("link_type"))), f"{TFS} link type"),
            (kinds.medium_of_ports(types), f"{TFS} port types"),
            ("microwave" if sector else None, f"{TFS} radio port"),
            (None if any(map(kinds.is_ethernet, types)) else by_kinds, "the devices at both ends"),
            ("unknown", ASSUMED),
        ]
        link.medium, link.origin["medium"] = next((m, origin) for m, origin in answers if m)
        if link.medium == "fibre" and by_kinds == "pon" and link.origin["medium"] != PLAN:
            link.medium = "pon"         # the fibre between an OLT and its ONTs
        if link.medium == "unknown":
            self.net.assume(link.name, "a plain cable: nobody says what the link is",
                            "site plan links.<link>.medium, or link_type in TeraFlowSDN")
        return next(filter(None, map(kinds.port_band, types)), None)

    def _length(self, link: Link, said: Dict[str, Any]) -> None:
        ends = [position(p) for p in self._port_records(link)]
        metres = round(distance_m(*ends), 1) if all(ends) else None
        is_radio = link.medium in RADIO_MEDIA
        held = (link.synced.get("optical") or {}).get("length")
        if "length_m" in said:
            link.length_m, link.origin["length_m"] = float(said["length_m"]), PLAN
        elif held:
            link.length_m, link.origin["length_m"] = 1000.0 * held, f"{TFS} optical link"
            self.net.assume(link.name, f"{held:g} km long: TeraFlowSDN holds the length {held:g} and no unit", "site plan links.<link>.length_m")
        elif metres is not None and (metres >= 10 or not is_radio):     # closer radios share one position: the site's
            link.length_m, link.origin["length_m"] = metres, f"{TFS} port positions"
            if not is_radio:
                self.net.assume(link.name, "as long as the straight line between its ends", "site plan links.<link>.length_m")

    def _assume_length(self, link: Link, metres: float) -> None:
        if link.length_m is None:
            link.length_m, link.origin["length_m"] = float(metres), ASSUMED
            self.net.assume(link.name, f"{metres / 1000:g} km long", "site plan links.<link>.length_m")

    def _wire(self, link: Link) -> None:
        said, from_b = self._said(link)
        profile = self._chosen(said, link.name) or self.equipment.for_medium(link.medium)
        values = self.equipment.simulation(profile)
        link.profile, link.origin["profile"] = profile.id, _file(profile)
        self._assume_length(link, values["length_m"])
        link.delay_us, link.origin["delay_us"] = round(link.length_m * values["us_per_km"] / 1000.0, 3), _file(profile)
        link.loss_pct, link.origin["loss_pct"] = float(values["loss_pct"]), _file(profile)
        for key in ("delay_us", "loss_pct"):
            if key in said:
                setattr(link, key, float(said[key]))
                link.origin[key] = PLAN
        if link.medium in SHARED_MEDIA:
            link.head = self._head(link)
            # the wait belongs to the ends: between an OLT and a splitter that is a device there is none
            if not self.net.is_splitter(link.other(getattr(link, link.head))):
                link.grant_delay_us = float(values.get("grant_delay_us", 0))
        self._rates(link, values, _file(profile))
        self._rates_said(link, said, from_b)
        self._assume_rates(link, "" if profile.partner else _file(profile))

    def _held(self, link: Link) -> Optional[Tuple[float, float]]:
        """The capacity TeraFlowSDN holds in each direction, in Mbps. It holds a cable as two links, each with its own."""
        def gbps(record: Dict[str, Any], synced: Dict[str, Any]) -> float:
            said = record.get("total_capacity_gbps") or (record.get("attributes") or {}).get("total_capacity_gbps")
            return float(said or (synced.get("capacity_source") == "rfc8795-te" and synced.get("total_capacity_gbps")) or 0.0)
        there = gbps(self.records.link(link.uuid, link.synced.get("name")), link.synced)
        back = gbps(self.records.link(*link.names_back), link.reverse)
        return (1000.0 * (there or back), 1000.0 * (back or there)) if there or back else None

    def _rates(self, link: Link, values: Dict[str, float], file: str) -> None:
        """TeraFlowSDN's capacity, the medium's own rates, the speed in the port types, the default."""
        held = self._held(link)
        speeds = [s for s in (kinds.port_speed_mbps(p.get("endpoint_type")) for p in self._port_records(link)) if s]
        if held:
            (there, back), origin = held, TFS_CAPACITY
        elif "rate_mbps" in values:
            there = back = float(values["rate_mbps"])
            origin = file
        elif speeds:
            there = back = min(speeds)
            origin = f"{TFS} port types"
        else:
            between_optics = "optical" in link.synced or {n.kind for n in self._ends(link)} == {"optical"}
            there = back = 1000.0 * self.plan.positive("optical_rate_gbps" if between_optics else "wire_rate_gbps")
            origin = ASSUMED
        link.origin["rate_mbps"] = link.origin["rate_back_mbps"] = origin
        if link.head and there == back and values.get("rate_up_mbps", there) < there:       # both the same: nobody meant the way back
            link.origin["rate_mbps" if link.head == "b" else "rate_back_mbps"] = file
            there, back = (values["rate_up_mbps"], back) if link.head == "b" else (there, values["rate_up_mbps"])
        link.rate_ab_mbps, link.rate_ba_mbps = float(there), float(back)

    def _rates_said(self, link: Link, said: Dict[str, Any], from_b: bool) -> None:
        """What the site plan says instead, in the direction it says it."""
        there, back = said.get("rate_mbps"), said.get("rate_back_mbps")
        if not (there or back):
            return
        now = (link.rate_ab_mbps, link.rate_ba_mbps)
        new = new_rates(now[::-1] if from_b else now, there, back)
        new = new[::-1] if from_b else new
        for key, before, after, named in zip(("rate_mbps", "rate_back_mbps"), now, new, (back, there) if from_b else (there, back)):
            if named or after != before:
                link.origin[key] = PLAN
        link.rate_ab_mbps, link.rate_ba_mbps = map(float, new)

    def _assume_rates(self, link: Link, file: str) -> None:
        """The rates nobody gave, and those a medium has by itself when they are our plain values."""
        rates = {"rate_mbps": (link.rate_ab_mbps, link.b), "rate_back_mbps": (link.rate_ba_mbps, link.a)}
        head = getattr(link, link.head) if link.head else None

        def told(origin: str) -> List[str]:
            mine = [rates[key] for key in rates if link.origin[key] == origin]
            if head:
                return [f"{rate:g} Mbps towards the {'network' if to == head else 'ends'}" for rate, to in sorted(mine, key=lambda x: x[1] == head)]
            return [f"{mine[0][0]:g} Mbps each way"] if len(mine) == 2 and mine[0][0] == mine[1][0] else [f"{rate:g} Mbps towards {to}" for rate, to in mine]

        unknown, generic = told(ASSUMED), told(file)
        if unknown:
            self.net.assume(link.name, f"{', '.join(unknown)}: TeraFlowSDN gives no capacity", RATE_IS_SET)
        if link.grant_delay_us and file:
            generic.append(f"{link.grant_delay_us:g} us to wait for a turn to send")
        if generic:
            self.net.assume(link.name, f"generic {link.medium} values: {', '.join(generic)}",
                            f"an equipment file for the medium, or {RATE_IS_SET}")

    def _head(self, link: Link) -> str:
        """The end of a shared medium towards the network: the OLT, or the device that is not the customer's."""
        a, b = (node.kind for node in self._ends(link))
        order = ("olt", "router", "switch", "optical", "firewall", "controller", "radio", "other", "ont", "site")
        if a == b:
            self.net.assume(link.name, f"{link.a} is the end towards the network", "site plan links.<link>.rate_mbps and rate_back_mbps")
        return "a" if order.index(a) <= order.index(b) else "b"

    # ── radio links ──────────────────────────────────────────────────────────

    def _radio(self, link: Link, band: Optional[str]) -> None:
        """The radio at both ends: a product the NS-3 module has in its portfolio, or a set of values."""
        said, _ = self._said(link)
        own, reported = said.get("radio") or {}, self._reported(link)
        profile, model = self._radio_profile(link, said)
        band = self._band(link, own, band, reported, profile)
        plain = self.equipment.for_band(band)
        product = product_name(profile, model) if profile else None
        link.profile, link.origin["profile"] = (profile or plain).id, _file(profile or plain)
        values = self.equipment.of_product(profile.radio["product"]) if product else plain.radio
        link.radio = {**values, **(profile.radio if profile else {}), **link.radio, **reported, **own, "band": band}
        link.buffer_ms = self.equipment.simulation(profile or plain)["buffer_ms"]
        lowest, highest = link.radio["min_modulation"], link.radio["max_modulation"]
        if not is_range(lowest, highest):
            link.radio["min_modulation"] = lowest_below(highest)
            if "min_modulation" in {**(profile.radio if profile else {}), **reported, **own}:       # somebody's word, and not only the plain value
                self.net.notes.append(f"{link.name}: {lowest} as its lowest modulation does not go with {highest} as the highest: not used")
        if product:
            link.radio["product"] = product
            self._settings_a_product_has_itself(link, own)
        elif profile:
            link.origin.update({f"radio.{k}": _file(profile) for k in profile.radio})
        link.origin.update({f"radio.{k}": TFS for k in reported})
        link.origin.update({f"radio.{k}": PLAN for k in own})
        if link.origin["medium"] != PLAN:
            link.medium = kinds.BAND_MEDIUM[link.radio["band"]]
        self._capacity(link, said, profile, product)
        if link.length_m is None and "hop_distance_m" in self.plan.written:
            link.length_m, link.origin["length_m"] = float(self.plan.written["hop_distance_m"]), f"{PLAN} hop_distance_m"
        self._assume_length(link, DEFAULTS["hop_distance_m"] if product else
                            self.equipment.simulation(self.equipment.for_medium(link.medium))["length_m"])
        if not product and link.radio["frequency_mhz"] > HIGHEST_FREQUENCY_MHZ:
            self._radio_as_wire(link)

    def _reported(self, link: Link) -> Dict[str, Any]:
        """What TeraFlowSDN holds of the radios at both ends, the first end last."""
        reported: Dict[str, Any] = {}
        for node, port in ((self._ends(link)[1], link.b_port), (self._ends(link)[0], link.a_port)):
            for key, value in radio_settings(self.records.device(node.uuid, node.tfs_name), port).items():
                problem = wrong(key, value)
                if problem:
                    self.net.notes.append(f"{link.name}: {key} of {node.name} in TeraFlowSDN {problem}: not used")
                else:
                    reported[key] = value
        return reported

    def _capacity(self, link: Link, said: Dict[str, Any], profile: Optional[Profile], product: Optional[str]) -> None:
        """
        Gives the radio the capacity somebody holds for the link, where what is known of the radio leaves
        room for it, and says what the radio was taken for.
        """
        in_file = profile.radio if profile and not product else {}
        wanted, origin = self._wanted_capacity(link, said, in_file)
        carries = ""
        if wanted:
            mbps, limit = float(min(wanted)), in_file.get("capacity_mbps") if origin == TFS_CAPACITY else None
            if not product and not (limit and limit < mbps) and give_capacity(link, mbps):
                link.origin["rate_mbps"], carries = origin, f", to carry the {mbps:g} Mbps of the link ({origin})"
            elif abs(clear_sky_mbps(link.radio) - mbps) > 0.01 * mbps:
                self.net.notes.append(f"{link.name}: {mbps:g} Mbps ({origin}) are not used: with the values its radio has it carries "
                                      f"{round(clear_sky_mbps(link.radio), 1):g} Mbps in clear weather, and that is simulated")
            if min(wanted) != max(wanted):
                self.net.notes.append(f"{link.name}: {wanted[0]:g} Mbps and {wanted[1]:g} Mbps back ({origin}): a radio link is simulated as "
                                      "fast both ways, with the lower one")
        if profile is None:
            self.net.assume(link.name, f"a plain radio: {in_words(link.radio)}{carries}", RADIO_IS_SET)
        elif carries and not {"radio.channel_mhz", "radio.carriers"} <= set(link.origin):
            self.net.assume(link.name, f"a radio of {in_words(link.radio)}{carries}", RADIO_IS_SET)

    def _wanted_capacity(self, link: Link, said: Dict[str, Any], in_file: Dict[str, Any]) -> Tuple[List[float], str]:
        """The capacity of a radio link, there and back, by the first that gives one, and who that is."""
        by_plan = [said.get("rate_mbps"), said.get("rate_back_mbps")]
        if not any(by_plan):
            by_plan = [(said.get("radio") or {}).get("capacity_mbps")]
        if any(by_plan):
            return list(filter(None, by_plan)), PLAN
        if self._held(link):
            return list(self._held(link)), TFS_CAPACITY
        # in a file it is the limit of the equipment, and more than that only where the file has no channel and no carriers
        if in_file.get("capacity_mbps") and not {"channel_mhz", "carriers"} & set(in_file):
            return [in_file["capacity_mbps"]], link.origin["profile"]
        return [], ""

    def _radio_as_wire(self, link: Link) -> None:
        """A radio above the frequencies NS-3 has propagation for: what it carries in clear weather, as a cable."""
        rate = round(clear_sky_mbps(link.radio), 1)
        air = self.equipment.simulation(self.equipment.for_medium(link.medium))
        self.net.notes.append(f"{link.name}: NS-3 has no propagation above {HIGHEST_FREQUENCY_MHZ / 1000:g} GHz, and this radio sends at "
                              f"{link.radio['frequency_mhz'] / 1000:g} GHz: it is simulated as a cable of {rate:g} Mbps, and rain does nothing to it")
        link.rate_ab_mbps = link.rate_ba_mbps = rate
        link.delay_us = round(link.length_m * air["us_per_km"] / 1000.0 + link.radio.get("latency_us", 0.0), 3)
        link.radio = {}

    def _settings_a_product_has_itself(self, link: Link, own: Dict[str, Any]) -> None:
        fixed = [k for k in own if k not in PRODUCT_SETTINGS and k != "band"]
        if fixed:
            self.net.notes.append(f"{link.name}: {link.radio['product']} is simulated with its own {' and '.join(fixed)}, not the site plan's")

    def _radio_profile(self, link: Link, said: Dict[str, Any]) -> Tuple[Optional[Profile], Optional[str]]:
        """(profile, model): what the site plan says of the link, else the radio at its ends."""
        profile = self._chosen(said, link.name)
        if profile is None and (said.get("vendor") or said.get("model")):
            profile = self.equipment.for_node(Node("", kind="radio", vendor=said.get("vendor"), model=said.get("model")))
        if profile is not None:
            return profile, said.get("model")
        known = [n for n in self._ends(link) if n.kind == "radio" and (n.profile or n.vendor or n.model)]
        profiles = [self.equipment.named(n.profile) if n.profile else None for n in known]
        if len(known) == 2 and profiles[0] is not profiles[1]:
            names = [f"{n.vendor or ''} {n.model or n.name}".strip() for n in known]
            if not all(profiles) or profiles[0].radio.get("band") != profiles[1].radio.get("band"):
                self.net.assume(link.name, f"two equal radios: {names[0]} and {names[1]}, which TeraFlowSDN has at its ends, do not go together", RADIO_IS_SET)
                return None, None
            if known[0].product and known[1].product:
                link.radio["product_b"] = known[1].product          # NS-3 has both in its portfolio: each end is what it is
            else:
                self.net.assume(link.name, f"two {names[0]}, though its other end is {names[1]}", RADIO_IS_SET)
        return next(((p, n.model) for p, n in zip(profiles, known) if p), (None, None))

    @staticmethod
    def _band(link: Link, own: Dict[str, Any], port_band: Optional[str], reported: Dict[str, Any], profile: Optional[Profile]) -> str:
        """By a frequency somebody has set, else by the radio, else by the type of its port."""
        frequency = own.get("frequency_mhz") or reported.get("frequency_mhz")
        return (own.get("band") or (kinds.band_of_frequency(frequency) if frequency else None)
                or (profile.radio.get("band") if profile else None) or port_band or ("E" if link.medium == "millimetre-wave" else "MW"))

    def _hops_inside_devices(self) -> None:
        """
        The controller of a microwave network is one device in TeraFlowSDN with its radio hop inside: two
        cables and no radio link. The hop is simulated on the second of the two links.
        """
        for node in self.net.nodes.values():
            links = [lk for lk in self.net.links.values() if node.name in (lk.a, lk.b)]
            radio = any(lk.medium in RADIO_MEDIA or kinds.is_radio_port(lk.a_port) or kinds.is_radio_port(lk.b_port) for lk in links)
            if not str(node.tfs_type or "").endswith("microwave-radio-system") or node.product or radio or not links:
                continue
            if len(links) != 2:
                self.net.notes.append(f"{node.name} is a microwave network shown as one device, and its radio hops are not "
                                      'simulated. The site plan can say which links are hops: links.<link>.medium "microwave"')
                continue
            link = links[1]
            if link.origin["medium"] == PLAN:
                continue
            self.net.assumptions = [x for x in self.net.assumptions if x.about != link.name]
            self.net.assume(link.name, f"the radio hop inside {node.name}, which TeraFlowSDN shows as one device",
                            "site plan links.<link>.medium")
            link.medium, link.origin["medium"] = "microwave", ASSUMED
            link.rate_ab_mbps = link.rate_ba_mbps = link.delay_us = link.head = None
            link.loss_pct = link.grant_delay_us = 0.0
            if link.origin["length_m"] == ASSUMED:
                link.length_m = None
            for key in ("rate_mbps", "rate_back_mbps", "delay_us", "loss_pct"):
                link.origin.pop(key)
            self._radio(link, None)

    def _settings_of_generic_radios(self) -> None:
        """A radio without a profile of its own has the one of its radio link."""
        for link in self.net.links.values():
            for node in self._ends(link):
                if link.is_radio and node.kind == "radio" and not node.profile:
                    node.profile, node.origin["profile"] = link.profile, link.origin["profile"]
        for node in self.net.nodes.values():
            node.params = node.params or self.equipment.simulation(self.equipment.for_band("MW"))


# ── services ─────────────────────────────────────────────────────────────────

def read_services(network: Network, services: List[Dict[str, Any]], records: TfsRecords, plan: Optional[SitePlan] = None) -> None:
    """TeraFlowSDN's services that carry traffic, each from its first end point to its second at its committed capacity."""
    plan, problems, carrying = plan or SitePlan(), len(records.problems), []
    for record in services:
        state = kinds.service_state((record.get("service_status") or {}).get("service_status"))
        if state in kinds.CARRYING:
            carrying.append((str(record.get("name") or uuid_of(record, "service_id", "service_uuid")), state, record))
    for safe, (name, state, record) in zip(unique_names([name for name, _, _ in carrying]), carrying):
        service = _service(network, safe, name, state, record, records)
        if isinstance(service, str):
            network.left_out.append({"service": name, "reason": service})
            continue
        if not service.rate_mbps:
            network.left_out.append({"service": name, "reason": "no committed bandwidth"})
        said = plan.service([name, safe, service.uuid])
        if "dscp" in said:
            service.dscp, service.origin["dscp"] = said["dscp"], PLAN
        set_path(network, service, records.path_hops(record))
        network.services[safe] = service
    settle(network)
    network.notes += records.problems[problems:]
    network.notes += [f"site plan: {entry} fits nothing in the network" for entry in plan.unmatched("services")]


def _service(network: Network, safe: str, name: str, state: str, record: Dict[str, Any], records: TfsRecords) -> Union[Service, str]:
    """The service, or why the record is no traffic in this network."""
    ends = record.get("service_endpoint_ids") or []
    if len(ends) < 2:
        return "fewer than two endpoints"
    nodes = [_node_at(network, records, device_of(end)) for end in ends[:2]]
    if None in nodes:
        return "endpoints outside the synced topology"
    if nodes[0] == nodes[1]:
        return f"both its ends are at {network.nodes[nodes[0]].tfs_name}"
    service = Service(safe, *nodes, tfs_name=name, state=state, uuid=uuid_of(record, "service_id", "service_uuid"),
                      kind=str(record.get("service_type") or "").replace("SERVICETYPE_", ""))
    if len(ends) > 2:
        network.assume(safe, f"traffic between the first two of its {len(ends)} end points", "add-service changes for the others")
    for constraint in record.get("service_constraints") or []:
        if "sla_capacity" in constraint:
            service.rate_mbps = float(constraint["sla_capacity"]["capacity_gbps"]) * 1000.0
            service.origin["rate_mbps"] = TFS
        if "sla_latency" in constraint:
            service.slos["max_latency_ms"] = float(constraint["sla_latency"]["e2e_latency_ms"])
    return service


def _node_at(network: Network, records: TfsRecords, device: str) -> Optional[str]:
    names = [device, records.device(device).get("name")]
    return next((n.name for n in network.nodes.values() if n.uuid in names or n.tfs_name in names), None)


# ── small things ─────────────────────────────────────────────────────────────

def _file(profile: Profile) -> str:
    return f"{profile.file} {profile.id}"


def _port(name: Any) -> Optional[str]:
    return None if name in (None, "", "port-0") else str(name)      # port-0: the sync's word for "not said"

