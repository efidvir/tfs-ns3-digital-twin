# How any equipment is simulated, and how to add a vendor

The twin simulates whatever network a TeraFlowSDN controller holds. It does not need a driver of ours for
that, and no code for a new vendor. This page says how a device or link becomes part of the simulation, how
one file adds a vendor, and what a partner has to fill in.

`GET /api/v1/twin/equipment` shows the result for the network at hand: what every device and link was taken
for, which profile it got, where each value came from, and what was assumed.

## From TeraFlowSDN to a simulation

1. **What is it?** The device type decides, then the driver. The result is one of ten *kinds*.
2. **What joins two devices?** The first that answers: site plan, TeraFlowSDN's list of optical links, link type, port
   types, a radio sector port, the kinds at both ends. The result is a *medium*.
3. **How is that simulated?** The most specific *profile* in the equipment files says it.
4. **What is known better?** What TeraFlowSDN reports wins over the profile. The site plan wins over both.
   What nobody says is assumed, and every answer lists it under `assumptions`.

### Kinds of devices

| Kind | TeraFlowSDN device types (also with `emu-`) | Simulated as | Generic values |
|---|---|---|---|
| `site` | `datacenter`, `client`, `computer`, `virtual-machine`, `oran-cu`, `oran-du`, `oran-cn`, `network`, `morpheus` | a node where traffic starts and ends | no forwarding time |
| `router` | `packet-router`, `packet-pop` | a node with a forwarding time and a buffer in front of every port | 20 us, 50 ms |
| `switch` | `packet-switch`, `p4-switch`, `smartnic` | the same | 5 us, 10 ms |
| `firewall` | `packet-firewall` | the same | 50 us, 50 ms |
| `radio` | `microwave-radio-system`, `packet-radio-router`, `ceragon-wireless`, or any device with the Ceragon driver or an `rf-sector-*` port | the end of a radio link | see *Radio links* |
| `optical` | `optical-roadm`, `optical-transponder`, `open-line-system`, `openroadm`, `optical-openroadm`, `xr-constellation`, `optical-fgotn`, `optical-splitter`, `dscm`, `qkd-node` | a node with a forwarding time (framing, error correction) | 10 us, a splitter 0 |
| `olt`, `ont` | `optical-olt`, `optical-ont` | the two ends of a passive optical network | 10 us, 50 ms |
| `controller` | `ip-sdn-controller`, `nce`, `teraflowsdn`, `ietf-slice`, `openflow-ryu-controller` | a plain node: it stands for a network that is not simulated | none |
| `other` | a type the twin has never seen | a plain node, and the answer says so | none |

A forwarding time is added to the links of a device, half to each, so a packet that passes gets all of it.

### Media

| Medium | Taken from | Simulated as | Generic values |
|---|---|---|---|
| `fibre`, `copper` | `LINKTYPE_FIBER`, `LINKTYPE_COPPER`, an optical link; port types such as `optical`, `copper`, `10GBASE-LR` | a wire: the delay of its length, loss, and per direction a rate and the buffer of the port that sends | 4.9 and 5 us/km |
| `pon` | an OLT and an ONT, or a splitter, at the ends; a port type such as `gpon` | a wire with the shared rates to a splitter, and from there wires to every ONT; the way back waits for a grant | 2488 / 1244 Mbps, 500 us |
| `coax` | a port type such as `coax` or `docsis` | the same | 1000 / 100 Mbps, 2500 us |
| `microwave`, `millimetre-wave` | `LINKTYPE_RADIO`; port types such as `radio-e-band`; `rf-sector-*` ports; two radios | a radio link | see below |
| `satellite` | a port type with `satellite` | a wire as long as the way up and down | geostationary, 100 Mbps |
| `virtual` | `LINKTYPE_VIRTUAL` | a wire | as fibre |
| `unknown` | nobody says | a plain cable, and the answer says so | as fibre |

The rate is the first of: site plan, `total_capacity_gbps` in TeraFlowSDN (or the RFC 8795 bandwidth), the
medium's own rates, the speed in the port type (`ethernet-10g`), 10 Gbps, between optical devices 400 Gbps. TeraFlowSDN holds a
cable as two links, one per direction, and each direction gets the capacity of its own. A radio link has no such rate: see *Radio links*.

The length is the first of: site plan, the length TeraFlowSDN holds of an optical link (taken as km, it has no unit), the
distance between the ports' positions in TeraFlowSDN, a placeholder: 1 km, for a microwave hop 5 km, for a hop
of our own products 250 m. Links of type `LINKTYPE_MANAGEMENT` carry no service and are left out.

Everyone behind one PON or coax port shares the highest rate of the links at that port. An end whose own link has a
lower rate gets no more than that. Where TeraFlowSDN shows the splitter as a device, the link from the OLT has the shared
rates, and the links behind it add their length and the wait for a grant.

TeraFlowSDN's generic port type `copper` is taken at its word. If your emulated routers are joined by fibre,
say so in `link_type`.

### Radio links

Every radio link runs through the same physics, whoever made the radio: free-space loss (ITU-R P.525), gases
(P.676), rain (P.838, P.530), antenna gain, noise, adaptive modulation, and the queues in front of the air.
What differs is the radio:

- **A product of the NS-3 module's portfolio** (all Ceragon and Siklu radios, `data/equipment/ceragon.json`) goes by
  its model name. TeraFlowSDN's inventory has it.
- **Any other radio** is a set of values: band, frequency, channel, carriers, modulations, power, antenna, noise
  figure, latency, capacity. They come from an equipment file. Without one it is a plain radio of its band.

Frequency, channel, power and modulation limits that TeraFlowSDN holds, as an RFC 8561 view under
`/microwave-radio-link` or in the driver's own rules, win over the file.

**Its capacity** follows from channel, carriers and modulation. Where somebody holds a capacity for the link, the site plan
(`rate_mbps`) or TeraFlowSDN (`total_capacity_gbps`), and nobody the channel or the number of carriers, the radio gets
those that carry it in clear weather: 2 Gbps at 18 GHz become 3 carriers of 85.2 MHz. The answer lists that under
`assumptions`. Where channel and carriers are known, a lower capacity is a limit, and a higher one is not used, which
`notes` says. Our own products keep the capacity they have. A radio link is as fast both ways.

**Its ends.** When TeraFlowSDN has two different radios at the ends of a hop, two of our products in one band are simulated as
what they are. Two that do not go together become two equal plain radios, and the answer says so. A radio above 100 GHz is
simulated as a cable with its capacity, because NS-3 has no propagation there: no rain for it, and `notes` says so.

**Its buffer.** `buffer_ms` is what waits in front of the air, for each class of service, at the rate of clear weather.

TeraFlowSDN can show a hop in three ways, and all three are simulated:

| In TeraFlowSDN | What the twin does |
|---|---|
| two radio devices and a link between them | a radio link |
| two routers and a link of type `LINKTYPE_RADIO` | a radio link; the site plan names the radio (`vendor` and `model` of the link) |
| one `microwave-radio-system` device between two routers, with the hop inside | the hop is put on the second of its two links, and the answer says so |

A microwave system with more than two links is simulated as a plain node. The site plan can say which of its
links are hops.

## Add a vendor with one file

1. Copy [`data/equipment/TEMPLATE.json`](../data/equipment/TEMPLATE.json) into a folder of your own, under another name.
2. Say which equipment it is for (`applies_to`) and how to simulate it.
3. Start the twin with `TWIN_EQUIPMENT_DIR=<your folder>`. In the Helm chart the same goes into `twin.equipment`.
4. Look at `GET /api/v1/twin/equipment`. Every device shows its `profile`. A profile with a mistake, such as a modulation that
   does not exist, is left out and named under `notes`.

The files are read at every request. The figures stay on your side: nothing has to be published.

```json
{"profiles": [
  {"id": "halden-hr",
   "kind": "router",
   "applies_to": {"vendor": "halden", "model": "HR-9\\d\\d"},
   "simulation": {"forwarding_us": 12, "buffer_ms": 30},
   "basis": "measured in our lab, 64 to 1500 byte packets"},

  {"id": "skylark-sr-18",
   "kind": "radio",
   "applies_to": {"vendor": "skylark", "model": "^SR-18"},
   "radio": {"band": "MW", "frequency_mhz": 18200, "channel_mhz": 56, "carriers": 2, "max_modulation": "2048QAM",
             "min_modulation": "QPSK", "tx_power_dbm": 22, "antenna_m": 0.6, "noise_figure_db": 6,
             "latency_us": 60, "capacity_mbps": 800},
   "basis": "data sheet"},

  {"id": "our-pon",
   "medium": "pon",
   "simulation": {"rate_mbps": 9953, "rate_up_mbps": 9953, "grant_delay_us": 300},
   "basis": "XGS-PON, scheduling cycle of our OLT"}]}
```

**`applies_to`** names any of these, and all that are named have to fit:

| Condition | Compared with | Form |
|---|---|---|
| `model` | the model in TeraFlowSDN's inventory, else in the site plan | pattern (regular expression), case does not matter |
| `vendor` | the vendor, from the same places; unknown is an empty text | pattern |
| `drivers` | the device's drivers | list, e.g. `["DEVICEDRIVER_OPENCONFIG"]` |
| `device_types` | the device type | list, e.g. `["packet-router"]` |

**Which profile wins.** Yours win over ours. Within a folder the most specific one wins: model, vendor, driver,
device type, kind. Between equals the first in the file. What a profile leaves out keeps the generic value.
A profile that names a device type the twin does not know also tells it the kind.

**Values**

| For | Field | Meaning |
|---|---|---|
| a device | `forwarding_us` | time to forward a packet |
| | `buffer_ms` | what a port can hold, in time at its own rate; of a radio in front of the air, for each class |
| a medium | `us_per_km`, `length_m` | propagation; the length when nobody gives one |
| | `loss_pct` | share of packets lost on the way |
| | `rate_mbps`, `rate_up_mbps` | towards the ends, and towards the network on a shared medium |
| | `grant_delay_us` | the wait for a turn to send towards the network |
| a radio | `band` | `MW`, `E` or `V`; the only one that is needed |
| | `frequency_mhz`, `channel_mhz`, `carriers`, `duplex` | 1000 and more, 1 to 10000, 1 to 16; `duplex` is `fdd` or `tdd` (both directions share the air) |
| | `max_modulation`, `min_modulation` | `BPSK` to `4096QAM`, or `MCS1` to `MCS12` for 802.11ad radios. Without a lowest one it is `QPSK` or `MCS1` |
| | `tx_power_dbm`, `antenna_m`, `noise_figure_db` | the link budget: -50 to 60, 0.01 to 10, 0 to 30 |
| | `latency_us`, `capacity_mbps` | of the modem; the limit of the equipment. With neither channel nor carriers the radio gets those that carry the limit |
| | `product` | simulate it as this product of the NS-3 module's portfolio |
| all | `basis` | where the values come from. It is required |

## What a partner has to fill in

The twin works with nothing of this. Every line makes an assumption disappear from the answers.

**In TeraFlowSDN**

| What | Where | Without it |
|---|---|---|
| device type | `device_type` | a plain node |
| medium of a link | `link_type`, or the ports' `endpoint_type` | a plain cable |
| capacity of a link | `attributes.total_capacity_gbps`, of each direction | 10 Gbps, between optical devices 400, a radio what its band gives |
| length of an optical link | `optical_details.length` | a placeholder |
| vendor and model | components with `mfg-name` and `part-no`, or the rule `/device/hardware_info` | generic values of the kind |
| positions of the ports | `endpoint_location.gps_position` | a placeholder for every length |
| a radio's frequency and channel | the RFC 8561 view in the rule `/microwave-radio-link` | from the equipment file |
| capacity of a service | the constraint `sla_capacity` | the service is no traffic |
| path of a service | the connection of the service | the shortest way |

**In the site plan** (`TWIN_SITE_PLAN`, JSON): what TeraFlowSDN has no field for, above all the length of a cable and the
class of a service.

```json
{"design_rain_mmh": 60, "rain_window_s": [2, 6], "sim_time_s": 8,
 "hop_distance_m": 4000, "wire_rate_gbps": 10, "optical_rate_gbps": 400,
 "nodes": {"pe-1": {"vendor": "Halden Networks", "model": "HR-900", "forwarding_us": 15}},
 "links": {"pe-1|p-2": {"length_m": 42000, "medium": "fibre", "rate_mbps": 10000},
           "pe-3|cpe-7": {"medium": "coax", "rate_mbps": 1000, "rate_back_mbps": 50},
           "r-1|r-2": {"length_m": 6800, "vendor": "Skylark Radio", "model": "SR-18", "radio": {"antenna_m": 0.9}},
           "pe-4/eth2==pe-5/eth2": {"state": "down"}},
 "services": {"voice": {"dscp": 46}}}
```

A link goes by its name in TeraFlowSDN, that of either direction, or by its two ends, `"a|b"`. `rate_mbps` runs from the first
end named to the second and `rate_back_mbps` the other way. What is not named stays as it is; only on a link that was as fast
both ways `rate_mbps` alone sets both. Both `length_m` and the older `distance_m` work. A node takes `kind`, `vendor`, `model`, `profile`,
`forwarding_us`, `buffer_ms`; a link also `delay_us`, `loss_pct` and `profile`; a service `dscp`, which decides its queue on
radio links. Services without one are best effort (DSCP 0), and the answer says so. An entry that fits nothing in the network, and a
key the twin does not know, are named under `notes`.

**In an equipment file**: what one model does, as above.

## What is not simulated

- The inside of a device beyond a forwarding time and a buffer: no packet processing limits, no line cards.
- Wavelengths, optical power and dispersion. An optical line is a wire with a rate and a length. TeraFlowSDN holds no
  capacity for one: the assumed 400 Gbps are no bottleneck of their own.
- Traffic classes on wires and in routers. A wire has one queue, and all services in it lose and wait alike. Radio links
  have eight classes by DSCP, and a class that is full leaves the others alone.
- Routing protocols. A service stays on the path TeraFlowSDN holds.
- Traffic that TeraFlowSDN does not hold.
- The air above 100 GHz: a radio there is a cable.

The generic values are plain values so that nothing has to be left out. They are no measurements, and no vendor's
figures. Where an answer matters, give the twin the real ones.
