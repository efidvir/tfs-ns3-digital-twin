# The evaluation interface: what if

An orchestrator, a planner or an agent asks the twin what a change to the network would do, before anyone makes
it. One request holds *candidates*. A candidate is a list of changes to the network TeraFlowSDN holds now. The twin
runs every candidate on NS-3 under the same weather for the same time, and answers for each what the services
get, what the links carry and whether the objectives hold. Then it ranks them.

Nothing is applied. The twin sends TeraFlowSDN nothing but `GET`. Whoever asked decides, and applies the chosen
change through TeraFlowSDN.

| Way in | |
|---|---|
| `POST /api/v1/twin/evaluate` | this page |
| MCP tool `evaluate_change` | the same call for agents, read only |
| `GET /api/v1/twin/equipment` | the devices, links and services a request can name, and how each is simulated |
| `GET /api/v1/twin/module` | the twin's card: inputs, outputs, run time, what it rests on |
| `POST /api/v1/twin/preflight` | the older question "can the network carry this slice?", with a verdict |

## A request

The examples run on the invented operator network of `tests/fake_tfs.py`. The first one: a fibre is cut. What is
lost, and does moving `cam-1` to the southern path help?

```json
{"request_id": "r-1",
 "objectives": [{"service": "cam-1", "metric": "throughput_mbps", "op": "ge", "value": 150},
                {"service": "cam-1", "metric": "p99_delay_ms", "op": "le", "value": 2}],
 "conditions": {"rain_mmh": 20},
 "candidates": [
   {"id": "after-the-cut",
    "changes": [{"op": "fail-link", "link": "pe-west|p-north"}]},
   {"id": "cam-1-goes-south",
    "changes": [{"op": "fail-link", "link": "pe-west|p-north"},
                {"op": "move-service", "service": "cam-1",
                 "path": ["dc-west", "radio-1", "radio-2", "pe-west", "p-south", "tp-1", "tp-2",
                          "pe-east", "mw-1", "mw-2", "campus-east"]}]}]}
```

| Field | Needed | Meaning |
|---|---|---|
| `candidates` | yes | at least one, at most 10; `id` is yours, `changes` may be empty: the network as it is |
| `objectives` | no | what has to hold: `service`, `metric`, `op`, `value` |
| `conditions` | no | `rain_mmh` (0 to 300), `rain_window_s` ([from, to], within `sim_time_s`), `sim_time_s` (1 to 60). What is left out comes from the site plan. A window that is left out moves with `sim_time_s`, so that a shorter run has the whole storm, only shorter |
| `request_id` | no | comes back in the answer |
| `plan` | no | keys of the [site plan](EQUIPMENT.md#what-a-partner-has-to-fill-in) that replace those of the twin's own |
| `sync` | no | `true` reads the topology from TeraFlowSDN first; services are read at every request anyway |
| `with_scenario` | no | `true` returns the NS-3 scenario of every candidate |

Metrics are `throughput_mbps`, `mean_delay_ms`, `p99_delay_ms` and `loss_pct`. `op` is `ge`, `le`, `gt` or `lt`. Left out, it is
`ge` for throughput and `le` for the rest.

### Changes

| `op` | Fields | What happens |
|---|---|---|
| `add-service` | `service`, `src`, `dst`, `rate_mbps`; `dscp` (34), `path` | a new service; without a path it takes the shortest way |
| `remove-service` | `service` | |
| `resize-service` | `service`, `rate_mbps`; `dscp` | also gives a rate to a service that has none in TeraFlowSDN |
| `move-service` | `service`, `path` | the service takes this path |
| `set-link` | `link`; `rate_mbps`, `rate_back_mbps`, `min_modulation`, `state` (`up`, `down`) | at least one of them; `min_modulation` is a floor for a radio link |
| `fail-link` | `link` | the link is down |
| `fail-node` | `node` | every link of the device is down |

Changes apply in their order. Names are TeraFlowSDN's: a device by name or uuid, a service by name or uuid, a link by
its name or by its two ends, `"a|b"`. TeraFlowSDN holds a cable as two links, one per direction: both names are the same cable.

`rate_mbps` runs from the first end to the second in the order the name has them, `rate_back_mbps` the other way. The direction
that is not named keeps its rate; only on a link that was as fast both ways `rate_mbps` alone sets both. On a radio link it
is the capacity in clear weather, both ways: the radio gets the channel or the carriers for it. The candidate fails with the
reason when the values that are known of the radio do not allow it, and for our own products, whose capacity is their own.

A `path` lists the devices from one end of the service to the other. Where several links join two devices, the
first that is up is taken. A step can name the link instead:
`["pe-1", {"node": "pe-2", "link": "pe-1/eth3==pe-2/eth3"}]`.

## The answer

Shortened; the numbers are from a real run.

```json
{"request_id": "r-1",
 "insight": "simulated",
 "basis": {"twin_synced_at": 1797274891.9, "topology_source": "rfc8345", "services_read_at": 1797274907.8,
           "engine": "ns-3.45 contrib/ceragon (local)", "runs": 2},
 "conditions": {"rain_mmh": 20.0, "rain_window_s": [2.0, 6.0], "sim_time_s": 8.0, "rain_from": "request"},
 "simulation": {"sim_time_s": 8.0, "traffic_s": 7.0, "shortened": false, "packet_budget": 2000000},
 "assumptions": [
   {"assumed": "generic router values: 20 us to forward a packet, 50 ms of buffer",
    "about": ["p-north", "p-south", "pe-east", "pe-west"],
    "set": "an equipment file for its vendor and model, or site plan nodes.<device>"}],
 "notes": [],
 "services_not_simulated": [{"service": "no-rate", "reason": "no committed bandwidth"}],
 "candidates": [
   {"id": "cam-1-goes-south", "status": "simulated",
    "services": [
      {"service": "cam-1", "state": "up", "path": ["dc-west", "...", "p-south", "...", "campus-east"], "path_from": "request",
       "rate_mbps": 150.0, "throughput_mbps": 150.0, "mean_delay_ms": 1.3186, "p99_delay_ms": 1.39, "loss_pct": 0.0},
      {"service": "home-1", "state": "down", "path_from": "TeraFlowSDN", "rate_mbps": 100.0, "throughput_mbps": 0.0,
       "mean_delay_ms": null, "p99_delay_ms": null, "loss_pct": 100.0,
       "why": "its path uses pe-west/n==p-north/w, which is down"}],
    "links": [
      {"link": "mw-1/air==mw-2/air", "from": "mw-1", "to": "mw-2", "medium": "microwave", "state": "up",
       "rate_mbps": 438.2609, "offered_mbps": 204.286, "carried_mbps": 205.142, "load_pct": 46.81, "drops": 0,
       "lowest_rate_mbps": 438.2609, "lowest_modulation": "1024QAM", "availability_pct": 100.0, "overloaded": false}],
    "objectives": [
      {"service": "cam-1", "metric": "throughput_mbps", "op": "ge", "target": 150.0, "value": 150.0, "margin": 0.0, "verdict": "met"},
      {"service": "cam-1", "metric": "p99_delay_ms", "op": "le", "target": 2.0, "value": 1.39, "margin": 0.61, "verdict": "met"}]}],
 "ranking": [
   {"rank": 1, "id": "cam-1-goes-south", "objectives_missed": 0, "services_short": ["home-1"], "links_overloaded": [],
    "worst_margin_pct": 0.0, "highest_load_pct": 46.81, "changes": 2},
   {"rank": 2, "id": "after-the-cut", "objectives_missed": 2, "services_short": ["cam-1", "home-1"], "links_overloaded": [],
    "worst_margin_pct": -100.0, "highest_load_pct": 11.72, "changes": 1}]}
```

Moving `cam-1` brings it back, 0.57 ms later than before the cut: the southern fibre is 112 km longer. `home-1` stays down.

| Part | Meaning |
|---|---|
| `insight` | always `simulated`: a prediction, no measurement |
| `basis` | when the topology was read and over which interface, when the services were read, the engine |
| `assumptions` | what nobody said: `assumed`, `about` which parts, and where to `set` it. A candidate has its own, for what only it assumes |
| `notes` | what was left out or could not be used: management links, mistakes in an equipment file, a capacity a radio cannot have |
| `services_not_simulated` | services that are no traffic here, each with the reason: no committed bandwidth, both ends at one device |
| `services` | `throughput_mbps` is payload, to compare with `rate_mbps`; delays are one way |
| `path_from` | `TeraFlowSDN`, `request`, or `assumed` (the shortest way) |
| `links` | one entry per direction. The load counts the headers too. A radio link's `rate_mbps` is its average over the run, the `lowest_` values are the worst moment. On a PON or coax `carried_mbps` is the part of this end, `load_pct` that of all ends |
| `overloaded` | the services offer the link more than it carries, all the time or at its worst moment. Its queue grows as long as that lasts |
| `margin` | in the unit of the metric, positive is good |
| `verdict` | `met` or `missed`. Throughput is met at 99 % of the target |
| `ranking` | fewest objectives missed, then fewest services short of their rate, fewest overloaded links, widest margin, lowest load, fewest changes. Margins and loads count in whole percent |

## When something is wrong

| Status | When | Body |
|---|---|---|
| 400 | the request, or the site plan, is badly written | `error`, and for the request `field`: `candidates[1].changes[0].rate_mbps` |
| 404 | no such twin instance | `error` |
| 409 | the twin has no topology yet; `POST /api/v1/dti/sync` first | `error` |
| 502 | TeraFlowSDN's API or NS-3 does not answer | `error` |

A candidate that does not fit this network fails alone. It has `"status": "failed"`, an `error`, and the `field` if one is to
blame. The others are answered.

```json
{"id": "gap", "status": "failed", "field": "candidates[1].changes[0].path[1]", "error": "no link from dc-west to pe-east"}
```

## More examples

**Does a new service fit, and in what weather?** Ask twice, with `rain_mmh` 0 and with the design rain of the region.

```json
{"objectives": [{"service": "cam-2", "metric": "throughput_mbps", "value": 200},
                {"service": "cam-1", "metric": "throughput_mbps", "value": 150}],
 "conditions": {"rain_mmh": 60},
 "candidates": [{"id": "200", "changes": [{"op": "add-service", "service": "cam-2", "src": "dc-west", "dst": "campus-east", "rate_mbps": 200}]},
                {"id": "200-and-a-floor", "changes": [
                  {"op": "add-service", "service": "cam-2", "src": "dc-west", "dst": "campus-east", "rate_mbps": 200},
                  {"op": "set-link", "link": "mw-1|mw-2", "min_modulation": "16QAM"}]}]}
```

**What hangs on one device?**

```json
{"candidates": [{"id": "now"}, {"id": "without-pe-east", "changes": [{"op": "fail-node", "node": "pe-east"}]}]}
```

**From a shell**

```bash
curl -s -X POST localhost:9100/api/v1/twin/evaluate -d '{"candidates": [{"id": "as-is"}], "conditions": {"rain_mmh": 0}}'
```

## How a candidate is simulated

- The network is the topology of the twin's last sync, with what TeraFlowSDN says about its devices, links and services
  now. How each part is simulated is in [EQUIPMENT.md](EQUIPMENT.md).
- A service is one flow at its committed rate, from its first end point to its second. Ask for the way back with a
  service of its own. Services without `sla_capacity` are no traffic; they are listed.
- Its packets have 1400 bytes of payload and leave at random moments, as those of many users do. So a link that is nearly
  full has a queue, and an overloaded one takes the same share from every service. Longer bursts are not simulated.
- On a radio link the DSCP decides who loses when it is full: its classes have queues of their own. TeraFlowSDN does not hold a
  service's class. Its services are taken as best effort (DSCP 0), which every answer says under `assumptions`, and a new one
  as DSCP 34. Give both the class they have, in the site plan (`services.<service>.dscp`) or in the change, where that matters.
- Throughput and loss are those of a service that goes on: what only a buffer still held when the traffic stopped is
  not counted.
- A service stays on the path TeraFlowSDN holds for it. When a link of that path fails, the service is down until
  a `move-service` moves it. A service without a path in TeraFlowSDN is taken as routed: the shortest way, and another one
  when a link fails.
- The storm has the rain rate in its middle and builds up and fades like a bell. It is over the whole network at once.
- A radio that falls below its `min_modulation` is down instead of slower.
- Cables that no service uses are not simulated. They are in the answer with a load of 0.

## Run time

Packets cost time in NS-3, not seconds. A run may use `TWIN_PACKET_BUDGET` packets (2 000 000), each counted once for
every link it crosses. That is about 15 seconds on a server core. With more traffic the simulated time gets shorter, down to a
twentieth. `simulation` says so, and why. All candidates of a request get the same time, so they can be compared. Traffic that
would be more than 10 times the budget even in the shortest time is refused.

The storm gets shorter with the time, but over radio links not below 0.4 seconds, a tenth of the usual one. The buffers of the
radios get shorter with it: one of the old length would hide what a short storm costs. So the loss in a storm stays about
the same, whatever else is in the request: four hops that lose 4 to 8 % in the whole storm lost 89 to 94 % of that in the shortest.
The delay does not: what waits in a shorter buffer waits less. Where a delay in a storm or on a full link decides, or a loss close
to its limit, ask with fewer services or a larger budget.

Candidates run one after the other, and equal ones once. The smaller the budget, the faster the answer: with 500 000
packets the delays and loads of the example stay within one percent, and small losses become coarser.

| Variable | Default | |
|---|---|---|
| `TWIN_PACKET_BUDGET` | `2000000` | packets times links per run |
| `TWIN_MAX_CANDIDATES` | `10` | per request |
| `TWIN_SITE_PLAN` | | the site plan, JSON |
| `TWIN_EQUIPMENT_DIR` | | a folder with equipment files of your own |

## The pre-flight

`POST /api/v1/twin/preflight` (also at its first address, `/api/v1/dti/ceragon/preflight`) asks one thing: can the network
carry one more slice? It is the candidate with one `add-service`, compared with the network as it is, and the answer is a
`verdict` with its checks.

```json
{"candidate": {"slice_id": "s-1", "src": "dc-west", "dst": "ont-1", "bandwidth_mbps": 300, "max_latency_ms": 5, "acm_floor": "16QAM"}}
```

It works on any network now. For a network of sites and Ceragon radios its scenario and its answer are the ones it always
gave. For any other network the answer also has `assumptions`, `notes` and `simulation`.

There is no verdict without the services that are there already. When TeraFlowSDN does not answer for them, the answer is 502. Only
for a network of sites and Ceragon radios, where nothing but the services is missing, it is that of the slice alone, with the reason
under `network.services_unknown`. In replay mode any other network needs the recorded run of exactly its scenario, and so does the
evaluation.
