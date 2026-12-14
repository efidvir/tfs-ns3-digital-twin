# Transport network digital twin for ETSI TeraFlowSDN

[![ci](https://github.com/efidvir/tfs-ns3-digital-twin/actions/workflows/ci.yml/badge.svg)](https://github.com/efidvir/tfs-ns3-digital-twin/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![NS-3](https://img.shields.io/badge/Simulator-NS--3.45-orange)](https://www.nsnam.org/)
[![TFS](https://img.shields.io/badge/SDN-ETSI%20TeraFlowSDN-purple)](https://labs.etsi.org/rep/tfs)

A TeraFlowSDN controller holds a transport network: routers, switches, fibre, optical lines, passive optical networks,
cable, microwave, from any vendor. This twin reads that network, simulates it packet by packet on NS-3, and says what a
change would do before anyone makes it.

It only reads. Nothing in it changes the network.

## Two interfaces, kept apart

```
               A: device interface                        B: twin interface
  equipment <-------------------------> TeraFlowSDN ----------------------------> twin ---------> NS-3
  routers, radios,    one driver per    holds the     RFC 8345 and TeraFlowSDN's   neutral model,   packets and
  optical, PON ...    equipment family  network       own API, GET only            equipment files  radio physics
```

| | A: TeraFlowSDN and the equipment | B: TeraFlowSDN and NS-3 |
|---|---|---|
| What it does | configures devices and reads their state | simulates the network TeraFlowSDN holds |
| Where it is | drivers inside TeraFlowSDN: OpenConfig, gNMI, IETF and ONF microwave, Transport API, OpenROADM, P4, Ceragon and more | this repository |
| What it knows | vendors and their protocols | kinds of equipment. What it knows about a vendor is data in a file |
| What it writes | device configuration | nothing |

They meet in TeraFlowSDN and nowhere else. So a vendor needs no driver of ours to be simulated. A device without an equipment
file is simulated with the generic values of its kind, and the answer says so.

## What TeraFlowSDN holds, and how it is simulated

| TeraFlowSDN holds | The twin simulates |
|---|---|
| packet routers and POPs, switches, P4 switches, firewalls | a node with a forwarding time and a buffer in front of every port |
| data centres, clients, computers, O-RAN units | a site, where traffic starts and ends |
| Ceragon radios | the product: link budget, adaptive modulation, queues, limits, as the NS-3 module knows its 31 models |
| microwave and millimetre-wave radios of any other vendor, as two devices, as a radio link between routers, or as one device with the hop inside | a radio link with the same physics and that radio's values: band, channel, power, antenna, modulations |
| fibre and copper links | a wire: a rate per direction, the delay of its length, loss, buffers |
| ROADMs, transponders, open line systems, XR optics | nodes with a framing delay, and the optical links between them as fibre |
| OLTs and ONTs, coax | one medium shared by all ends, slower towards the network, with the wait for a grant |
| virtual links, satellite links | a wire with their rate and delay |
| other controllers | a plain node: the network behind it is not simulated |
| a device type nobody has seen | a plain node, reported, never dropped |
| services | traffic at the committed rate, on the path TeraFlowSDN holds |
| management links | left out |

What TeraFlowSDN does not say, a *site plan* can: lengths, above all. What nobody says is assumed, and every answer lists it with
the place to set it. [docs/EQUIPMENT.md](docs/EQUIPMENT.md) has the rules, the values, and **how to add a vendor with one
file**.

## Ask it

What if `cam-1` takes the southern fibre? What if that fibre is cut? One request, one NS-3 run per candidate, under the same
weather:

```json
{"objectives": [{"service": "cam-1", "metric": "p99_delay_ms", "op": "le", "value": 2}],
 "conditions": {"rain_mmh": 40},
 "candidates": [
   {"id": "as-is"},
   {"id": "south", "changes": [{"op": "move-service", "service": "cam-1", "path": ["dc-west", "radio-1", "radio-2",
     "pe-west", "p-south", "tp-1", "tp-2", "pe-east", "mw-1", "mw-2", "campus-east"]}]},
   {"id": "fibre-cut", "changes": [{"op": "fail-link", "link": "pe-west|p-north"}]}]}
```

`POST /api/v1/twin/evaluate` answers, for each candidate, every service's throughput, delay and loss, every link's load, every
objective with its margin and verdict, and a ranking. [docs/EVALUATION_INTERFACE.md](docs/EVALUATION_INTERFACE.md)
describes it. Agents call the same thing as the MCP tool `evaluate_change`.

## Try it without a controller

`tests/fake_tfs.py` is a small TeraFlowSDN with an invented operator network: four routers of one vendor on fibre with two ways,
radios of two vendors, an optical line, a PON, coax, and a device of an unknown type.

```bash
docker build -t transport-twin .            # compiles NS-3.45 once, 10 to 20 minutes
python tests/fake_tfs.py --host 0.0.0.0 --port 8088 &
docker run -d -p 9100:9100 --add-host host.docker.internal:host-gateway \
  -e TERAFLOW_URL=http://host.docker.internal:8088 transport-twin

curl -s localhost:9100/api/v1/twin/equipment          # what every device and link was taken for
python tests/smoke_evaluate.py --url http://localhost:9100     # a fibre cut, a move, an overload, a storm
```

Without Docker, `pip install -r requirements.txt`, then `TERAFLOW_URL=... python src/tfs_digital_twin_api.py`. Everything but the
simulation works. For that, build the NS-3 module ([its README](ns3_ceragon/contrib/ceragon/README.md)) and set
`NS3_TWIN_MODE=local` and `CERAGON_TWIN_BINARY`.

## Run it beside TeraFlowSDN

The image serves the HTTP API on port 9100 and, with another command, the MCP tools on 8766. `deploy/helm/transport-twin` deploys
both in one pod: set `teraflow.url` to the controller's NBI. CER-Intent deploys the twin beside itself. Images go to `ghcr.io` from
a version tag or a manual run.

| Variable | Default | |
|---|---|---|
| `TERAFLOW_URL` | `http://localhost:8088` | TeraFlowSDN's northbound interface |
| `TFS_USERNAME`, `TFS_PASSWORD` | `admin`, `admin` | for its RFC 8345 route |
| `TWIN_TOPOLOGY_SOURCE` | `tfs-api`, in the image `rfc8345` | which interface the topology is read over |
| `TWIN_SITE_PLAN` | | what the operator knows and TeraFlowSDN does not hold (JSON) |
| `TWIN_EQUIPMENT_DIR` | | a folder with equipment files of your own |
| `TWIN_PACKET_BUDGET`, `TWIN_MAX_CANDIDATES` | `2000000`, `10` | bounds on run time |
| `NS3_TWIN_MODE` | `ssh`, in the image `local` | where NS-3 runs: `local`, `ssh` or `replay` |
| `TWIN_DESCRIPTORS` | | a file that stands in when TeraFlowSDN does not answer |
| `TWIN_ALLOW_CONTROL` | | see *Read only* |

**Reading the topology.** `POST /api/v1/dti/sync` reads it. With `rfc8345` that is the `ietf-network:networks` document other ETSI
components use, in both forms TeraFlowSDN sends, with RFC 8795 bandwidths when they are there. If that route fails, the twin reads TeraFlowSDN's
own API. RFC 8345 does not say what a device is and has no optical links, so the twin asks TeraFlowSDN's own API for those, and for
types, inventory and link types. Services and their paths are read at every request.

**When TeraFlowSDN does not answer**, a sync answers 502 with the reason and the twin keeps the topology it had.
`GET /healthz` shows when that was. Devices that are not there are never shown, unless `TWIN_DESCRIPTORS` names a file, for example the saved answer of
`/tfs-api/dummy_contexts`. Answers then say `topology_source: descriptors`.

**Where NS-3 runs.** `local` runs the twin's program on this machine. `ssh` runs it on another host. `replay` answers from runs recorded
with `NS3_TWIN_RECORD_TO`, for places without NS-3; `docker build --target replay .` builds that smaller image. A recorded run with other
rates answers no evaluation.

## Read only

The twin sends TeraFlowSDN nothing but `GET`. `POST /api/v1/dti/validate-and-commit` checks that the values of a mitigation are in range, and
answers that the domain's orchestrator applies it.

Some older scripts here configure Ceragon radios through TeraFlowSDN. That belongs to the other interface. The functions sit in one
file, `src/radio_control.py`, and send nothing unless `TWIN_ALLOW_CONTROL=1`.

## The API

| Method | Path | |
|---|---|---|
| `POST` | `/api/v1/twin/evaluate` | what would these changes do |
| `POST` | `/api/v1/twin/preflight` | can the network carry one more slice (also `/api/v1/dti/ceragon/preflight`) |
| `GET` | `/api/v1/twin/equipment` | how every device and link is simulated, and what was assumed |
| `GET` | `/api/v1/twin/module` | the twin's card: inputs, outputs, run time, what it rests on |
| `POST` | `/api/v1/dti/sync` | read the topology from TeraFlowSDN |
| `GET` | `/healthz` | state, last sync, last error |
| `GET` | `/api/v1/dti/ceragon/portfolio`, `/engine`, `/topology` | the NS-3 module's products, where NS-3 runs, the bundled demo network as a scenario |
| `POST` | `/api/v1/dti/ceragon/run` | run a scenario file of your own |
| `GET`, `POST` | `/api/v1/dti/instances` | twin instances, named after 3GPP TS 28.561 |
| `POST` | `/api/v1/dti/scenarios`, `/what-if` | the older what-if, see below |
| `POST` | `/api/v1/dti/validate-and-commit` | check the values of a mitigation |
| `GET` | `/api/v1/tmf/tmf639/resource` | the devices as TMF639 resources |
| `POST` | `/api/v1/tmf/tmf921/intent` | acknowledges and stores a TMF921 intent; nothing acts on it |
| `GET` | `/api/v1/capif/service-apis` | a CAPIF description of the API |

[docs/OPENAPI_SPECIFICATION.yaml](docs/OPENAPI_SPECIFICATION.yaml) has the schemas. The server has no sign-in and no TLS of its own: keep it
inside the cluster, or put a gateway in front.

**MCP.** `python src/twin_mcp.py --transport streamable-http --port 8766` offers `evaluate_change`, `sync_twin`, `get_twin_state`,
`list_simulators` and `run_what_if`. With `TWIN_URL` they use that twin's HTTP API, so both share one twin.

## The pre-flight

CER-Intent calls it between planning a slice and applying it: can the network carry this, and do the services already there keep what they have? The
twin runs NS-3 before and after the slice under the same design rain. It checks bandwidth, latency, loss, the modulation floor and the
throughput of every existing service, and answers `pass` or `fail`. `exclude` and `overrides` leave out or resize existing services.

It works on any network TeraFlowSDN holds. For a network of sites and Ceragon radios the scenario and the answer are the ones it always gave.

## Radios on NS-3

[`ns3_ceragon/contrib/ceragon`](ns3_ceragon/contrib/ceragon/README.md) is a module for NS-3.45. It simulates radio links: free-space loss, gases and rain by
ITU-R P.525, P.676, P.838 and P.530, adaptive modulation, XPIC, multi-band, protection, eight queues by DSCP with shapers and 802.1Qbv gates. It has 31 Ceragon and
Siklu models and five families. A radio of any other vendor is described by its parameters. Its scenario file also describes wires, shared
media, pinned paths and the traffic, which is what the twin writes.

<p align="center">
  <img src="figures/rain_attenuation_and_acm_curves.png" alt="Rain attenuation and adaptive modulation" width="90%"/>
</p>

The catalogue values are nominal. One model, MH-T261, was checked against hardware for its configuration interface, not for its radio
performance. Compare with data sheets and measurements before you plan with the numbers.

## What was here before

These parts still run as they did. They are older than the evaluation interface, and simpler.

- **`/api/v1/dti/scenarios` and `/what-if`**: traffic surges, link failures, energy saving, slice admission, rain fade on one device. The numbers come from
  formulas and fixed values, not from NS-3. Every answer is marked `simulated` and names its basis. For a question about your network, use
  `/api/v1/twin/evaluate`.
- **`web_dashboard.py`**: a page that walks through a closed loop. `python web_dashboard.py` runs it with made-up values and no other system.
  `deployment_config.sample.json` shows how to point it at a controller, a radio and an NS-3 host of your own.
- **`src/ns3_tfs_runtime_bridge.py`**: copies one radio's values from TeraFlowSDN into a file NS-3 can read. Its control port
  answers 403 unless `TWIN_ALLOW_CONTROL=1`.
- **`tfs_topology_to_ns3.py`, `ns3_ceragon/tools/tfs_to_ceragon_twin.py`**: turn a topology into an NS-3 program or a scenario file by hand.

The figures in [`figures/`](figures) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) draw that first design, with a twin that commits changes by itself. The
twin does not do that.

## Standards the interfaces follow

| | Used for |
|---|---|
| RFC 8345, RFC 8795 | the topology and its bandwidths, as TeraFlowSDN serves them |
| RFC 8561 | a radio's frequency, channel, power and modulation, where TeraFlowSDN holds them |
| ITU-R P.525, P.530, P.676, P.838 | radio propagation |
| ITU-T G.984 | the generic rates of a PON |
| 3GPP TS 28.561, ITU-T Y.3090, IRTF NMRG drafts | names and structure: twin instances, synchronisation, what-if |
| TMF639, TMF921, 3GPP TS 29.222 (CAPIF) | the shape of three routes |

They are followed where they help. This is no certified implementation of any of them. [docs/STANDARDS_COMPLIANCE.md](docs/STANDARDS_COMPLIANCE.md) has the
mapping.

## Repository

```
src/                          the twin
  netmodel/                   what TeraFlowSDN holds, from any vendor, as a neutral model and as an NS-3 scenario; the evaluation
  tfs_digital_twin_api.py     the HTTP API              twin_mcp.py                 the MCP tools
  tfs_api_client.py           reads TeraFlowSDN's API   rfc8345_import.py           reads its RFC 8345 reply
  ceragon_preflight.py        the slice pre-flight      ceragon_ns3_twin_runner.py  runs NS-3
  radio_control.py            configures radios, off by default; not part of the twin
data/equipment/               equipment files: generic, ours, and a template for yours
ns3_ceragon/                  the NS-3.45 module and its tools; simulation/contrib/ceragon is the same module
docs/                         equipment, evaluation interface, OpenAPI, and the first design
deploy/helm/transport-twin/   the chart
tests/                        tests, a fake controller, a fake engine, and checks against a running twin
```

Several files of `src/` lie at the root too, for tools that import them from there. `src/netmodel` and `src/radio_control.py` are in `src/` only.

## Tests

```bash
pip install -r requirements.txt pytest "mcp>=1.2"
python -m pytest tests -q
```

CI also builds the image, starts it, and lets it evaluate changes to the invented operator network on real NS-3 runs. The checks are physical: delays against
the length of the fibre, loads against rates, what a cut stops, what an overload loses, what rain does to a radio and not to a fibre.

## Citation

```bibtex
@software{dvir2026tfs_ns3_digital_twin,
  author = {Dvir, Efi},
  title = {{TFS-NS3 Telecom Network Digital Twin (NDT) Framework}},
  url = {https://github.com/efidvir/tfs-ns3-digital-twin},
  year = {2026}
}
```
