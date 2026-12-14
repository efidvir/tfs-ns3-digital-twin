# `contrib/ceragon` — Ceragon Portfolio Functional Twin for ns-3

An ns-3 (3.45) contrib module that emulates the **functional behaviour** of the
whole Ceragon / Siklu wireless-transport portfolio, using the same product
catalog, feature gating and control domains as the CER-Intent TeraFlowSDN
RESTCONF adapter (`ceragon_tfs_adapter/portfolio.py`).

| Family | Models | API flavor | Twinned behaviour |
|---|---|---|---|
| FibeAir IP-20 | IP-20C, IP-20C-HP, IP-20S, IP-20E, IP-20V, IP-20N, IP-20A, IP-20A-LH, IP-20G, IP-20GX | `ceraos` | 4096QAM hitless ACM, XPIC 2+0, multi-carrier, 1+1 HSB / SD, ATPC, PTP/SyncE, MACsec |
| IP-50 | IP-50C, IP-50CX, IP-50E, IP-50EX, IP-50EXA, IP-50FX | `ceraos` | + Multi-Band (E-band + MW bonded), carrier sleep, nodal routing |
| IP-100 | IP-100E | `ceraos` | dual-carrier E-band, 1024QAM, 25 Gb/s |
| EtherHaul | EH-614TX … EH-8020FX | `siklu_eh` | E-band / V-band PtP, 64QAM, FDD/TDD, AES/MACsec |
| MultiHaul TG | MH-T260/T261/T265/T280, MH-N265/N366/N367 | `siklu_tg` | 802.11ad MCS1–12, 60 GHz O2 absorption, beamforming, pole sway, beam tracking, topology scan, mesh, active-backup |

Unlisted variants (`IP-50XYZ`, `EH-9010FX`, `MH-N368`, …) resolve to a family
fallback, exactly like the adapter. A name that is no product and no `radio-model`
runs as a plain 23 GHz radio, and the report says so under `errors`.

Other equipment is simulated too: radios of any vendor, routers, fibre, copper, PON.
See [Networks with other equipment](#networks-with-other-equipment).

## Layout

```
contrib/ceragon/
├── CMakeLists.txt
├── model/
│   ├── ceragon-portfolio.{h,cc}        # 31 models + 5 family fallbacks, resolution, gating
│   ├── ceragon-acm.{h,cc}              # QAM & 802.11ad MCS tables, hysteresis ACM, BER/PER
│   ├── ceragon-propagation.{h,cc}      # ITU-R P.525/P.676/P.838/P.530, XPD, weather model
│   ├── ceragon-radio-channel.{h,cc}    # hop geometry, impairments, delivery
│   ├── ceragon-radio-net-device.{h,cc} # THE radio twin
│   ├── ceragon-qos-queue-disc.{h,cc}   # 8 CoS SP+DRR, PIR shapers, 802.1Qbv/Qbu
│   ├── ceragon-oran-xhaul.{h,cc}       # Split 7.2x eCPRI sizing
│   └── ceragon-radio-header.{h,cc}
├── helper/
│   ├── ceragon-helper.{h,cc}           # portfolio-driven hop installation
│   └── ceragon-twin-helper.{h,cc}      # .twin topology -> network, events, telemetry, JSON
├── examples/                           # 6 scenarios + topologies/{metro-ring,mixed-network}.twin
├── test/ceragon-test-suite.cc          # 17 test cases
└── doc/ceragon.rst                     # ns-3 model documentation (Sphinx)
```

## Install

```bash
cp -r contrib/ceragon  <ns-3.45>/contrib/
cd <ns-3.45>
./ns3 configure --enable-examples --enable-tests      # or --enable-modules=ceragon
./ns3 build
./test.py -s ceragon                                   # or: ./ns3 run "test-runner --suite=ceragon"
```

Dependencies: `core network internet traffic-control mobility point-to-point applications flow-monitor`.

## Quick start

```bash
./ns3 run "ceragon-portfolio-twin --rain=60"                       # every product, clear vs storm
./ns3 run "ceragon-multiband-rain --distance=3000 --peakRain=120"  # IP-50EX vs EH-8010FX
./ns3 run "ceragon-tsn-fronthaul --mode=tsn"                       # fifo | qos | tsn
./ns3 run "ceragon-terragraph-mesh"                                # TG mesh, sway, reroute, scan
./ns3 run "ceragon-protection-switchover"                          # 1+0 vs HSB vs SD
./ns3 run "ceragon-twin-from-file --topology=contrib/ceragon/examples/topologies/metro-ring.twin --simTime=12 --telemetry=t.csv"
./ns3 run "ceragon-twin-from-file --listPortfolio"
```

## Networks with other equipment

A `.twin` file describes any transport network. `radio-model` is a radio of any vendor, `wire` every
other link, and `route` the path of a flow. All are optional.

```
radio-model <name> band=MW|E|V [freq=MHz] [bw=MHz] [carriers=N] [maxmod=..] [minmod=..]
            [txpower=dBm] [antenna=m] [nf=dB] [latency=us] [capacity=Mbps] [duplex=fdd|tdd]
link  <a> <b> model=<name> [queue=<n>p [queueback=<n>p, b to a]] [name=<word>] ...
wire  <a> <b> [rate=10Gbps] [rateback=<rate b to a>] [delay=5us] [loss=<percent>]
              [queue=<n>p [queueback=<n>p, b to a]] [medium=<word>] [name=<word>]
route <flow> <n1> <n2> ... <nk>
flow  <name> <src> <dst> <rate> [dscp=..] [size=..] [start=..] [stop=..] [spacing=even|random]
```

- **radio-model** has the propagation, adaptive modulation, queues and link options of our radios, and
  no limit of a product. What the line leaves out gets a plain value for the band, not the figure of
  any product, and the report lists it as `assumed`; its power consumption is always such a value.
  An option on the `link` line wins. The name of one of our products means the product, unless a
  `radio-model` line defines it.
- **link**: `queue` is the room of each of the eight classes in front of the air (`200p`, or `500kB`), `queueback` another
  size for the way from b to a. Without it a class holds 1000 packets, which at 100 Mbps wait for 0.1 s: in a short storm
  that can be all a storm would cost.
- **wire**: `rate` is a to b, `rateback` b to a. `loss` is the share of packets lost on the way and
  `queue` one plain FIFO (`200p`, or `500kB`), both per direction; `queueback` is another size for the
  way from b to a. Give the queue of the real port:
  without it ns-3's default holds 10240 packets, and a slow wire can be overloaded for seconds before
  a packet is lost. `medium` only goes into the report. A shared medium (PON, coax) is a wire with the
  shared rates to a node at the splitter, and a wire from there to every end.
- **route** pins a flow to a path, so that two flows between the same ends can take different ones.
  A pinned flow does not move: while a link of its path is down, its packets are lost. Other flows take
  ns-3's shortest path, as ever, and move when a radio link fails, with the limits listed in
  [the manual](doc/ceragon.rst): where the path is known, give the route.
- **flow**: its packets leave evenly spaced, or with `spacing=random` at random moments at the same rate
  on average, as those of many users do. Evenly spaced flows share a full queue by their rhythm: one may
  lose nothing beside one that loses a third. Use `random` where a link may be overloaded.
- **Parallel links** between the same two nodes are numbered: radio links first, then wires, each in
  file order. `b` is the first link to b, `b:2` the second, in `route`, `tsn`, `slice` and `event`
  and in the report (`a->b:2`). A link with `name=<word>` is also `b:<word>`.

```
radio-model partner-18g band=MW freq=18000 bw=56 maxmod=2048QAM txpower=22 antenna=0.6 nf=6 capacity=400
node pe-1 host 0    0
node m-1  host 10   0
node m-2  host 7000 0
node pe-2 host 7010 0
wire pe-1 pe-2 rate=10Gbps delay=49us queue=2000p medium=fibre
wire pe-1 pe-2 rate=1Gbps rateback=100Mbps delay=200us loss=0.1 medium=copper name=old
wire pe-1 m-1  rate=1Gbps
link m-1  m-2  model=partner-18g
wire m-2  pe-2 rate=1Gbps
flow video  pe-1 pe-2 300Mbps dscp=34 start=0.5
flow backup pe-1 pe-2 100Mbps dscp=0  start=0.5
flow timing pe-1 pe-2 5Mbps   dscp=46 start=0.5
route video  pe-1 pe-2
route backup pe-1 m-1 m-2 pe-2
route timing pe-1 pe-2:old
rain 2 4 60
```

A larger one, with PON, coax and one of our radios, is in
[`mixed-network.twin`](examples/topologies/mixed-network.twin).

In the JSON report, beside what was there:

| Where | Field | Meaning |
|---|---|---|
| `wires` | `link`, `medium`, `rate_mbps`, `carried_mbps`, `utilisation_pct`, `tx_packets`, `drops`, `lost` | one entry per direction; load with headers, averaged while the flows send; `drops` had no room in the queue, `lost` is `loss=` |
| `links` | `carried_mbps`, `utilisation_pct` | the same for radio links, against their average capacity |
| `flows` | `p99_delay_ms`, `max_delay_ms` | 99 % of the packets were not slower (rounded up to 5 us); the slowest one |
| `flows` | `path`, `path_changes` | the path at the start, written as in `route`; then time and path of every change, an empty path while there is no way |
| `radio_models` | the options, `assumed` | what each `radio-model` was simulated with, and what its line left out |
| `errors` | `line 12: route video: no link from p-1 to pe-2` | a route that cannot be followed; its flow is not simulated |
| `errors` | `line 7: link a b: no product and no radio-model is called 'X', ...` | the link runs, with a plain 23 GHz radio |

## C++ API in 10 lines

```cpp
Ptr<CeragonWeatherModel> weather = CreateObject<CeragonWeatherModel>();
weather->ScheduleRainEvent(Seconds(5), Seconds(10), 90.0);     // storm peaking at 90 mm/h
CeragonHelper ceragon;
ceragon.SetWeatherModel(weather);
CeragonLinkConfig cfg;
cfg.modelA = "IP-50EX";  cfg.distanceM = 3000;                 // Multi-Band E-band + 18 GHz
cfg.protection = CeragonProtectionMode::HSB_1PLUS1;
NetDeviceContainer radios = ceragon.Install(a, b, cfg);
internet.Install(nodes);  ceragon.InstallQos(radios);  ipv4.Assign(radios);
```

Control at run time (same domains as the TFS adapter `set_config`):
`SetCarrierFrequency`, `SetCarrierTxPower`, `SetCarrierModulationRange`,
`SetAdaptiveModulation`, `SetAtpc`, `SetCarrierSleep`, `SetMacsec`, `SetSyncMode`,
`FailRadioUnit` / `RestoreRadioUnit` / `ForceSwitchover`, `ApplyPoleSway`,
`StartTopologyScan`, and on the queue disc `SetQueueShaper`, `SetQueueWeight`,
`SetDscpQueue`, `AddGateControlEntry`.

Telemetry (same data the adapter streams northbound): `GetStatusJson()`, and
trace sources `ModulationChange`, `RfSample`, `Capacity`, `PowerConsumption`,
`TimeError`, `ProtectionSwitch`, `LinkState`, `BeamMisalignment`.

See [`doc/ceragon.rst`](doc/ceragon.rst) for the models, equations, attributes,
limitations and validation.
