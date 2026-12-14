/*
 * Copyright (c) 2026 Ceragon Networks Ltd.
 *
 * SPDX-License-Identifier: GPL-2.0-only
 *
 * Unit and system tests for the Ceragon functional-twin module.
 */
#include "ns3/applications-module.h"
#include "ns3/ceragon-acm.h"
#include "ns3/ceragon-helper.h"
#include "ns3/ceragon-oran-xhaul.h"
#include "ns3/ceragon-portfolio.h"
#include "ns3/ceragon-propagation.h"
#include "ns3/ceragon-qos-queue-disc.h"
#include "ns3/ceragon-radio-net-device.h"
#include "ns3/ceragon-twin-helper.h"
#include "ns3/core-module.h"
#include "ns3/internet-module.h"
#include "ns3/network-module.h"
#include "ns3/test.h"

#include <algorithm>
#include <set>

using namespace ns3;

namespace
{

/// Build a two-node Ceragon hop
NetDeviceContainer
MakeHop(NodeContainer& nodes,
        const std::string& modelA,
        const std::string& modelB,
        double distanceM,
        CeragonLinkConfig cfg = CeragonLinkConfig(),
        Ptr<CeragonWeatherModel> weather = nullptr)
{
    nodes.Create(2);
    CeragonHelper helper;
    if (weather)
    {
        helper.SetWeatherModel(weather);
    }
    helper.SetChannelAttribute("FadingStdDb", DoubleValue(0.0));
    cfg.modelA = modelA;
    cfg.modelB = modelB;
    cfg.distanceM = distanceM;
    return helper.Install(nodes.Get(0), nodes.Get(1), cfg);
}

Ptr<CeragonRadioNetDevice>
Dev(const NetDeviceContainer& d, uint32_t i)
{
    return DynamicCast<CeragonRadioNetDevice>(d.Get(i));
}

/// Build and run a scenario; its report
std::string
RunScenario(CeragonTwinHelper& twin, const std::string& scenario, double seconds)
{
    NS_ABORT_MSG_UNLESS(twin.LoadTopologyString(scenario), twin.GetErrors().front());
    twin.EnableTelemetry(MilliSeconds(10), "");
    twin.Build();
    twin.Run(Seconds(seconds));
    const std::string report = twin.GetReportJson();
    Simulator::Destroy();
    return report;
}

/// What was wrong first, or nothing. A test case goes on after an assertion that fails
std::string
FirstError(const CeragonTwinHelper& twin)
{
    return twin.GetErrors().empty() ? "" : twin.GetErrors().front();
}

/// A number of the report: the first @p key after @p object, such as "link":"a->b"
double
Value(const std::string& report, const std::string& object, const std::string& key)
{
    const std::string name = "\"" + key + "\":";
    const auto at = report.find(object);
    NS_ABORT_MSG_IF(at == std::string::npos, object << " is not in the report");
    return std::stod(report.substr(report.find(name, at) + name.size()));
}

bool
Has(const std::string& report, const std::string& text)
{
    return report.find(text) != std::string::npos;
}

} // namespace

// ---------------------------------------------------------------------------
class CeragonPortfolioTestCase : public TestCase
{
  public:
    CeragonPortfolioTestCase()
        : TestCase("Portfolio catalog, vendor-string resolution and capability gating")
    {
    }

  private:
    void DoRun() override
    {
        NS_TEST_ASSERT_MSG_EQ(CeragonPortfolio::GetCatalog().size(), 31, "31 explicit models");
        NS_TEST_ASSERT_MSG_EQ(CeragonPortfolio::GetFamilyFallbacks().size(), 5, "5 families");
        for (const auto& spec : CeragonPortfolio::GetCatalog())
        {
            NS_TEST_ASSERT_MSG_EQ(CeragonPortfolio::Resolve(spec.model), &spec, spec.model);
            for (const auto& a : spec.aliases)
            {
                NS_TEST_ASSERT_MSG_EQ(CeragonPortfolio::Resolve(a), &spec, a);
            }
        }
        const std::vector<std::pair<std::string, std::string>> cases{
            {"FibeAir IP20C", "IP-20C"},
            {"ip_50cx", "IP-50CX"},
            {"Ceragon IP-50EXA", "IP-50EXA"},
            {"Siklu EtherHaul-8010FX", "EH-8010FX"},
            {"EtherHaul 8020", "EH-8020FX"},
            {"Ceragon-MH-T261-ctu-96", "MH-T261"},
            {"MultiHaul TG N366", "MH-N366"},
            {"IP-20 Evolution LH", "IP-20A-LH"},
            {"IP-50CXB", "IP-50CX"},
            {"IP-100E", "IP-100E"}};
        for (const auto& [raw, expected] : cases)
        {
            const auto* s = CeragonPortfolio::Resolve(raw);
            NS_TEST_ASSERT_MSG_NE(s, nullptr, raw);
            NS_TEST_ASSERT_MSG_EQ(s->model, expected, raw);
        }
        for (const auto& family : CeragonPortfolio::GetFamilyFallbacks())
        {
            NS_TEST_ASSERT_MSG_EQ(CeragonPortfolio::Resolve(family.model), &family, family.model);
        }
        NS_TEST_ASSERT_MSG_EQ(CeragonPortfolio::Resolve("IP-50ZZZ9")->isFamilyFallback, true, "");
        NS_TEST_ASSERT_MSG_EQ(CeragonPortfolio::Resolve("MH-N999")->family, "MultiHaul TG", "");
        NS_TEST_ASSERT_MSG_EQ(CeragonPortfolio::Resolve("node-A"), nullptr, "non-Ceragon");
        uint32_t verified = 0;
        for (const auto& s : CeragonPortfolio::GetCatalog())
        {
            verified += s.apiVerified ? 1 : 0;
        }
        NS_TEST_ASSERT_MSG_EQ(verified, 1, "only MH-T261 is lab verified");
        std::string why;
        NS_TEST_ASSERT_MSG_EQ(
            CeragonPortfolio::CheckConfigSupport(CeragonPortfolio::Resolve("IP-20C"),
                                                 "beamforming",
                                                 why),
            false,
            "IP-20C has no beamforming");
        NS_TEST_ASSERT_MSG_EQ(
            CeragonPortfolio::CheckConfigSupport(CeragonPortfolio::Resolve("MH-N366"),
                                                 "protection",
                                                 why),
            true,
            "TG supports active-backup protection");
        NS_TEST_ASSERT_MSG_EQ(
            CeragonPortfolio::CheckConfigSupport(CeragonPortfolio::Resolve("EH-8010FX"),
                                                 "multiband",
                                                 why),
            false,
            "EtherHaul has no multiband");
    }
};

// ---------------------------------------------------------------------------
class CeragonAcmTestCase : public TestCase
{
  public:
    CeragonAcmTestCase()
        : TestCase("ACM profile tables, hysteresis and BER model")
    {
    }

  private:
    void DoRun() override
    {
        const auto& qam = CeragonAcm::GetQamTable();
        CeragonAcmController acm;
        acm.Configure(false,
                      CeragonAcm::FindIndex(qam, "QPSK"),
                      CeragonAcm::FindIndex(qam, "qam-4096"));
        NS_TEST_ASSERT_MSG_EQ(qam[acm.Update(45.0)].name, "4096QAM", "clear sky");
        NS_TEST_ASSERT_MSG_EQ(qam[acm.Update(25.0)].name, "128QAM", "immediate downshift");
        NS_TEST_ASSERT_MSG_EQ(qam[acm.Update(28.2)].name, "128QAM", "hysteresis holds");
        NS_TEST_ASSERT_MSG_EQ(qam[acm.Update(28.6)].name, "256QAM", "upshift");
        NS_TEST_ASSERT_MSG_EQ(acm.Update(5.0), -1, "outage below the ACM floor");
        acm.SetRange(CeragonAcm::FindIndex(qam, "256QAM"), CeragonAcm::FindIndex(qam, "4096QAM"));
        NS_TEST_ASSERT_MSG_EQ(acm.Update(25.0), -1, "raised ACM floor -> outage at 25 dB");

        const double r = CeragonAcm::CarrierRateBps(qam.back(), 112.0, false);
        NS_TEST_ASSERT_MSG_EQ_TOL(r / 1e6, 1052.0, 5.0, "112 MHz 4096QAM ~ 1 Gbps");
        const auto& mcs = CeragonAcm::GetMcsTable();
        NS_TEST_ASSERT_MSG_EQ_TOL(CeragonAcm::CarrierRateBps(mcs.back(), 2160.0, true) / 1e6,
                                  3696.0,
                                  1.0,
                                  "802.11ad MCS12 with MAC efficiency");
        NS_TEST_ASSERT_MSG_EQ_TOL(CeragonAcm::BitErrorRate(0.0), 1e-6, 1e-9, "BER at threshold");
        NS_TEST_ASSERT_MSG_LT(CeragonAcm::BitErrorRate(3.0), 1e-10, "BER with margin");
    }
};

// ---------------------------------------------------------------------------
class CeragonPropagationTestCase : public TestCase
{
  public:
    CeragonPropagationTestCase()
        : TestCase("ITU-R P.525, P.676, P.838, P.530 propagation")
    {
    }

  private:
    void DoRun() override
    {
        NS_TEST_ASSERT_MSG_EQ_TOL(CeragonItuPropagation::FreeSpaceLossDb(23.0, 1.0),
                                  119.68,
                                  0.05,
                                  "FSPL 23 GHz 1 km");
        NS_TEST_ASSERT_MSG_EQ_TOL(
            CeragonItuPropagation::GaseousSpecificAttenuationDbPerKm(60.0),
            15.0,
            0.01,
            "60 GHz oxygen absorption peak");
        NS_TEST_ASSERT_MSG_LT(CeragonItuPropagation::GaseousSpecificAttenuationDbPerKm(80.0),
                              0.5,
                              "E-band window");
        const double g80 = CeragonItuPropagation::RainSpecificAttenuationDbPerKm(80.0, 25.0, false);
        NS_TEST_ASSERT_MSG_EQ_TOL(g80, 11.5, 1.0, "P.838 80 GHz, 25 mm/h");
        const double g23 = CeragonItuPropagation::RainSpecificAttenuationDbPerKm(23.0, 25.0, false);
        NS_TEST_ASSERT_MSG_GT(g80, 2.5 * g23, "E-band far more rain sensitive than 23 GHz");
        NS_TEST_ASSERT_MSG_LT(CeragonItuPropagation::RainAttenuationDb(23.0, 20.0, 50.0, false, true),
                              CeragonItuPropagation::RainAttenuationDb(23.0, 20.0, 50.0, false, false),
                              "P.530 path reduction on long hops");
        NS_TEST_ASSERT_MSG_EQ_TOL(CeragonItuPropagation::XpdDb(23.0, 0.0), 40.0, 1e-6, "clear XPD");
        NS_TEST_ASSERT_MSG_LT(CeragonItuPropagation::XpdDb(23.0, 20.0), 30.0, "XPD degrades");
        NS_TEST_ASSERT_MSG_EQ_TOL(CeragonItuPropagation::ParabolicAntennaGainDbi(0.3, 23.0),
                                  34.6,
                                  0.5,
                                  "1 ft dish at 23 GHz");
        NS_TEST_ASSERT_MSG_EQ_TOL(CeragonItuPropagation::NoiseFloorDbm(112.0, 6.0),
                                  -87.5,
                                  0.1,
                                  "kTB + NF");

        Ptr<CeragonWeatherModel> w = CreateObject<CeragonWeatherModel>();
        w->ScheduleRainEvent(Seconds(1), Seconds(2), 80.0);
        double atPeak = 0;
        Simulator::Schedule(Seconds(2), [&atPeak, w]() { atPeak = w->GetRainRate(); });
        Simulator::Stop(Seconds(3));
        Simulator::Run();
        Simulator::Destroy();
        NS_TEST_ASSERT_MSG_EQ_TOL(atPeak, 80.0, 1e-6, "raised-cosine rain peak");
    }
};

// ---------------------------------------------------------------------------
class CeragonLinkCapacityTestCase : public TestCase
{
  public:
    CeragonLinkCapacityTestCase()
        : TestCase("IP-20C XPIC capacity in clear sky and rain")
    {
    }

  private:
    void DoRun() override
    {
        Ptr<CeragonWeatherModel> weather = CreateObject<CeragonWeatherModel>();
        NodeContainer nodes;
        auto devs = MakeHop(nodes, "IP-20C", "IP-20C", 5000.0, CeragonLinkConfig(), weather);
        auto a = Dev(devs, 0);
        double clear = 0;
        std::string mod0;
        std::string mod1;
        bool vertical = false;
        double rain = 0;
        bool upInRain = false;
        Simulator::Schedule(Seconds(0.1), [&]() {
            clear = a->GetAggregateCapacityBps();
            mod0 = a->GetCarrierModulation(0);
            mod1 = a->GetCarrierModulation(1);
            vertical = a->GetCarrier(1).verticalPol;
            weather->SetRainRate(50.0);
        });
        Simulator::Schedule(Seconds(0.2), [&]() {
            rain = a->GetAggregateCapacityBps();
            upInRain = a->IsLinkUp();
        });
        Simulator::Stop(Seconds(0.25));
        Simulator::Run();
        Simulator::Destroy();
        NS_TEST_ASSERT_MSG_EQ(a->GetNCarriers(), 2, "two XPIC carriers");
        NS_TEST_ASSERT_MSG_EQ(vertical, true, "carrier 1 on V polarization");
        NS_TEST_ASSERT_MSG_EQ(mod0, "4096QAM", "clear sky carrier 0");
        NS_TEST_ASSERT_MSG_EQ(mod1, "4096QAM", "clear sky carrier 1");
        NS_TEST_ASSERT_MSG_EQ_TOL(clear / 1e9, 2.0, 1e-6, "capped at IP-20C 2 Gbps");
        NS_TEST_ASSERT_MSG_LT(rain, 1.5e9, "ACM downshift in 50 mm/h rain");
        NS_TEST_ASSERT_MSG_EQ(upInRain, true, "hitless ACM keeps the link up");
    }
};

// ---------------------------------------------------------------------------
class CeragonTrafficTestCase : public TestCase
{
  public:
    CeragonTrafficTestCase()
        : TestCase("End-to-end UDP over EH-8010FX and QoS queue disc")
    {
    }

  private:
    void DoRun() override
    {
        NodeContainer nodes;
        auto devs = MakeHop(nodes, "EH-8010FX", "EH-8010FX", 1000.0);
        InternetStackHelper internet;
        internet.Install(nodes);
        CeragonHelper helper;
        QueueDiscContainer q = helper.InstallQos(devs);
        Ipv4AddressHelper addr("10.1.1.0", "255.255.255.252");
        Ipv4InterfaceContainer ifs = addr.Assign(devs);

        PacketSinkHelper sink("ns3::UdpSocketFactory",
                              InetSocketAddress(Ipv4Address::GetAny(), 9000));
        auto sinkApp = sink.Install(nodes.Get(1));
        OnOffHelper onoff("ns3::UdpSocketFactory", InetSocketAddress(ifs.GetAddress(1), 9000));
        onoff.SetConstantRate(DataRate("2Gbps"), 1400);
        onoff.SetAttribute("Tos", UintegerValue(46 << 2));
        auto app = onoff.Install(nodes.Get(0));
        app.Start(Seconds(0.1));
        app.Stop(Seconds(0.6));
        Simulator::Stop(Seconds(0.7));
        Simulator::Run();
        const uint64_t rx = DynamicCast<PacketSink>(sinkApp.Get(0))->GetTotalRx();
        auto qd = DynamicCast<CeragonQosQueueDisc>(q.Get(0));
        const uint64_t efDequeued = qd->GetDequeuedPackets(7);
        Simulator::Destroy();
        const double mbps = rx * 8.0 / 0.5 / 1e6;
        NS_TEST_ASSERT_MSG_EQ_TOL(mbps, 2000.0, 60.0, "2 Gbps delivered over a 10 Gbps E-band hop");
        NS_TEST_ASSERT_MSG_GT(efDequeued, 1000, "EF traffic classified into CoS 7");
    }
};

// ---------------------------------------------------------------------------
class CeragonMultibandTestCase : public TestCase
{
  public:
    CeragonMultibandTestCase()
        : TestCase("IP-50EX Multi-Band: E-band fades, MW anchor keeps the link up")
    {
    }

  private:
    void DoRun() override
    {
        Ptr<CeragonWeatherModel> weather = CreateObject<CeragonWeatherModel>();
        NodeContainer nodes;
        auto devs = MakeHop(nodes, "IP-50EX", "IP-50EX", 3000.0, CeragonLinkConfig(), weather);
        auto a = Dev(devs, 0);
        double clear = 0;
        double storm = 0;
        bool eUp = true;
        bool mwUp = false;
        bool linkUp = false;
        Simulator::Schedule(Seconds(0.1), [&]() {
            clear = a->GetAggregateCapacityBps();
            weather->SetRainRate(120.0);
        });
        Simulator::Schedule(Seconds(0.2), [&]() {
            storm = a->GetAggregateCapacityBps();
            eUp = a->GetCarrier(0).up;
            mwUp = a->GetCarrier(1).up;
            linkUp = a->IsLinkUp();
        });
        Simulator::Stop(Seconds(0.25));
        Simulator::Run();
        Simulator::Destroy();
        NS_TEST_ASSERT_MSG_EQ(a->GetNCarriers(), 2, "E-band + MW carriers");
        NS_TEST_ASSERT_MSG_GT(clear, 10e9, "multi-gigabit in clear sky");
        NS_TEST_ASSERT_MSG_EQ(eUp, false, "E-band carrier lost in 120 mm/h");
        NS_TEST_ASSERT_MSG_EQ(mwUp, true, "MW carrier survives");
        NS_TEST_ASSERT_MSG_EQ(linkUp, true, "link stays up (hitless multiband)");
        NS_TEST_ASSERT_MSG_GT(storm, 50e6, "residual MW capacity");
    }
};

// ---------------------------------------------------------------------------
class CeragonProtectionTestCase : public TestCase
{
  public:
    CeragonProtectionTestCase()
        : TestCase("1+1 HSB switchover vs unprotected radio failure")
    {
    }

  private:
    void DoRun() override
    {
        CeragonLinkConfig cfg;
        cfg.protection = CeragonProtectionMode::HSB_1PLUS1;
        NodeContainer n1;
        auto prot = MakeHop(n1, "IP-20C", "IP-20C", 5000.0, cfg);
        NodeContainer n2;
        auto unprot = MakeHop(n2, "IP-20C", "IP-20C", 5000.0);
        auto p = Dev(prot, 0);
        auto u = Dev(unprot, 0);
        bool duringSwitch = true;
        bool afterSwitch = false;
        bool unprotUp = true;
        Simulator::Schedule(Seconds(0.5), [&]() {
            p->FailRadioUnit(0);
            u->FailRadioUnit(0);
        });
        Simulator::Schedule(Seconds(0.52), [&]() { duringSwitch = p->IsLinkUp(); });
        Simulator::Schedule(Seconds(0.65), [&]() {
            afterSwitch = p->IsLinkUp();
            unprotUp = u->IsLinkUp();
        });
        Simulator::Stop(Seconds(0.7));
        Simulator::Run();
        Simulator::Destroy();
        NS_TEST_ASSERT_MSG_EQ(duringSwitch, false, "traffic hit during the 50 ms switchover");
        NS_TEST_ASSERT_MSG_EQ(afterSwitch, true, "protection radio carries the link");
        NS_TEST_ASSERT_MSG_EQ(p->GetActiveRadioUnit(), 1, "unit 1 active");
        NS_TEST_ASSERT_MSG_EQ(p->GetProtectionSwitchCount(), 1, "one switchover");
        NS_TEST_ASSERT_MSG_EQ(unprotUp, false, "unprotected link is down");
    }
};

// ---------------------------------------------------------------------------
class CeragonBeamformingTestCase : public TestCase
{
  public:
    CeragonBeamformingTestCase()
        : TestCase("MultiHaul TG beamforming: pole sway, beam tracking, topology scan")
    {
    }

  private:
    void DoRun() override
    {
        NodeContainer nodes;
        auto devs = MakeHop(nodes, "MH-N366", "MH-T261", 200.0);
        auto dn = Dev(devs, 0);
        double base = 0;
        double swayed = 0;
        double tracked = 0;
        bool bigSwayUp = true;
        double scanned = 0;
        Simulator::Schedule(Seconds(0.5), [&]() { base = dn->GetAggregateCapacityBps(); });
        Simulator::Schedule(Seconds(0.55), [&]() {
            dn->ApplyPoleSway(2.0);
            swayed = dn->GetAggregateCapacityBps();
        });
        Simulator::Schedule(Seconds(0.75), [&]() { tracked = dn->GetAggregateCapacityBps(); });
        Simulator::Schedule(Seconds(0.8), [&]() {
            dn->ApplyPoleSway(20.0);
            bigSwayUp = dn->IsLinkUp();
            dn->StartTopologyScan();
        });
        Simulator::Schedule(Seconds(1.5), [&]() { scanned = dn->GetAggregateCapacityBps(); });
        Simulator::Stop(Seconds(1.6));
        Simulator::Run();
        Simulator::Destroy();
        NS_TEST_ASSERT_MSG_EQ(dn->GetUseMcsTable(), true, "802.11ad MCS table");
        NS_TEST_ASSERT_MSG_GT(base, 500e6, "MCS operation at 200 m");
        NS_TEST_ASSERT_MSG_LT(swayed, base, "pole sway degrades the beam");
        NS_TEST_ASSERT_MSG_EQ_TOL(tracked, base, base * 0.25, "beam tracking recovers");
        NS_TEST_ASSERT_MSG_EQ(bigSwayUp, false, "20 deg misalignment breaks the link");
        NS_TEST_ASSERT_MSG_GT(scanned, 0.5 * base, "topology scan re-acquires the beam");
    }
};

// ---------------------------------------------------------------------------
class CeragonTsnGateTestCase : public TestCase
{
  public:
    CeragonTsnGateTestCase()
        : TestCase("IEEE 802.1Qbv gate control list and DSCP classification")
    {
    }

  private:
    void DoRun() override
    {
        Ptr<CeragonQosQueueDisc> q = CreateObject<CeragonQosQueueDisc>();
        q->AddGateControlEntry(MicroSeconds(200), 0x80);
        q->AddGateControlEntry(MicroSeconds(800), 0x7F);
        uint8_t g1 = 0;
        uint8_t g2 = 0;
        uint8_t g3 = 0;
        Simulator::Schedule(MicroSeconds(100), [&]() { g1 = q->GetGateStates(); });
        Simulator::Schedule(MicroSeconds(500), [&]() { g2 = q->GetGateStates(); });
        Simulator::Schedule(MicroSeconds(1150), [&]() { g3 = q->GetGateStates(); });
        Simulator::Stop(MilliSeconds(2));
        Simulator::Run();
        Simulator::Destroy();
        NS_TEST_ASSERT_MSG_EQ(q->GetGateCycleTime(), MicroSeconds(1000), "cycle");
        NS_TEST_ASSERT_MSG_EQ(+g1, 0x80, "express window");
        NS_TEST_ASSERT_MSG_EQ(+g2, 0x7F, "best-effort window");
        NS_TEST_ASSERT_MSG_EQ(+g3, 0x80, "next cycle");
        NS_TEST_ASSERT_MSG_EQ(+q->GetDscpQueue(46), 7, "EF -> CoS 7");
        NS_TEST_ASSERT_MSG_EQ(+q->GetDscpQueue(34), 4, "AF41 -> CoS 4");
        NS_TEST_ASSERT_MSG_EQ(+q->GetDscpQueue(0), 0, "BE -> CoS 0");
    }
};

// ---------------------------------------------------------------------------
class CeragonEnergySyncTestCase : public TestCase
{
  public:
    CeragonEnergySyncTestCase()
        : TestCase("Green carrier sleep, ATPC and PTP time error with holdover")
    {
    }

  private:
    void DoRun() override
    {
        CeragonLinkConfig green;
        green.carrierSleep = true;
        green.atpc = true;
        green.atpcTargetRslDbm = -50.0;
        green.sync = CeragonSyncMode::PTP_BOUNDARY_CLOCK;
        NodeContainer n1;
        auto g = MakeHop(n1, "IP-20C", "IP-20C", 5000.0, green);
        NodeContainer n2;
        auto r = MakeHop(n2, "IP-20C", "IP-20C", 5000.0);
        auto gd = Dev(g, 0);
        auto rd = Dev(r, 0);
        double gp = 0;
        double rp = 0;
        bool sleeping = false;
        double txp = 0;
        double teLocked = 0;
        Simulator::Schedule(Seconds(0.5), [&]() {
            gp = gd->GetPowerConsumptionW();
            rp = rd->GetPowerConsumptionW();
            sleeping = gd->GetCarrier(1).sleeping;
            txp = gd->GetCarrier(0).txPowerDbm;
            teLocked = gd->GetTimeErrorNs();
            gd->FailRadioUnit(0); // unprotected -> holdover
        });
        Simulator::Stop(Seconds(2.5));
        Simulator::Run();
        const double teHoldover = gd->GetTimeErrorNs();
        Simulator::Destroy();
        NS_TEST_ASSERT_MSG_EQ(sleeping, true, "secondary carrier sleeps at zero load");
        NS_TEST_ASSERT_MSG_LT(gp, rp, "green mode saves power");
        NS_TEST_ASSERT_MSG_LT(txp, 20.0, "ATPC reduced the transmit power");
        NS_TEST_ASSERT_MSG_EQ_TOL(teLocked, 20.0, 30.0, "class-B boundary clock cTE");
        NS_TEST_ASSERT_MSG_GT(teHoldover, teLocked + 50.0, "holdover drift while link down");
    }
};

// ---------------------------------------------------------------------------
class CeragonTwinHelperTestCase : public TestCase
{
  public:
    CeragonTwinHelperTestCase()
        : TestCase("Topology-file twin: build, flows, rain event, report")
    {
    }

  private:
    void DoRun() override
    {
        const std::string topo = R"(
# mixed-portfolio backhaul: CeraOS MW trunk + fibre + MultiHaul TG access
node core   IP-50FX   0    0
node hub    IP-50FX   3000 0
node dn     MH-N366   3000 10
node cn     MH-T261   3000 210
node site   host      0    -50
wire site core rate=10Gbps
link core hub distance=3000
wire hub dn rate=10Gbps
link dn cn distance=200
flow urllc site cn 50Mbps dscp=46 start=0.5
flow embb  site cn 600Mbps dscp=0 start=0.5
rain 1.0 1.0 60
event 1.2 core hub tx-power 10
)";
        CeragonTwinHelper twin;
        NS_TEST_ASSERT_MSG_EQ(twin.LoadTopologyString(topo), true, "parse");
        twin.EnableTelemetry(MilliSeconds(100), "");
        twin.Build();
        twin.Run(Seconds(2.5));
        const std::string json = twin.GetReportJson();
        NS_TEST_ASSERT_MSG_EQ(twin.GetErrors().empty(), true, "no errors");
        NS_TEST_ASSERT_MSG_NE(json.find("\"name\":\"urllc\""), std::string::npos, "flow report");
        NS_TEST_ASSERT_MSG_NE(json.find("tx-power"), std::string::npos, "control timeline");
        NS_TEST_ASSERT_MSG_EQ(static_cast<bool>(twin.GetDevice("dn", "cn")), true, "radio lookup");
        Simulator::Destroy();

        const double rate = CeragonOranXhaul::EcpriBitRate(100, 1, 4, "bfp-9bit");
        NS_TEST_ASSERT_MSG_EQ(CeragonOranXhaul::NumPrb(100, 1), 273, "273 PRB");
        NS_TEST_ASSERT_MSG_EQ_TOL(rate / 1e9, 7.1, 0.4, "Split 7.2x 100 MHz 4T4R BFP9");
    }
};

// ---------------------------------------------------------------------------
class CeragonWireTestCase : public TestCase
{
  public:
    CeragonWireTestCase()
        : TestCase("Wires: fibre delay, a rate per direction, loss, queue and their report")
    {
    }

  private:
    void DoRun() override
    {
        CeragonTwinHelper twin;
        const std::string r = RunScenario(twin, R"(
node a host 0 0
node b host 80000 0
node c host 0 10
node d host 100 10
node e host 0 20
node f host 100 20
node g host 0 30
node h host 100 30
wire a b rate=1Gbps delay=392us medium=fibre
wire c d rate=1000Mbps rateback=100Mbps medium=copper
wire e f rate=1Gbps loss=1
wire g h rate=100Mbps delay=1ms queue=200p queueback=50p
flow fibre a b 100Mbps start=0.1 stop=0.5
flow down  c d 1500Mbps start=0.1 stop=0.5
flow up    d c 300Mbps start=0.1 stop=0.5
flow lossy e f 900Mbps start=0.1 stop=0.5
flow full  g h 150Mbps start=0.1 stop=0.5
flow less  h g 150Mbps start=0.1 stop=0.5
)",
                                          0.6);
        NS_TEST_ASSERT_MSG_EQ(twin.GetErrors().empty(), true, "no errors");

        // 1400 bytes of data are 1430 on the line (UDP, IPv4, PPP)
        const double fibre = 80 * 4.9e-3 + 1430 * 8 / 1e9 * 1e3;
        for (const char* key : {"mean_delay_ms", "p99_delay_ms", "max_delay_ms"})
        {
            NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, "\"name\":\"fibre\"", key),
                                      fibre,
                                      1e-4,
                                      "80 km of fibre plus serialisation: " << key);
        }
        NS_TEST_ASSERT_MSG_EQ(Has(r, "\"link\":\"a->b\",\"medium\":\"fibre\""), true, "medium");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, "\"link\":\"a->b\"", "carried_mbps"),
                                  100.0 * 1430 / 1400,
                                  0.5,
                                  "carried load, headers included");

        const std::string there = "\"link\":\"c->d\"";
        const std::string back = "\"link\":\"d->c\"";
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, there, "rate_mbps"), 1000.0, 1e-6, "rate");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, there, "carried_mbps"), 1000.0, 2.0, "limited by rate");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, back, "rate_mbps"), 100.0, 1e-6, "rateback");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, back, "carried_mbps"), 100.0, 0.5, "and by rateback");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, back, "utilisation_pct"), 100.0, 0.5, "full");

        const std::string lossy = "\"name\":\"lossy\"";
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, lossy, "loss_pct"), 1.0, 0.25, "1 % of 32000 packets");
        NS_TEST_ASSERT_MSG_EQ(Value(r, "\"link\":\"e->f\"", "lost"),
                              Value(r, lossy, "tx_packets") - Value(r, lossy, "rx_packets"),
                              "lost on the line");
        NS_TEST_ASSERT_MSG_EQ(Value(r, "\"link\":\"e->f\"", "drops"), 0, "not in the queue");

        // A packet that gets the last place waits for 200 others, then is sent itself
        const std::string full = "\"name\":\"full\"";
        const double packet = 1430 * 8 / 100e6 * 1e3;
        const double waiting = 1.0 + 201 * packet;
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, full, "max_delay_ms"), waiting, packet, "full queue");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, full, "p99_delay_ms"), waiting, packet, "full queue");
        NS_TEST_ASSERT_MSG_EQ(Value(r, "\"link\":\"g->h\"", "drops"),
                              Value(r, full, "tx_packets") - Value(r, full, "rx_packets"),
                              "what the queue had no room for");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, "\"name\":\"less\"", "max_delay_ms"),
                                  1.0 + 51 * packet,
                                  packet,
                                  "the smaller queue of the way back");
        CeragonTwinHelper wrong;
        NS_TEST_ASSERT_MSG_EQ(wrong.LoadTopologyString("wire a b queueback=50p\n"), false, "alone");
        NS_TEST_ASSERT_MSG_EQ(FirstError(wrong), "line 1: queueback= needs queue=", "why");
    }
};

// ---------------------------------------------------------------------------
class CeragonSpacingTestCase : public TestCase
{
  public:
    CeragonSpacingTestCase()
        : TestCase("flow: packets at random moments meet the same queue, whatever their flow")
    {
    }

  private:
    void DoRun() override
    {
        // a to b: 120 Mbps and their headers on 100, so that every flow loses the same share.
        // c to d: half full, where a packet waits half as long on average as one is sent (M/D/1).
        CeragonTwinHelper twin;
        const std::string r = RunScenario(twin,
                                          R"(
node a host 0 0
node b host 1000 0
node c host 0 500
node d host 1000 500
wire a b rate=100Mbps delay=100us queue=100p
wire c d rate=100Mbps delay=100us queue=100p
flow large a b 108Mbps start=0.1 stop=2.1 spacing=random
flow small a b 12Mbps  start=0.1 stop=2.1 spacing=random
flow half  c d 48.951Mbps start=0.1 stop=2.1 spacing=random
)",
                                          2.3);
        const double lost = 100.0 * (1.0 - 100.0 / (120.0 * 1430 / 1400));
        const std::string large = "\"name\":\"large\"";
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, large, "tx_packets"), 108e6 * 2 / 11200, 500, "its rate");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, large, "loss_pct"), lost, 2.0, "18.4 % of the large");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, "\"name\":\"small\"", "loss_pct"), lost, 4.0, "and small");
        const double packet = 1430 * 8 / 100e6 * 1e3;
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(r, "\"name\":\"half\"", "mean_delay_ms"),
                                  0.1 + packet + 0.5 * packet,
                                  0.1 * packet,
                                  "the line, its own sending time, and half of one in the queue");
        NS_TEST_ASSERT_MSG_EQ(Value(r, "\"name\":\"half\"", "loss_pct"), 0, "and no loss");

        CeragonTwinHelper wrong;
        NS_TEST_ASSERT_MSG_EQ(wrong.LoadTopologyString("flow f a b 1Mbps spacing=odd\n"),
                              false,
                              "another word is refused");
        NS_TEST_ASSERT_MSG_EQ(FirstError(wrong),
                              "line 1: flow f: spacing must be even or random, not odd",
                              "with its line");
    }
};

// ---------------------------------------------------------------------------
class CeragonRadioQueueTestCase : public TestCase
{
  public:
    CeragonRadioQueueTestCase()
        : TestCase("link: queue= is the room in front of the air, and an unknown product is said")
    {
    }

  private:
    void DoRun() override
    {
        // 150 Mbps on radios that carry 100: a packet waits for a full queue of its class
        CeragonTwinHelper twin;
        const std::string r = RunScenario(twin, R"(
radio-model r band=MW capacity=100 latency=0
node a host 0 0
node b host 1000 0
node c host 0 500
node d host 1000 500
link a b model=r fading=0 queue=50p queueback=100kB
link c d model=r fading=0
flow packets a b 150Mbps start=0.1 stop=0.5
flow bytes   b a 150Mbps start=0.1 stop=0.5
flow large   c d 150Mbps start=0.1 stop=0.5
)",
                                          0.8);
        NS_TEST_ASSERT_MSG_EQ(twin.GetErrors().empty(), true, "no errors");
        // 1428 bytes and the radio's own header; four more wait in the device, and one is sent
        const double packet = 1440 * 8 / 100e6 * 1e3;
        auto longest = [&r](const std::string& flow) {
            return Value(r, "\"name\":\"" + flow + "\"", "max_delay_ms");
        };
        NS_TEST_ASSERT_MSG_EQ_TOL(longest("packets"), 55 * packet, 2 * packet, "50 packets");
        NS_TEST_ASSERT_MSG_EQ_TOL(longest("bytes"), 75 * packet, 2 * packet, "100 kB are 70");
        NS_TEST_ASSERT_MSG_GT(longest("large"), 150 * packet, "1000 packets when nothing is said");

        for (const std::string options : {"queue=many", "queueback=50p", "queue=50p qos=0"})
        {
            CeragonTwinHelper wrong;
            NS_TEST_ASSERT_MSG_EQ(wrong.LoadTopologyString("link a b " + options + "\n"),
                                  false,
                                  options);
            NS_TEST_ASSERT_MSG_EQ(FirstError(wrong).find("line 1: "), 0, options);
        }

        // Such a scenario ran before and still does, and now it says what it is
        CeragonTwinHelper unknown;
        const std::string hop = "node a host 0 0\nnode b host 500 0\nlink a b model=TG-T265\n";
        const std::string u = RunScenario(unknown, hop, 0.1);
        NS_TEST_ASSERT_MSG_EQ(unknown.GetErrors().size(), 1, "said once, for both ends");
        NS_TEST_ASSERT_MSG_EQ(FirstError(unknown),
                              "line 3: link a b: no product and no radio-model is called "
                              "'TG-T265', simulated as a plain 23 GHz radio",
                              "which link, and what it was taken for");
        NS_TEST_ASSERT_MSG_GT(Value(u, "\"link\":\"a->b\"", "max_capacity_mbps"), 100, "it runs");
    }
};

// ---------------------------------------------------------------------------
class CeragonPercentileTestCase : public TestCase
{
  public:
    CeragonPercentileTestCase()
        : TestCase("p99_delay_ms: the delay 99 % of the packets do not exceed")
    {
    }

  private:
    void DoRun() override
    {
        // A radio link fails at 1 s, and what comes after takes a way that is 5 ms longer: 5 % of
        // the packets of one flow, half a percent of the other's. (The flows go to an address on
        // the last wire, so that they reach b over either way.)
        CeragonTwinHelper twin;
        const std::string r = RunScenario(twin, R"(
node a host 0 0
node n host 100 0
node b host 2100 0
node m host 100 100
node o host 2100 100
wire o b rate=1Gbps delay=10us
wire m o rate=1Gbps delay=10us
wire n m rate=1Gbps delay=5ms
wire a n rate=1Gbps delay=100us
link n b model=IP-20C
flow many a b 50Mbps start=0.1 stop=1.07
flow few  a b 50Mbps start=0.1 stop=1.0245
event 1.0 n b fail-unit 0
)",
                                          1.2);
        NS_TEST_ASSERT_MSG_EQ(twin.GetErrors().empty(), true, "no errors");
        auto p99 = [&r](const std::string& flow) {
            return Value(r, "\"name\":\"" + flow + "\"", "p99_delay_ms");
        };
        NS_TEST_ASSERT_MSG_EQ_TOL(p99("many"), 5.15, 0.05, "more than 1 % were slow");
        NS_TEST_ASSERT_MSG_LT(p99("few"), 0.3, "less than 1 % were slow");
        NS_TEST_ASSERT_MSG_GT(Value(r, "\"name\":\"few\"", "max_delay_ms"), 5.0, "some were");
    }
};

// ---------------------------------------------------------------------------
class CeragonRadioModelTestCase : public TestCase
{
  public:
    CeragonRadioModelTestCase()
        : TestCase("radio-model: the physics of the portfolio radios, no limit of a product")
    {
    }

  private:
    void DoRun() override
    {
        // One product per ACM table, duplex and band, and the same radio by its parameters
        // (the antenna of the last one has the 25 dBi of the product's array)
        CeragonTwinHelper twin;
        twin.LoadTopologyString(R"(
radio-model mw band=MW freq=23000 bw=112 carriers=2 maxmod=4096QAM minmod=QPSK txpower=24 antenna=0.3 nf=6 latency=40 capacity=2000
radio-model e  band=E freq=73500 bw=2000 carriers=1 maxmod=64QAM minmod=BPSK txpower=17 antenna=0.3 nf=8 latency=15 capacity=10000
radio-model v  band=V freq=60480 bw=2160 carriers=1 maxmod=MCS12 minmod=MCS1 txpower=15 antenna=0.0378336 nf=9 latency=150 capacity=1000 duplex=tdd
node a1 host 0 0
node b1 host 5000 0
node a2 host 0 0
node b2 host 2000 0
node a3 host 0 0
node b3 host 250 0
link a1 b1 model=IP-20C    fading=0
link a1 b1 model=mw        fading=0 xpic=1
link a2 b2 model=EH-8010FX fading=0
link a2 b2 model=e         fading=0
link a3 b3 model=MH-T261   fading=0
link a3 b3 model=v         fading=0
rain 0.1 1.0 100
)");
        twin.Build();
        uint32_t differences = 0;
        std::set<std::string> seen;
        for (int i = 0; i < 120; ++i)
        {
            Simulator::Schedule(MilliSeconds(5 + 10 * i), [&]() {
                for (const std::string n : {"1", "2", "3"})
                {
                    auto product = twin.GetDevice("a" + n, "b" + n);
                    auto generic = twin.GetDevice("a" + n, "b" + n + ":2");
                    differences +=
                        product->GetAggregateCapacityBps() != generic->GetAggregateCapacityBps() ||
                        product->GetNCarriers() != generic->GetNCarriers() ||
                        product->GetRadioLatency() != generic->GetRadioLatency();
                    for (uint32_t c = 0; c < product->GetNCarriers(); ++c)
                    {
                        differences +=
                            product->GetCarrierModulation(c) != generic->GetCarrierModulation(c);
                        seen.insert(n + product->GetCarrierModulation(c));
                    }
                }
            });
        }
        twin.Run(Seconds(1.25));
        NS_TEST_ASSERT_MSG_EQ(twin.GetErrors().empty(), true, "no errors");
        Simulator::Destroy();
        NS_TEST_ASSERT_MSG_EQ(differences, 0, "same capacity and modulation through the storm");
        NS_TEST_ASSERT_MSG_GT(seen.size(), 15, "the storm moved the modulation");

        // The name of a product means the product, unless a radio-model line defines it
        const std::string hop = "node a site 0 0\nnode b site 1000 0\n"
                                "link a b model=IP-20C carriers=4 distance=1000\n"
                                "link a b model=IP-20C maxmod=64QAM carriers=1\n";
        CeragonTwinHelper ours;
        RunScenario(ours, hop, 0.1);
        auto product = ours.GetDevice("a", "b");
        NS_TEST_ASSERT_MSG_EQ(product->GetNCarriers(), 2, "an IP-20C has two carriers");
        NS_TEST_ASSERT_MSG_EQ_TOL(product->GetAggregateCapacityBps() / 1e9, 2.0, 1e-6, "2 Gbps");
        const std::string line = "radio-model IP-20C band=MW bw=112 maxmod=4096QAM antenna=0.9\n";
        CeragonTwinHelper other;
        const std::string r = RunScenario(other, line + hop, 0.1);
        auto generic = other.GetDevice("a", "b");
        NS_TEST_ASSERT_MSG_EQ(generic->GetSpec(), nullptr, "not our product");
        NS_TEST_ASSERT_MSG_EQ(generic->GetNCarriers(), 4, "the link line says four");
        NS_TEST_ASSERT_MSG_GT(generic->GetAggregateCapacityBps() / 1e9, 4.0, "no 2 Gbps limit");
        NS_TEST_ASSERT_MSG_EQ(other.GetDevice("a", "b:2")->GetCarrierModulation(0),
                              "64QAM",
                              "an option of the link line wins over the radio-model line");
        NS_TEST_ASSERT_MSG_EQ(Has(r,
                                  "\"assumed\":[\"capacity\",\"carriers\",\"duplex\",\"freq\","
                                  "\"latency\",\"minmod\",\"nf\",\"txpower\"]"),
                              true,
                              "the report says what the line left out");

        CeragonTwinHelper wrong;
        NS_TEST_ASSERT_MSG_EQ(wrong.LoadTopologyString("radio-model x band=MW\n"
                                                       "radio-model y band=MW freq=18GHz\n"),
                              false,
                              "a unit in a number is refused");
        NS_TEST_ASSERT_MSG_EQ(FirstError(wrong).find("line 2: "), 0, "with its line");
    }
};

// ---------------------------------------------------------------------------
class CeragonRouteTestCase : public TestCase
{
  public:
    CeragonRouteTestCase()
        : TestCase("route: pinned paths, parallel links, failures and wrong routes")
    {
    }

  private:
    void DoRun() override
    {
        const std::string topo = R"(
node a host 0 0
node n host 1000 0
node s host 500 -500
node t host 900 -500
node b host 2000 0
wire a n rate=1Gbps delay=100us
wire n b rate=1Gbps delay=100us
wire b n rate=1Gbps delay=700us name=old
wire a s rate=1Gbps delay=100us
wire s t rate=1Gbps delay=100us
wire t b rate=1Gbps delay=100us
flow north a b 100Mbps start=0.1 stop=0.5
flow south a b 110Mbps start=0.1 stop=0.5
flow slow  a b 120Mbps start=0.1 stop=0.5
flow free  a b 130Mbps start=0.1 stop=0.5
flow lost  a b 140Mbps start=0.1 stop=0.5
route north a n b
route south a s t b
route slow  a n b:old
route lost  a n t b
route nobody a n b
)";
        CeragonTwinHelper twin;
        const std::string r = RunScenario(twin, topo, 0.6);
        auto mean = [&r](const std::string& flow) {
            return Value(r, "\"name\":\"" + flow + "\"", "mean_delay_ms");
        };
        auto carried = [&r](const std::string& link) {
            return Value(r, "\"link\":\"" + link + "\"", "carried_mbps") * 1400 / 1430;
        };
        NS_TEST_ASSERT_MSG_EQ_TOL(mean("north"), 0.2, 0.06, "two hops of 100 us");
        NS_TEST_ASSERT_MSG_EQ_TOL(mean("south"), 0.3, 0.06, "three hops of 100 us");
        NS_TEST_ASSERT_MSG_EQ_TOL(mean("slow"), 0.8, 0.06, "the second link from n to b");
        NS_TEST_ASSERT_MSG_EQ(Has(r, "\"path\":[\"a\",\"n\",\"b\"]"), true, "path of north");
        NS_TEST_ASSERT_MSG_EQ(Has(r, "\"path\":[\"a\",\"s\",\"t\",\"b\"]"), true, "of south");
        NS_TEST_ASSERT_MSG_EQ(Has(r, "\"path\":[\"a\",\"n\",\"b:2\"]"), true, "of slow");
        NS_TEST_ASSERT_MSG_EQ_TOL(carried("a->n"), 100 + 120 + 130, 1.0, "north, slow and free");
        NS_TEST_ASSERT_MSG_EQ_TOL(carried("n->b"), 100 + 130, 1.0, "north and free");
        NS_TEST_ASSERT_MSG_EQ_TOL(carried("n->b:2"), 120, 1.0, "slow alone");
        NS_TEST_ASSERT_MSG_EQ_TOL(carried("s->t"), 110, 1.0, "south alone");
        NS_TEST_ASSERT_MSG_EQ(carried("b->n:2"), 0, "nothing comes back");

        // A route with a step that has no link: said with its line, and the flow does not run
        const std::string before = topo.substr(0, topo.find("route lost"));
        const auto line = std::count(before.begin(), before.end(), '\n') + 1;
        const auto errors = twin.GetErrors();
        NS_TEST_ASSERT_MSG_EQ(errors.size(), 2, "two wrong routes");
        NS_TEST_ASSERT_MSG_EQ(errors[0],
                              "line " + std::to_string(line) + ": route lost: no link from n to t",
                              "the step without a link");
        NS_TEST_ASSERT_MSG_EQ(errors[1],
                              "line " + std::to_string(line + 1) + ": route: no flow nobody",
                              "a route for no flow");
        NS_TEST_ASSERT_MSG_EQ(Has(r, "\"name\":\"lost\""), false, "not simulated on another path");

        // A radio beside a fibre: the radio is "b", the fibre "b:2", whatever their order.
        // The radio fails for a while: the flow pinned to it does not move to the fibre.
        CeragonTwinHelper ring;
        const std::string f = RunScenario(ring, R"(
node a host 0 0
node b host 2000 0
node c host 2010 0
wire b c
wire a b rate=1Gbps delay=500us
link a b model=IP-20C
flow pinned a c 50Mbps start=0.1 stop=0.9
flow fibre  a c 50Mbps start=0.1 stop=0.9
route pinned a b c
route fibre a b:2 c
event 0.3 a b fail-unit 0
event 0.5 a b restore-unit 0
)",
                                          1.0);
        const std::string pinned = "\"name\":\"pinned\"";
        NS_TEST_ASSERT_MSG_EQ(ring.GetErrors().empty(), true, "no errors");
        NS_TEST_ASSERT_MSG_EQ_TOL(Value(f, pinned, "loss_pct"), 25.0, 1.0, "0.2 of 0.8 s");
        NS_TEST_ASSERT_MSG_EQ(Has(f,
                                  "\"path_changes\":[{\"t\":0.3200,\"path\":[]},{\"t\":0.5200,"
                                  "\"path\":[\"a\",\"b\",\"c\"]}]"),
                              true,
                              "no way while the radio is down, then the same one again");
        NS_TEST_ASSERT_MSG_EQ(Value(f, "\"name\":\"fibre\"", "loss_pct"), 0, "not touched");
        NS_TEST_ASSERT_MSG_EQ(Value(f, "\"link\":\"a->b:2\"", "rate_mbps"), 1000, "the fibre");
    }
};

// ---------------------------------------------------------------------------
class CeragonTestSuite : public TestSuite
{
  public:
    CeragonTestSuite()
        : TestSuite("ceragon", Type::UNIT)
    {
        AddTestCase(new CeragonPortfolioTestCase, Duration::QUICK);
        AddTestCase(new CeragonAcmTestCase, Duration::QUICK);
        AddTestCase(new CeragonPropagationTestCase, Duration::QUICK);
        AddTestCase(new CeragonLinkCapacityTestCase, Duration::QUICK);
        AddTestCase(new CeragonTrafficTestCase, Duration::QUICK);
        AddTestCase(new CeragonMultibandTestCase, Duration::QUICK);
        AddTestCase(new CeragonProtectionTestCase, Duration::QUICK);
        AddTestCase(new CeragonBeamformingTestCase, Duration::QUICK);
        AddTestCase(new CeragonTsnGateTestCase, Duration::QUICK);
        AddTestCase(new CeragonEnergySyncTestCase, Duration::QUICK);
        AddTestCase(new CeragonTwinHelperTestCase, Duration::QUICK);
        AddTestCase(new CeragonWireTestCase, Duration::QUICK);
        AddTestCase(new CeragonSpacingTestCase, Duration::QUICK);
        AddTestCase(new CeragonRadioQueueTestCase, Duration::QUICK);
        AddTestCase(new CeragonPercentileTestCase, Duration::QUICK);
        AddTestCase(new CeragonRadioModelTestCase, Duration::QUICK);
        AddTestCase(new CeragonRouteTestCase, Duration::QUICK);
    }
};

static CeragonTestSuite g_ceragonTestSuite;
