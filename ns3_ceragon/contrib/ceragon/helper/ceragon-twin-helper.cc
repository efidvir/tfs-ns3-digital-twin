/*
 * Copyright (c) 2026 Ceragon Networks Ltd.
 *
 * SPDX-License-Identifier: GPL-2.0-only
 */
#include "ceragon-twin-helper.h"

#include "ns3/applications-module.h"
#include "ns3/ceragon-radio-channel.h"
#include "ns3/double.h"
#include "ns3/error-model.h"
#include "ns3/internet-module.h"
#include "ns3/ipv4-flow-classifier.h"
#include "ns3/log.h"
#include "ns3/mobility-module.h"
#include "ns3/point-to-point-helper.h"
#include "ns3/point-to-point-net-device.h"
#include "ns3/simulator.h"
#include "ns3/string.h"
#include "ns3/traffic-control-layer.h"
#include "ns3/uinteger.h"

#include <algorithm>
#include <cmath>
#include <iomanip>
#include <iterator>
#include <set>
#include <sstream>
#include <stdexcept>
#include <tuple>

namespace ns3
{

NS_LOG_COMPONENT_DEFINE("CeragonTwinHelper");

namespace
{

std::vector<std::string>
Tokenize(const std::string& line)
{
    std::vector<std::string> out;
    std::istringstream is(line);
    std::string tok;
    while (is >> tok)
    {
        out.push_back(tok);
    }
    return out;
}

std::map<std::string, std::string>
ParseOpts(const std::vector<std::string>& toks, size_t from)
{
    std::map<std::string, std::string> m;
    for (size_t i = from; i < toks.size(); ++i)
    {
        const auto eq = toks[i].find('=');
        if (eq != std::string::npos)
        {
            m[toks[i].substr(0, eq)] = toks[i].substr(eq + 1);
        }
    }
    return m;
}

double
OptD(const std::map<std::string, std::string>& o, const std::string& k, double def)
{
    auto it = o.find(k);
    return it == o.end() ? def : std::stod(it->second);
}

std::string
OptS(const std::map<std::string, std::string>& o, const std::string& k, const std::string& def)
{
    auto it = o.find(k);
    return it == o.end() ? def : it->second;
}

bool
OptB(const std::map<std::string, std::string>& o, const std::string& k, bool def)
{
    auto it = o.find(k);
    if (it == o.end())
    {
        return def;
    }
    return it->second == "1" || it->second == "true" || it->second == "yes" || it->second == "on";
}

/// A plain number within its limits: "18000", not "18GHz"
double
OptNumber(const std::map<std::string, std::string>& o,
          const std::string& k,
          double def,
          double lowest,
          double highest)
{
    auto it = o.find(k);
    if (it == o.end())
    {
        return def;
    }
    std::istringstream is(it->second);
    double v = 0.0;
    if (!(is >> v) || !is.eof() || v < lowest || v > highest)
    {
        std::ostringstream msg;
        msg << k << "=" << it->second << " must be a number from " << lowest << " to " << highest;
        throw std::invalid_argument(msg.str());
    }
    return v;
}

/// A value NS-3 reads with its unit ("100Mbps", "50p"): an error of the scenario if it cannot
template <typename T>
void
CheckUnit(const std::map<std::string, std::string>& o, const std::string& k)
{
    auto it = o.find(k);
    if (it != o.end())
    {
        std::istringstream is(it->second);
        T value;
        is >> value;
        if (is.fail() || std::stod(it->second) <= 0.0)
        {
            throw std::invalid_argument("cannot read " + k + "=" + it->second);
        }
    }
}

/// What a radio-model line can say besides its band
const std::set<std::string> RADIO_OPTIONS{"freq",
                                          "bw",
                                          "carriers",
                                          "maxmod",
                                          "minmod",
                                          "txpower",
                                          "antenna",
                                          "nf",
                                          "latency",
                                          "capacity",
                                          "duplex"};

/**
 * A radio from the options of its radio-model line. What they leave out is a
 * plain value for the band, not the figure of any product.
 */
CeragonRadioModel
MakeRadioModel(const std::string& name, const std::map<std::string, std::string>& o)
{
    CeragonRadioModel r; // a microwave radio
    const std::string band = OptS(o, "band", "");
    if (band == "E")
    {
        r.frequencyMhz = 80000.0;
        r.bandwidthMhz = 500.0;
        r.maxModulation = "64QAM";
        r.txPowerDbm = 15.0;
        r.antennaDiameterM = 0.3;
        r.noiseFigureDb = 8.0;
    }
    else if (band == "V")
    {
        r.frequencyMhz = 60000.0;
        r.bandwidthMhz = 500.0;
        r.maxModulation = "16QAM";
        r.txPowerDbm = 10.0;
        r.antennaDiameterM = 0.2;
        r.noiseFigureDb = 9.0;
    }
    else if (band != "MW")
    {
        throw std::invalid_argument("band=" + band + " must be MW, E or V");
    }
    r.name = name;
    // 1 to 100 GHz: the propagation tables end there
    r.frequencyMhz = OptNumber(o, "freq", r.frequencyMhz, 1000, 100000);
    r.bandwidthMhz = OptNumber(o, "bw", r.bandwidthMhz, 1, 10000);
    r.carriers = static_cast<uint32_t>(OptNumber(o, "carriers", r.carriers, 1, 16));
    r.txPowerDbm = OptNumber(o, "txpower", r.txPowerDbm, -50, 60);
    r.antennaDiameterM = OptNumber(o, "antenna", r.antennaDiameterM, 0.01, 10);
    r.noiseFigureDb = OptNumber(o, "nf", r.noiseFigureDb, 0, 30);
    r.latencyUs = OptNumber(o, "latency", r.latencyUs, 0, 1000000);
    r.capacityMbps = OptNumber(o, "capacity", r.capacityMbps, 0, 1000000);

    r.maxModulation = OptS(o, "maxmod", r.maxModulation);
    const bool mcs = CeragonAcm::FindIndex(CeragonAcm::GetMcsTable(), r.maxModulation) >= 0;
    const auto& table = mcs ? CeragonAcm::GetMcsTable() : CeragonAcm::GetQamTable();
    r.minModulation = OptS(o, "minmod", mcs ? "MCS1" : "QPSK");
    const int floor = CeragonAcm::FindIndex(table, r.minModulation);
    if (floor < 0 || CeragonAcm::FindIndex(table, r.maxModulation) < floor)
    {
        throw std::invalid_argument("minmod=" + r.minModulation + " maxmod=" + r.maxModulation +
                                    " must be a range of BPSK..4096QAM or of MCS1..MCS12");
    }
    const std::string duplex = OptS(o, "duplex", "fdd");
    if (duplex != "fdd" && duplex != "tdd")
    {
        throw std::invalid_argument("duplex=" + duplex + " must be fdd or tdd");
    }
    r.tdd = (duplex == "tdd");
    return r;
}

/// The delay that 99 % of the packets do not exceed, rounded up to the bins of the histogram
double
P99DelayMs(const FlowMonitor::FlowStats& s)
{
    const double wanted = std::ceil(0.99 * s.rxPackets);
    double seen = 0.0;
    for (uint32_t i = 0; s.rxPackets > 0 && i < s.delayHistogram.GetNBins(); ++i)
    {
        seen += s.delayHistogram.GetBinCount(i);
        if (seen >= wanted)
        {
            return std::min(s.delayHistogram.GetBinEnd(i), s.maxDelay.GetSeconds()) * 1e3;
        }
    }
    return 0.0;
}

std::string
Esc(const std::string& s)
{
    std::string r;
    for (char c : s)
    {
        if (c == '"' || c == '\\')
        {
            r.push_back('\\');
        }
        r.push_back(c);
    }
    return r;
}

/// ["a","b"]
std::string
JsonList(const std::vector<std::string>& items)
{
    std::string r = "[";
    for (const auto& item : items)
    {
        r += (r.size() > 1 ? ",\"" : "\"") + Esc(item) + "\"";
    }
    return r + "]";
}

CeragonProtectionMode
ParseProtection(const std::string& s)
{
    if (s == "hsb" || s == "1+1" || s == "1+1_HSB")
    {
        return CeragonProtectionMode::HSB_1PLUS1;
    }
    if (s == "sd" || s == "space-diversity")
    {
        return CeragonProtectionMode::SPACE_DIVERSITY;
    }
    if (s == "ab" || s == "active-backup")
    {
        return CeragonProtectionMode::ACTIVE_BACKUP;
    }
    return CeragonProtectionMode::NONE;
}

CeragonSyncMode
ParseSync(const std::string& s)
{
    if (s == "bc" || s == "ptp" || s == "ptp-bc")
    {
        return CeragonSyncMode::PTP_BOUNDARY_CLOCK;
    }
    if (s == "tc" || s == "ptp-tc")
    {
        return CeragonSyncMode::PTP_TRANSPARENT_CLOCK;
    }
    if (s == "synce" || s == "synce+ptp")
    {
        return CeragonSyncMode::SYNCE_PTP;
    }
    return CeragonSyncMode::NONE;
}

} // namespace

CeragonTwinHelper::CeragonTwinHelper()
    : m_telemetryInterval(Seconds(0)),
      m_dynamicRouting(true),
      m_routePending(false),
      m_built(false),
      m_simTime(0.0),
      m_peakRain(0.0)
{
    m_weather = CreateObject<CeragonWeatherModel>();
    m_helper.SetWeatherModel(m_weather);
    // Fine enough for a percentile; finer bins cost memory on flows that wait seconds in a queue
    m_flowHelper.SetMonitorAttribute("DelayBinWidth", DoubleValue(5e-6));
}

CeragonTwinHelper::~CeragonTwinHelper()
{
    if (m_csv)
    {
        m_csv->close();
    }
}

std::string
CeragonTwinHelper::Key(const std::string& a, const std::string& b) const
{
    const std::string key = a + "->" + b;
    auto it = m_aliases.find(key);
    return (it == m_aliases.end() || m_hops.count(key)) ? key : it->second;
}

bool
CeragonTwinHelper::LoadTopologyFile(const std::string& path)
{
    std::ifstream in(path);
    if (!in)
    {
        m_errors.push_back("cannot open topology file " + path);
        return false;
    }
    std::stringstream ss;
    ss << in.rdbuf();
    return LoadTopologyString(ss.str());
}

bool
CeragonTwinHelper::LoadTopologyString(const std::string& text)
{
    std::istringstream is(text);
    std::string line;
    uint32_t n = 0;
    bool ok = true;
    while (std::getline(is, line))
    {
        ++n;
        const auto hash = line.find('#');
        if (hash != std::string::npos)
        {
            line = line.substr(0, hash);
        }
        ok &= ParseLine(line, n);
    }
    return ok;
}

bool
CeragonTwinHelper::ParseLine(const std::string& line, uint32_t lineNo)
{
    const auto t = Tokenize(line);
    if (t.empty())
    {
        return true;
    }
    const std::string& kw = t[0];
    auto fail = [&](const std::string& msg) {
        m_errors.push_back("line " + std::to_string(lineNo) + ": " + msg);
        return false;
    };
    try
    {
        if (kw == "node" && t.size() >= 5)
        {
            m_nodeDefs.push_back({t[1], t[2], std::stod(t[3]), std::stod(t[4])});
        }
        else if ((kw == "link" || kw == "wire") && t.size() >= 3)
        {
            LinkDef l;
            l.a = t[1];
            l.b = t[2];
            l.wired = (kw == "wire");
            l.opts = ParseOpts(t, 3);
            l.line = lineNo;
            if (l.wired)
            {
                OptNumber(l.opts, "loss", 0, 0, 100);
                CheckUnit<DataRate>(l.opts, "rateback");
            }
            CheckUnit<QueueSize>(l.opts, "queue");
            CheckUnit<QueueSize>(l.opts, "queueback");
            if (l.opts.count("queueback") && !l.opts.count("queue"))
            {
                return fail("queueback= needs queue=");
            }
            if (l.opts.count("queue") && !OptB(l.opts, "qos", true))
            {
                return fail("queue= is the room of a class, and qos=0 has no classes");
            }
            m_linkDefs.push_back(l);
        }
        else if (kw == "radio-model" && t.size() >= 3)
        {
            const auto o = ParseOpts(t, 2);
            for (const auto& [k, v] : o)
            {
                if (k != "band" && !RADIO_OPTIONS.count(k))
                {
                    return fail("radio-model " + t[1] + ": unknown option " + k);
                }
            }
            MakeRadioModel(t[1], o); // says here what is wrong with it
            if (!m_radioModels.emplace(t[1], o).second)
            {
                return fail("radio-model " + t[1] + " is defined twice");
            }
        }
        else if (kw == "route" && t.size() >= 4)
        {
            const std::vector<std::string> steps(t.begin() + 2, t.end());
            if (!m_routeDefs.emplace(t[1], RouteDef{steps, lineNo}).second)
            {
                return fail("flow " + t[1] + " has a route already");
            }
        }
        else if (kw == "rain" && t.size() >= 3 && t[1] == "base")
        {
            m_weather->SetRainRate(std::stod(t[2]));
            m_peakRain = std::max(m_peakRain, std::stod(t[2]));
        }
        else if (kw == "rain" && t.size() >= 4)
        {
            m_weather->ScheduleRainEvent(Seconds(std::stod(t[1])),
                                         Seconds(std::stod(t[2])),
                                         std::stod(t[3]));
            m_peakRain = std::max(m_peakRain, std::stod(t[3]));
        }
        else if (kw == "flow" && t.size() >= 5)
        {
            FlowDef f;
            f.name = t[1];
            f.src = t[2];
            f.dst = t[3];
            f.rate = t[4];
            auto o = ParseOpts(t, 5);
            f.dscp = static_cast<uint8_t>(OptD(o, "dscp", 0));
            f.size = static_cast<uint32_t>(OptD(o, "size", 1400));
            f.start = OptD(o, "start", 1.0);
            f.stop = OptD(o, "stop", -1.0);
            const std::string spacing = OptS(o, "spacing", "even");
            if (spacing != "even" && spacing != "random")
            {
                return fail("flow " + f.name + ": spacing must be even or random, not " + spacing);
            }
            f.random = spacing == "random";
            m_flowDefs.push_back(f);
        }
        else if (kw == "tsn" && t.size() >= 5)
        {
            auto o = ParseOpts(t, 5);
            m_tsnDefs.push_back(
                {t[1],
                 t[2],
                 std::stod(t[3]),
                 std::stod(t[4]),
                 static_cast<uint8_t>(std::stoul(OptS(o, "express_mask", "0x80"), nullptr, 0))});
        }
        else if (kw == "slice" && t.size() >= 5)
        {
            SliceDef s;
            s.a = t[1];
            s.b = t[2];
            s.cos = static_cast<uint8_t>(std::stoul(t[3]));
            s.pir = t[4];
            auto o = ParseOpts(t, 5);
            std::string d = OptS(o, "dscp", "");
            std::istringstream ds(d);
            std::string item;
            while (std::getline(ds, item, ','))
            {
                if (!item.empty())
                {
                    s.dscps.push_back(static_cast<uint8_t>(std::stoul(item)));
                }
            }
            s.weight = static_cast<uint32_t>(OptD(o, "weight", 1));
            m_sliceDefs.push_back(s);
        }
        else if (kw == "event" && t.size() >= 5)
        {
            m_eventDefs.push_back({std::stod(t[1]), t[2], t[3], t[4], t.size() > 5 ? t[5] : ""});
        }
        else
        {
            return fail("unrecognised statement '" + line + "'");
        }
    }
    catch (const std::exception& e)
    {
        return fail(std::string("parse error: ") + e.what());
    }
    return true;
}

void
CeragonTwinHelper::SetDynamicRouting(bool enabled)
{
    m_dynamicRouting = enabled;
}

void
CeragonTwinHelper::EnableTelemetry(Time interval, const std::string& csvPath)
{
    m_telemetryInterval = interval;
    if (!csvPath.empty())
    {
        m_csv = std::make_unique<std::ofstream>(csvPath);
        *m_csv << "time_s,link,model,link_up,capacity_mbps,carrier,freq_mhz,bw_mhz,pol,"
                  "modulation,rsl_dbm,sinr_db,tx_power_dbm,rate_mbps,rain_mmh,rain_att_db,"
                  "power_w,time_error_ns,misalignment_deg\n";
    }
}

void
CeragonTwinHelper::Build()
{
    NS_ASSERT_MSG(!m_built, "CeragonTwinHelper::Build called twice");
    m_built = true;

    // 1. Nodes + positions
    NodeContainer all;
    for (const auto& nd : m_nodeDefs)
    {
        Ptr<Node> node = CreateObject<Node>();
        m_nodes[nd.name] = node;
        all.Add(node);
    }
    MobilityHelper mobility;
    mobility.SetMobilityModel("ns3::ConstantPositionMobilityModel");
    mobility.Install(all);
    for (const auto& nd : m_nodeDefs)
    {
        m_nodes[nd.name]->GetObject<MobilityModel>()->SetPosition(Vector(nd.x, nd.y, 0.0));
    }

    InternetStackHelper internet;
    internet.Install(all);

    // 2. Links
    Ipv4AddressHelper addr;
    addr.SetBase("10.0.0.0", "255.255.255.252");
    std::map<std::string, std::string> modelOf;
    for (const auto& nd : m_nodeDefs)
    {
        modelOf[nd.name] = nd.model;
    }
    NumberLinks();
    for (const auto& l : m_linkDefs)
    {
        if (!m_nodes.count(l.a) || !m_nodes.count(l.b))
        {
            m_errors.push_back("link references unknown node " + l.a + "/" + l.b);
            continue;
        }
        NetDeviceContainer devs;
        if (l.wired)
        {
            devs = InstallWire(l);
            AddHop(l, l.a, l.b, devs.Get(0), devs.Get(1));
            AddHop(l, l.b, l.a, devs.Get(1), devs.Get(0));
        }
        else
        {
            CeragonLinkConfig cfg;
            // A site may host several radio products: link-level model overrides
            const std::string both = OptS(l.opts, "model", "");
            cfg.modelA = OptS(l.opts, "modelA", both.empty() ? modelOf[l.a] : both);
            cfg.modelB = OptS(l.opts, "modelB", both.empty() ? modelOf[l.b] : both);
            try
            {
                cfg.radioA = FindRadioModel(cfg.modelA, l.opts);
                cfg.radioB = FindRadioModel(cfg.modelB, l.opts);
            }
            catch (const std::exception& e)
            {
                m_errors.push_back("line " + std::to_string(l.line) + ": link " + l.a + " " + l.b +
                                   ": " + e.what());
                continue;
            }
            NoteUnknownProducts(l, cfg);
            cfg.frequencyMhz = OptD(l.opts, "freq", 0.0);
            cfg.bandwidthMhz = OptD(l.opts, "bw", 0.0);
            cfg.carriers = static_cast<uint32_t>(OptD(l.opts, "carriers", 0));
            cfg.xpic = l.opts.count("xpic") ? (OptB(l.opts, "xpic", false) ? 1 : 0) : -1;
            cfg.multiband =
                l.opts.count("multiband") ? (OptB(l.opts, "multiband", false) ? 1 : 0) : -1;
            cfg.distanceM = OptD(l.opts, "distance", 0.0);
            cfg.antennaDiameterM = OptD(l.opts, "antenna", 0.0);
            cfg.maxModulation = OptS(l.opts, "maxmod", "");
            cfg.minModulation = OptS(l.opts, "minmod", "");
            cfg.protection = ParseProtection(OptS(l.opts, "protection", "none"));
            cfg.macsec = OptB(l.opts, "macsec", false);
            cfg.atpc = OptB(l.opts, "atpc", false);
            cfg.atpcTargetRslDbm = OptD(l.opts, "rsl", -45.0);
            cfg.sync = ParseSync(OptS(l.opts, "sync", "none"));
            cfg.headerCompression = OptB(l.opts, "hc", false);
            cfg.carrierSleep = OptB(l.opts, "sleep", false);
            devs = m_helper.Install(m_nodes[l.a], m_nodes[l.b], cfg);

            auto devA = DynamicCast<CeragonRadioNetDevice>(devs.Get(0));
            auto devB = DynamicCast<CeragonRadioNetDevice>(devs.Get(1));
            auto ch = DynamicCast<CeragonRadioChannel>(devA->GetChannel());
            if (l.opts.count("fading"))
            {
                ch->SetAttribute("FadingStdDb", DoubleValue(OptD(l.opts, "fading", 0.3)));
            }
            if (l.opts.count("intf"))
            {
                ch->SetInterferenceDbm(OptD(l.opts, "intf", -200.0));
            }
            const std::string ka = AddHop(l, l.a, l.b, devA, devB);
            const std::string kb = AddHop(l, l.b, l.a, devB, devA);
            m_devices[ka] = devA;
            m_devices[kb] = devB;

            if (OptB(l.opts, "qos", true))
            {
                QueueDiscContainer q =
                    m_helper.InstallQos(devs, static_cast<uint32_t>(OptD(l.opts, "strict", 2)));
                m_qdiscs[ka] = DynamicCast<CeragonQosQueueDisc>(q.Get(0));
                m_qdiscs[kb] = DynamicCast<CeragonQosQueueDisc>(q.Get(1));
                if (l.opts.count("queue"))
                {
                    const std::string size = l.opts.at("queue");
                    m_qdiscs[ka]->SetQueueSize(QueueSize(size));
                    m_qdiscs[kb]->SetQueueSize(QueueSize(OptS(l.opts, "queueback", size)));
                }
            }
            for (const auto& [k, d] : {std::make_pair(ka, devA), std::make_pair(kb, devB)})
            {
                d->TraceConnectWithoutContext(
                    "ModulationChange",
                    MakeCallback(&CeragonTwinHelper::OnModulationChange, this).Bind(k));
                d->TraceConnectWithoutContext(
                    "LinkState",
                    MakeCallback(&CeragonTwinHelper::OnLinkState, this).Bind(k, d));
                d->TraceConnectWithoutContext(
                    "ProtectionSwitch",
                    MakeCallback(&CeragonTwinHelper::OnSwitch, this).Bind(k));
            }
        }
        addr.Assign(devs);
        addr.NewNetwork();
    }
    for (auto& [key, hop] : m_hops)
    {
        InstallLoss(hop); // after all links, so that it does not move the radios' random numbers
    }
    Ipv4GlobalRoutingHelper::PopulateRoutingTables();

    // 3. TSN gate control lists
    for (const auto& t : m_tsnDefs)
    {
        auto it = m_qdiscs.find(Key(t.a, t.b));
        if (it == m_qdiscs.end())
        {
            m_errors.push_back("tsn: no QoS queue disc on " + Key(t.a, t.b));
            continue;
        }
        it->second->ClearGateControlList();
        it->second->SetExpressQueues(t.expressMask);
        // Protected window: express queues only, then every gate open
        it->second->AddGateControlEntry(MicroSeconds(t.expressUs), t.expressMask);
        it->second->AddGateControlEntry(MicroSeconds(t.cycleUs - t.expressUs), 0xFF);
    }

    // 4. Transport slices
    for (const auto& s : m_sliceDefs)
    {
        auto it = m_qdiscs.find(Key(s.a, s.b));
        if (it == m_qdiscs.end())
        {
            m_errors.push_back("slice: no QoS queue disc on " + Key(s.a, s.b));
            continue;
        }
        it->second->SetQueueShaper(s.cos, DataRate(s.pir), 32000);
        it->second->SetQueueWeight(s.cos, s.weight);
        for (uint8_t d : s.dscps)
        {
            it->second->SetDscpQueue(d, s.cos);
        }
    }

    // 5. Traffic flows
    auto isolated = [this](const std::string& node) {
        return m_nodes[node]->GetObject<Ipv4>()->GetNInterfaces() < 2; // the loopback alone
    };
    uint16_t port = 10000;
    for (size_t i = 0; i < m_flowDefs.size(); ++i)
    {
        FlowDef& f = m_flowDefs[i];
        if (!m_nodes.count(f.src) || !m_nodes.count(f.dst))
        {
            m_errors.push_back("flow " + f.name + " references unknown node");
            continue;
        }
        if (isolated(f.src) || isolated(f.dst))
        {
            m_errors.push_back("flow " + f.name + ": node " + (isolated(f.src) ? f.src : f.dst) +
                               " has no link");
            continue;
        }
        auto route = m_routeDefs.find(f.name);
        if (route == m_routeDefs.end())
        {
            f.address = PrimaryAddress(f.dst);
        }
        else if (!PinFlow(i, route->second))
        {
            continue; // on another path its numbers would answer another question
        }
        f.port = port++;
        PacketSinkHelper sink("ns3::UdpSocketFactory",
                              InetSocketAddress(Ipv4Address::GetAny(), f.port));
        ApplicationContainer sinkApp = sink.Install(m_nodes[f.dst]);
        sinkApp.Start(Seconds(0.0));

        const auto tos = static_cast<uint8_t>(f.dscp << 2);
        if (f.random)
        {
            auto socket = Socket::CreateSocket(m_nodes[f.src], UdpSocketFactory::GetTypeId());
            socket->SetIpTos(tos);
            socket->Connect(InetSocketAddress(f.address, f.port));
            auto gap = CreateObject<ExponentialRandomVariable>();
            gap->SetAttribute("Mean", DoubleValue(f.size * 8.0 / DataRate(f.rate).GetBitRate()));
            Simulator::Schedule(Seconds(f.start + gap->GetValue()),
                                &CeragonTwinHelper::SendAtRandom,
                                this,
                                i,
                                socket,
                                gap);
        }
        else
        {
            OnOffHelper onoff("ns3::UdpSocketFactory", InetSocketAddress(f.address, f.port));
            onoff.SetConstantRate(DataRate(f.rate), f.size);
            onoff.SetAttribute("Tos", UintegerValue(tos));
            ApplicationContainer app = onoff.Install(m_nodes[f.src]);
            app.Start(Seconds(f.start));
            if (f.stop > 0.0)
            {
                app.Stop(Seconds(f.stop));
            }
        }
        Simulator::Schedule(Seconds(f.start), &CeragonTwinHelper::NotePath, this, i);
    }
    for (const auto& [name, route] : m_routeDefs)
    {
        if (std::none_of(m_flowDefs.begin(), m_flowDefs.end(), [&n = name](const FlowDef& f) {
                return f.name == n;
            }))
        {
            m_errors.push_back("line " + std::to_string(route.line) + ": route: no flow " + name);
        }
    }

    // 6. Control events
    for (const auto& e : m_eventDefs)
    {
        Simulator::Schedule(Seconds(e.t), &CeragonTwinHelper::ApplyEvent, this, e);
    }

    m_monitor = m_flowHelper.InstallAll();
    if (m_telemetryInterval.IsStrictlyPositive())
    {
        Simulator::Schedule(m_telemetryInterval, &CeragonTwinHelper::Sample, this);
    }
}

void
CeragonTwinHelper::NumberLinks()
{
    std::map<std::pair<std::string, std::string>, uint32_t> count;
    for (const bool wired : {false, true})
    {
        for (auto& l : m_linkDefs)
        {
            if (l.wired == wired)
            {
                l.number = ++count[std::minmax(l.a, l.b)];
            }
        }
    }
}

std::optional<CeragonRadioModel>
CeragonTwinHelper::FindRadioModel(const std::string& name,
                                  const std::map<std::string, std::string>& linkOpts) const
{
    auto it = m_radioModels.find(name);
    if (it == m_radioModels.end())
    {
        return std::nullopt; // a product
    }
    if (OptB(linkOpts, "multiband", false))
    {
        throw std::invalid_argument("multiband=1 is for products; give a radio-model two links");
    }
    auto opts = linkOpts;
    opts.insert(it->second.begin(), it->second.end()); // only what the link line does not say
    return MakeRadioModel(name, opts);
}

void
CeragonTwinHelper::NoteUnknownProducts(const LinkDef& l, const CeragonLinkConfig& cfg)
{
    for (const auto& [model, radio] :
         {std::tie(cfg.modelA, cfg.radioA), std::tie(cfg.modelB, cfg.radioB)})
    {
        if (!radio && !CeragonPortfolio::Resolve(model))
        {
            m_errors.push_back("line " + std::to_string(l.line) + ": link " + l.a + " " + l.b +
                               ": no product and no radio-model is called '" + model +
                               "', simulated as a plain 23 GHz radio");
            return;
        }
    }
}

NetDeviceContainer
CeragonTwinHelper::InstallWire(const LinkDef& l)
{
    PointToPointHelper p2p;
    p2p.SetDeviceAttribute("DataRate", StringValue(OptS(l.opts, "rate", "10Gbps")));
    p2p.SetChannelAttribute("Delay", StringValue(OptS(l.opts, "delay", "5us")));
    if (l.opts.count("queue"))
    {
        // One plain FIFO of that size, instead of ns-3's default FqCoDel over a 100 packet FIFO
        p2p.SetQueue("ns3::DropTailQueue", "MaxSize", StringValue(l.opts.at("queue")));
        p2p.DisableFlowControl();
    }
    NetDeviceContainer devs = p2p.Install(m_nodes[l.a], m_nodes[l.b]);
    if (l.opts.count("rateback"))
    {
        devs.Get(1)->SetAttribute("DataRate", StringValue(l.opts.at("rateback")));
    }
    if (l.opts.count("queueback"))
    {
        auto queue = DynamicCast<PointToPointNetDevice>(devs.Get(1))->GetQueue();
        queue->SetAttribute("MaxSize", StringValue(l.opts.at("queueback")));
    }
    return devs;
}

void
CeragonTwinHelper::InstallLoss(Hop& hop)
{
    const double percent = hop.link->wired ? OptD(hop.link->opts, "loss", 0.0) : 0.0;
    if (percent > 0.0)
    {
        Ptr<RateErrorModel> loss = CreateObject<RateErrorModel>();
        loss->SetUnit(RateErrorModel::ERROR_UNIT_PACKET);
        loss->SetRate(percent / 100.0);
        DynamicCast<PointToPointNetDevice>(hop.in)->SetReceiveErrorModel(loss);
        hop.in->TraceConnectWithoutContext("PhyRxDrop",
                                           MakeBoundCallback(&CeragonTwinHelper::CountLost, &hop));
    }
}

std::string
CeragonTwinHelper::AddHop(const LinkDef& l,
                          const std::string& from,
                          const std::string& to,
                          Ptr<NetDevice> out,
                          Ptr<NetDevice> in)
{
    const std::string pair = from + "->" + to;
    const std::string number = std::to_string(l.number);
    const std::string key = l.number > 1 ? pair + ":" + number : pair;
    Hop& hop = m_hops[key];
    hop.step = l.number > 1 ? to + ":" + number : to;
    hop.to = to;
    hop.link = &l;
    hop.out = out;
    hop.in = in;
    out->TraceConnectWithoutContext("PhyTxEnd",
                                    MakeBoundCallback(&CeragonTwinHelper::CountSent, &hop));
    (l.wired ? m_wireKeys : m_radioLinkKeys).push_back(key);

    m_aliases[pair + ":" + number] = key;
    const std::string name = OptS(l.opts, "name", "");
    if (!name.empty() && !m_aliases.emplace(pair + ":" + name, key).second && from == l.a)
    {
        m_errors.push_back("line " + std::to_string(l.line) + ": name=" + name +
                           " is taken already between " + from + " and " + to);
    }
    return key;
}

void
CeragonTwinHelper::CountSent(Hop* hop, Ptr<const Packet> packet)
{
    hop->bytes += packet->GetSize();
    hop->packets++;
    hop->last = Simulator::Now();
}

void
CeragonTwinHelper::CountLost(Hop* hop, Ptr<const Packet> packet)
{
    hop->lost++;
}

bool
CeragonTwinHelper::PinFlow(size_t flow, const RouteDef& route)
{
    FlowDef& f = m_flowDefs[flow];
    auto fail = [&](const std::string& msg) {
        m_errors.push_back("line " + std::to_string(route.line) + ": route " + f.name + ": " + msg);
        return false;
    };
    if (route.steps.front() != f.src)
    {
        return fail("it starts at " + route.steps.front() + ", the flow at " + f.src);
    }
    std::vector<const Hop*> path;
    std::set<std::string> seen{f.src};
    std::string at = f.src;
    for (size_t i = 1; i < route.steps.size(); ++i)
    {
        auto it = m_hops.find(Key(at, route.steps[i]));
        if (it == m_hops.end())
        {
            return fail("no link from " + at + " to " + route.steps[i]);
        }
        at = it->second.to;
        path.push_back(&it->second);
        if (!seen.insert(at).second)
        {
            return fail("it passes " + at + " twice");
        }
    }
    if (at != f.dst)
    {
        return fail("it ends at " + at + ", the flow at " + f.dst);
    }

    // Routes go by destination, so the flow gets an address of its own at its destination,
    // and every node on the path a route to that address
    f.address = Ipv4Address(Ipv4Address("172.16.0.1").Get() + static_cast<uint32_t>(flow));
    m_nodes[f.dst]->GetObject<Ipv4>()->AddAddress(
        0,
        Ipv4InterfaceAddress(f.address, Ipv4Mask::GetOnes()));
    for (const Hop* hop : path)
    {
        Ptr<Ipv4> from = hop->out->GetNode()->GetObject<Ipv4>();
        Ptr<Ipv4> next = hop->in->GetNode()->GetObject<Ipv4>();
        m_pinned.push_back({from,
                            static_cast<uint32_t>(from->GetInterfaceForDevice(hop->out)),
                            f.address,
                            next->GetAddress(next->GetInterfaceForDevice(hop->in), 0).GetLocal()});
        AddPinnedStep(m_pinned.back());
    }
    return true;
}

void
CeragonTwinHelper::AddPinnedStep(const PinnedStep& s)
{
    Ipv4StaticRoutingHelper().GetStaticRouting(s.node)->AddHostRouteTo(s.flow, s.next, s.interface);
}

std::vector<std::string>
CeragonTwinHelper::PathOf(const FlowDef& f) const
{
    auto up = [](Ptr<NetDevice> dev) {
        auto ipv4 = dev->GetNode()->GetObject<Ipv4>();
        return ipv4->IsUp(ipv4->GetInterfaceForDevice(dev));
    };
    Ipv4Header header;
    header.SetDestination(f.address);
    std::vector<std::string> path{f.src};
    Ptr<Node> at = m_nodes.at(f.src);
    while (at != m_nodes.at(f.dst))
    {
        Socket::SocketErrno error;
        auto routing = at->GetObject<Ipv4>()->GetRoutingProtocol();
        auto route = routing->RouteOutput(nullptr, header, nullptr, error);
        auto hop = std::find_if(m_hops.begin(), m_hops.end(), [&route](const auto& h) {
            return route && h.second.out == route->GetOutputDevice();
        });
        // No route, a link that is down, or a loop: the flow has no way now
        if (hop == m_hops.end() || !up(hop->second.out) || !up(hop->second.in) ||
            path.size() > m_nodes.size())
        {
            return {};
        }
        path.push_back(hop->second.step);
        at = hop->second.in->GetNode();
    }
    return path;
}

void
CeragonTwinHelper::NotePath(size_t flow)
{
    FlowDef& f = m_flowDefs[flow];
    auto path = PathOf(f);
    if (f.paths.empty() || f.paths.back().second != path)
    {
        f.paths.emplace_back(Simulator::Now().GetSeconds(), path);
    }
}

void
CeragonTwinHelper::SendAtRandom(size_t flow,
                                Ptr<Socket> socket,
                                Ptr<ExponentialRandomVariable> gap)
{
    const FlowDef& f = m_flowDefs[flow];
    if (f.stop > 0.0 && Simulator::Now() >= Seconds(f.stop))
    {
        return;
    }
    socket->Send(Create<Packet>(f.size));
    Simulator::Schedule(Seconds(gap->GetValue()),
                        &CeragonTwinHelper::SendAtRandom,
                        this,
                        flow,
                        socket,
                        gap);
}

double
CeragonTwinHelper::CarriedMbps(const Hop& hop) const
{
    // Average from the start of the first flow to the end of the last one, or to the last packet
    double from = m_simTime;
    double to = hop.last.GetSeconds();
    for (const auto& f : m_flowDefs)
    {
        if (f.port)
        {
            from = std::min(from, f.start);
            to = std::max(to, f.stop > 0.0 ? std::min(f.stop, m_simTime) : m_simTime);
        }
    }
    return hop.bytes ? hop.bytes * 8.0 / (to - from) / 1e6 : 0.0;
}

uint64_t
CeragonTwinHelper::DroppedPackets(const Hop& wire)
{
    auto tc = wire.out->GetNode()->GetObject<TrafficControlLayer>();
    auto qdisc = tc->GetRootQueueDiscOnDevice(wire.out);
    auto queue = DynamicCast<PointToPointNetDevice>(wire.out)->GetQueue();
    return queue->GetTotalDroppedPackets() + (qdisc ? qdisc->GetStats().nTotalDroppedPackets : 0);
}

std::string
CeragonTwinHelper::HopJson(const std::string& key, double capacityMbps) const
{
    const Hop& hop = m_hops.at(key);
    const double carried = CarriedMbps(hop);
    const std::string name = OptS(hop.link->opts, "name", "");
    std::ostringstream os;
    os << std::fixed << std::setprecision(4) << ",\"carried_mbps\":" << carried
       << ",\"utilisation_pct\":" << (capacityMbps > 0.0 ? 100.0 * carried / capacityMbps : 0.0);
    if (!name.empty())
    {
        os << ",\"name\":\"" << Esc(name) << "\"";
    }
    return os.str();
}

std::string
CeragonTwinHelper::WiresJson() const
{
    std::ostringstream os;
    os << std::fixed << std::setprecision(4) << "[";
    for (size_t i = 0; i < m_wireKeys.size(); ++i)
    {
        const Hop& hop = m_hops.at(m_wireKeys[i]);
        DataRateValue rate;
        hop.out->GetAttribute("DataRate", rate);
        const double mbps = rate.Get().GetBitRate() / 1e6;
        os << (i ? "," : "") << "{\"link\":\"" << Esc(m_wireKeys[i]) << "\",\"medium\":\""
           << Esc(OptS(hop.link->opts, "medium", "unknown")) << "\",\"rate_mbps\":" << mbps
           << HopJson(m_wireKeys[i], mbps) << ",\"tx_packets\":" << hop.packets
           << ",\"drops\":" << DroppedPackets(hop) << ",\"lost\":" << hop.lost << "}";
    }
    os << "]";
    return os.str();
}

std::string
CeragonTwinHelper::RadioModelsJson() const
{
    std::ostringstream os;
    os << std::fixed << std::setprecision(4) << "[";
    for (auto it = m_radioModels.begin(); it != m_radioModels.end(); ++it)
    {
        const auto& [name, opts] = *it;
        const CeragonRadioModel r = MakeRadioModel(name, opts);
        std::vector<std::string> assumed;
        std::copy_if(RADIO_OPTIONS.begin(),
                     RADIO_OPTIONS.end(),
                     std::back_inserter(assumed),
                     [&o = opts](const std::string& k) { return !o.count(k); });
        os << (it == m_radioModels.begin() ? "" : ",") << "{\"name\":\"" << Esc(name)
           << "\",\"band\":\"" << opts.at("band") << "\",\"freq\":" << r.frequencyMhz
           << ",\"bw\":" << r.bandwidthMhz << ",\"carriers\":" << r.carriers << ",\"maxmod\":\""
           << Esc(r.maxModulation) << "\",\"minmod\":\"" << Esc(r.minModulation)
           << "\",\"txpower\":" << r.txPowerDbm << ",\"antenna\":" << r.antennaDiameterM
           << ",\"nf\":" << r.noiseFigureDb << ",\"latency\":" << r.latencyUs << ",\"capacity\":"
           << r.capacityMbps << ",\"duplex\":\"" << (r.tdd ? "tdd" : "fdd")
           << "\",\"assumed\":" << JsonList(assumed) << "}";
    }
    os << "]";
    return os.str();
}

Ipv4Address
CeragonTwinHelper::PrimaryAddress(const std::string& node) const
{
    Ptr<Ipv4> ipv4 = m_nodes.at(node)->GetObject<Ipv4>();
    NS_ASSERT_MSG(ipv4->GetNInterfaces() > 1, "node " << node << " has no interfaces");
    return ipv4->GetAddress(1, 0).GetLocal();
}

void
CeragonTwinHelper::ApplyEvent(const EventDef& e)
{
    auto dev = GetDevice(e.a, e.b);
    if (!dev)
    {
        AddTimeline("error", "event " + e.action + ": no radio " + Key(e.a, e.b));
        return;
    }
    auto peer = DynamicCast<CeragonRadioChannel>(dev->GetChannel())->GetPeer(dev);
    const std::string& v = e.value;
    const auto nC = dev->GetNCarriers();
    if (e.action == "fail-unit")
    {
        dev->FailRadioUnit(v.empty() ? 0 : std::stoul(v));
    }
    else if (e.action == "restore-unit")
    {
        dev->RestoreRadioUnit(v.empty() ? 0 : std::stoul(v));
    }
    else if (e.action == "switchover")
    {
        dev->ForceSwitchover();
    }
    else if (e.action == "pole-sway")
    {
        dev->ApplyPoleSway(std::stod(v));
    }
    else if (e.action == "topo-scan")
    {
        dev->StartTopologyScan();
        if (peer)
        {
            peer->StartTopologyScan();
        }
    }
    else if (e.action == "tx-power")
    {
        for (uint32_t i = 0; i < nC; ++i)
        {
            dev->SetCarrierTxPower(i, std::stod(v));
        }
    }
    else if (e.action == "freq")
    {
        dev->SetCarrierFrequency(0, std::stod(v));
        if (peer)
        {
            peer->SetCarrierFrequency(0, std::stod(v));
        }
    }
    else if (e.action == "min-mod" || e.action == "max-mod")
    {
        for (uint32_t i = 0; i < nC; ++i)
        {
            const auto& c = dev->GetCarrier(i);
            const auto& table = c.acm.GetTable();
            const std::string lo =
                (e.action == "min-mod") ? v : table[c.acm.GetMinIndex()].name;
            const std::string hi =
                (e.action == "max-mod") ? v : table[c.acm.GetMaxIndex()].name;
            dev->SetCarrierModulationRange(i, lo, hi);
        }
    }
    else if (e.action == "interference")
    {
        DynamicCast<CeragonRadioChannel>(dev->GetChannel())->SetInterferenceDbm(std::stod(v));
    }
    else if (e.action == "carrier-off" || e.action == "carrier-on")
    {
        const uint32_t i = v.empty() ? 0 : std::stoul(v);
        if (i < nC)
        {
            dev->SetCarrierEnabled(i, e.action == "carrier-on");
        }
    }
    else if (e.action == "macsec")
    {
        dev->SetMacsec(v != "0", "gcm-aes-256");
    }
    else if (e.action == "atpc")
    {
        dev->SetAtpc(v != "0", -45.0);
    }
    else if (e.action == "adaptive")
    {
        dev->SetAdaptiveModulation(v != "0");
    }
    else
    {
        AddTimeline("error", "unknown action " + e.action);
        return;
    }
    dev->UpdateLinkState();
    if (peer)
    {
        peer->UpdateLinkState();
    }
    AddTimeline("control", Key(e.a, e.b) + " " + e.action + (v.empty() ? "" : " " + v));
}

void
CeragonTwinHelper::AddTimeline(const std::string& type, const std::string& detail)
{
    if (m_timeline.size() < 5000)
    {
        m_timeline.push_back({Simulator::Now().GetSeconds(), type, detail});
    }
}

void
CeragonTwinHelper::OnModulationChange(std::string link,
                                      uint32_t carrier,
                                      std::string from,
                                      std::string to)
{
    AddTimeline("acm",
                link + " carrier " + std::to_string(carrier) + " " + from + " -> " + to);
}

void
CeragonTwinHelper::OnSwitch(std::string link, uint32_t from, uint32_t to)
{
    AddTimeline("protection",
                link + " radio unit " + std::to_string(from) + " -> " + std::to_string(to));
}

void
CeragonTwinHelper::OnLinkState(std::string link, Ptr<CeragonRadioNetDevice> dev, bool up)
{
    AddTimeline("link", link + (up ? " UP" : " DOWN"));
    if (!m_dynamicRouting)
    {
        return;
    }
    Ptr<Ipv4> ipv4 = dev->GetNode()->GetObject<Ipv4>();
    const int32_t ifc = ipv4->GetInterfaceForDevice(dev);
    if (ifc < 0)
    {
        return;
    }
    if (up)
    {
        ipv4->SetUp(ifc);
    }
    else
    {
        ipv4->SetDown(ifc);
        // That took the routes over this interface away; a pinned flow keeps its way and waits
        for (const auto& s : m_pinned)
        {
            if (s.node == ipv4 && s.interface == static_cast<uint32_t>(ifc))
            {
                AddPinnedStep(s);
            }
        }
    }
    if (!m_routePending)
    {
        m_routePending = true;
        Simulator::Schedule(MilliSeconds(20), &CeragonTwinHelper::RecomputeRoutes, this);
    }
}

void
CeragonTwinHelper::RecomputeRoutes()
{
    m_routePending = false;
    Ipv4GlobalRoutingHelper::RecomputeRoutingTables();
    AddTimeline("routing", "global routes recomputed");
    for (size_t i = 0; i < m_flowDefs.size(); ++i)
    {
        const FlowDef& f = m_flowDefs[i];
        if (!f.paths.empty() && (f.stop <= 0.0 || Simulator::Now().GetSeconds() < f.stop))
        {
            NotePath(i);
        }
    }
}

void
CeragonTwinHelper::Sample()
{
    const double now = Simulator::Now().GetSeconds();
    for (const auto& key : m_radioLinkKeys)
    {
        auto dev = m_devices[key];
        const double cap = dev->GetAggregateCapacityBps();
        auto& st = m_linkStats[key];
        st.minCap = std::min(st.minCap, cap);
        st.maxCap = std::max(st.maxCap, cap);
        st.sumCap += cap;
        st.samples++;
        if (m_csv)
        {
            auto ch = DynamicCast<CeragonRadioChannel>(dev->GetChannel());
            for (uint32_t i = 0; i < dev->GetNCarriers(); ++i)
            {
                const auto& c = dev->GetCarrier(i);
                *m_csv << std::fixed << std::setprecision(3) << now << "," << key << ","
                       << dev->GetProductModel() << "," << (dev->IsLinkUp() ? 1 : 0) << ","
                       << cap / 1e6 << "," << i << "," << c.frequencyMhz << ","
                       << c.bandwidthMhz << "," << (c.verticalPol ? "V" : "H") << ","
                       << c.acm.GetCurrentName() << "," << c.rslDbm << "," << c.sinrDb << ","
                       << c.txPowerDbm << "," << c.rateBps / 1e6 << ","
                       << (ch ? ch->GetRainRate() : 0.0) << "," << c.rainAttDb << ","
                       << dev->GetPowerConsumptionW() << "," << dev->GetTimeErrorNs() << ","
                       << dev->GetMisalignmentDeg() << "\n";
            }
        }
    }
    m_peakRain = std::max(m_peakRain, m_weather->GetRainRate());
    Simulator::Schedule(m_telemetryInterval, &CeragonTwinHelper::Sample, this);
}

void
CeragonTwinHelper::Run(Time stopTime)
{
    if (!m_built)
    {
        Build();
    }
    m_simTime = stopTime.GetSeconds();
    Simulator::Stop(stopTime);
    Simulator::Run();
    if (m_csv)
    {
        m_csv->flush();
    }
}

std::string
CeragonTwinHelper::GetReportJson()
{
    std::ostringstream os;
    os << std::fixed << std::setprecision(4);
    os << "{\"engine\":\"ns-3 ceragon functional twin\",\"sim_time_s\":" << m_simTime
       << ",\"peak_rain_mmh\":" << m_peakRain << ",\"nodes\":[";
    for (size_t i = 0; i < m_nodeDefs.size(); ++i)
    {
        const auto& n = m_nodeDefs[i];
        const bool generic = m_radioModels.count(n.model);
        const auto* spec = generic ? nullptr : CeragonPortfolio::Resolve(n.model);
        os << (i ? "," : "") << "{\"name\":\"" << Esc(n.name) << "\",\"model\":\""
           << Esc(spec ? spec->model : n.model) << "\",\"family\":\""
           << (spec ? spec->family : (generic ? "radio-model" : "host")) << "\",\"x\":" << n.x
           << ",\"y\":" << n.y << "}";
    }
    os << "],\"links\":[";
    bool first = true;
    for (const auto& key : m_radioLinkKeys)
    {
        auto dev = m_devices[key];
        const auto& st = m_linkStats[key];
        const double avail =
            m_simTime > 0 ? 1.0 - dev->GetOutageTime().GetSeconds() / m_simTime : 1.0;
        os << (first ? "" : ",") << "{\"link\":\"" << Esc(key) << "\",\"availability\":"
           << std::max(0.0, avail) << ",\"min_capacity_mbps\":"
           << (st.samples ? st.minCap / 1e6 : dev->GetAggregateCapacityBps() / 1e6)
           << ",\"avg_capacity_mbps\":"
           << (st.samples ? st.sumCap / st.samples / 1e6 : dev->GetAggregateCapacityBps() / 1e6)
           << ",\"max_capacity_mbps\":"
           << (st.samples ? st.maxCap / 1e6 : dev->GetAggregateCapacityBps() / 1e6);
        auto q = m_qdiscs.find(key);
        if (q != m_qdiscs.end())
        {
            os << ",\"qos\":{\"gate_cycle_us\":" << q->second->GetGateCycleTime().GetMicroSeconds()
               << ",\"gate_blocked\":" << q->second->GetGateBlockedEvents()
               << ",\"drops\":" << q->second->GetStats().nTotalDroppedPackets
               << ",\"dequeued_per_cos\":[";
            for (uint8_t c = 0; c < CeragonQosQueueDisc::N_QUEUES; ++c)
            {
                os << (c ? "," : "") << q->second->GetDequeuedPackets(c);
            }
            os << "]}";
        }
        os << ",\"state\":" << dev->GetStatusJson()
           << HopJson(key,
                      st.samples ? st.sumCap / st.samples / 1e6
                                 : dev->GetAggregateCapacityBps() / 1e6)
           << "}";
        first = false;
    }
    os << "],\"wires\":" << WiresJson() << ",\"radio_models\":" << RadioModelsJson()
       << ",\"flows\":[";
    std::map<uint16_t, const FlowDef*> byPort;
    for (const auto& f : m_flowDefs)
    {
        byPort[f.port] = &f;
    }
    first = true;
    if (m_monitor)
    {
        m_monitor->CheckForLostPackets();
        auto classifier = DynamicCast<Ipv4FlowClassifier>(m_flowHelper.GetClassifier());
        for (const auto& [id, s] : m_monitor->GetFlowStats())
        {
            const auto tuple = classifier->FindFlow(id);
            auto it = byPort.find(tuple.destinationPort);
            if (it == byPort.end())
            {
                continue;
            }
            const FlowDef& f = *it->second;
            const double stop = (f.stop > 0.0) ? std::min(f.stop, m_simTime) : m_simTime;
            const double window = std::max(1e-9, stop - f.start);
            const double thr = s.rxBytes * 8.0 / window / 1e6;
            const double loss =
                s.txPackets ? 100.0 * (s.txPackets - s.rxPackets) / double(s.txPackets) : 0.0;
            const double delay = s.rxPackets ? s.delaySum.GetSeconds() * 1e3 / s.rxPackets : 0.0;
            const double jitter =
                s.rxPackets > 1 ? s.jitterSum.GetSeconds() * 1e3 / (s.rxPackets - 1) : 0.0;
            os << (first ? "" : ",") << "{\"name\":\"" << Esc(f.name) << "\",\"src\":\""
               << Esc(f.src) << "\",\"dst\":\"" << Esc(f.dst) << "\",\"dscp\":" << +f.dscp
               << ",\"offered_mbps\":" << DataRate(f.rate).GetBitRate() / 1e6
               << ",\"throughput_mbps\":" << thr << ",\"tx_packets\":" << s.txPackets
               << ",\"rx_packets\":" << s.rxPackets << ",\"loss_pct\":" << loss
               << ",\"mean_delay_ms\":" << delay << ",\"mean_jitter_ms\":" << jitter
               << ",\"p99_delay_ms\":" << P99DelayMs(s)
               << ",\"max_delay_ms\":" << s.maxDelay.GetSeconds() * 1e3 << ",\"path\":"
               << JsonList(f.paths.empty() ? std::vector<std::string>() : f.paths.front().second)
               << ",\"path_changes\":[";
            for (size_t i = 1; i < f.paths.size(); ++i)
            {
                os << (i > 1 ? "," : "") << "{\"t\":" << f.paths[i].first
                   << ",\"path\":" << JsonList(f.paths[i].second) << "}";
            }
            os << "]}";
            first = false;
        }
    }
    os << "],\"timeline\":[";
    for (size_t i = 0; i < m_timeline.size(); ++i)
    {
        const auto& e = m_timeline[i];
        os << (i ? "," : "") << "{\"t\":" << e.t << ",\"type\":\"" << e.type << "\",\"detail\":\""
           << Esc(e.detail) << "\"}";
    }
    os << "],\"errors\":[";
    for (size_t i = 0; i < m_errors.size(); ++i)
    {
        os << (i ? "," : "") << "\"" << Esc(m_errors[i]) << "\"";
    }
    os << "]}";
    return os.str();
}

void
CeragonTwinHelper::PrintReport(std::ostream& os)
{
    os << "===CERAGON_TWIN_METRICS_START===\n"
       << GetReportJson() << "\n===CERAGON_TWIN_METRICS_END===" << std::endl;
}

std::string
CeragonTwinHelper::PortfolioJson()
{
    std::ostringstream os;
    os << "[";
    const auto& cat = CeragonPortfolio::GetCatalog();
    for (size_t i = 0; i < cat.size(); ++i)
    {
        const auto& s = cat[i];
        os << (i ? "," : "") << "{\"model\":\"" << s.model << "\",\"family\":\"" << s.family
           << "\",\"api_flavor\":\"" << s.FlavorString() << "\",\"bands\":[";
        for (size_t b = 0; b < s.bands.size(); ++b)
        {
            os << (b ? "," : "") << "\"" << s.bands[b].name << "\"";
        }
        os << "],\"max_capacity_gbps\":" << s.maxCapacityGbps << ",\"topology\":\"" << s.topology
           << "\",\"duplex\":\"" << s.duplex << "\",\"radio_carriers\":" << s.radioCarriers
           << ",\"max_modulation\":\"" << s.maxModulation << "\",\"channel_bandwidths_mhz\":[";
        for (size_t c = 0; c < s.channelBandwidthsMhz.size(); ++c)
        {
            os << (c ? "," : "") << s.channelBandwidthsMhz[c];
        }
        os << "],\"features\":\"" << s.FeatureString() << "\",\"api_verified\":"
           << (s.apiVerified ? "true" : "false") << "}";
    }
    os << "]";
    return os.str();
}

Ptr<Node>
CeragonTwinHelper::GetNode(const std::string& name) const
{
    auto it = m_nodes.find(name);
    return it == m_nodes.end() ? nullptr : it->second;
}

Ptr<CeragonRadioNetDevice>
CeragonTwinHelper::GetDevice(const std::string& a, const std::string& b) const
{
    auto it = m_devices.find(Key(a, b));
    return it == m_devices.end() ? nullptr : it->second;
}

Ptr<CeragonQosQueueDisc>
CeragonTwinHelper::GetQueueDisc(const std::string& a, const std::string& b) const
{
    auto it = m_qdiscs.find(Key(a, b));
    return it == m_qdiscs.end() ? nullptr : it->second;
}

Ptr<CeragonWeatherModel>
CeragonTwinHelper::GetWeather() const
{
    return m_weather;
}

CeragonHelper&
CeragonTwinHelper::GetHelper()
{
    return m_helper;
}

std::vector<std::string>
CeragonTwinHelper::GetErrors() const
{
    return m_errors;
}

} // namespace ns3
