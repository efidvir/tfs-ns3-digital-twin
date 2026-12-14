/*
 * Copyright (c) 2026 Ceragon Networks Ltd.
 *
 * SPDX-License-Identifier: GPL-2.0-only
 */
#ifndef CERAGON_HELPER_H
#define CERAGON_HELPER_H

#include "ns3/ceragon-propagation.h"
#include "ns3/ceragon-radio-net-device.h"
#include "ns3/net-device-container.h"
#include "ns3/node-container.h"
#include "ns3/object-factory.h"
#include "ns3/queue-disc-container.h"

#include <optional>
#include <string>

namespace ns3
{

/**
 * @ingroup ceragon
 * A radio that is not in the portfolio, of any vendor, described by its
 * parameters. Propagation, ACM, queues and link options are those of the
 * portfolio radios; no limit of a product applies. The defaults are plain
 * microwave values, not the figures of any equipment.
 */
struct CeragonRadioModel
{
    std::string name;
    double frequencyMhz{18000.0};         //!< centre frequency of carrier 0
    double bandwidthMhz{56.0};            //!< channel bandwidth
    uint32_t carriers{1};                 //!< on adjacent channels (with XPIC: H/V pairs)
    std::string maxModulation{"1024QAM"}; //!< ACM ceiling: BPSK..4096QAM, or MCS1..MCS12 (802.11ad)
    std::string minModulation{"QPSK"};    //!< ACM floor, from the same table
    double txPowerDbm{20.0};              //!< highest transmit power
    double antennaDiameterM{0.6};         //!< parabolic antenna diameter
    double noiseFigureDb{6.0};            //!< receiver noise figure
    double latencyUs{50.0};               //!< modem and framing, per hop
    double capacityMbps{0.0};             //!< limit per direction (0 = what the carriers give)
    bool tdd{false};                      //!< both directions share the air time
};

/**
 * @ingroup ceragon
 * Per-link configuration. Zero / empty / -1 values mean "derive from the
 * product spec" (portfolio defaults).
 */
struct CeragonLinkConfig
{
    std::string modelA;          //!< product of end A (empty = helper default)
    std::string modelB;          //!< product of end B (empty = same as A)
    /// End A is this radio instead of a product; its carriers, channel and antenna are its own
    std::optional<CeragonRadioModel> radioA;
    /// The same for end B (neither this nor modelB = same as A)
    std::optional<CeragonRadioModel> radioB;
    double frequencyMhz{0.0};    //!< centre frequency of carrier 0
    double bandwidthMhz{0.0};    //!< channel bandwidth
    uint32_t carriers{0};        //!< number of carriers
    int xpic{-1};                //!< -1 auto, 0 off, 1 on (H/V co-channel pair)
    int multiband{-1};           //!< -1 auto, 0 off, 1 on (E-band + MW)
    double distanceM{0.0};       //!< hop length (0 = mobility)
    double antennaDiameterM{0.0}; //!< parabolic antenna diameter (0 = default)
    std::string maxModulation;   //!< ACM ceiling
    std::string minModulation;   //!< ACM floor
    CeragonProtectionMode protection{CeragonProtectionMode::NONE};
    bool macsec{false};
    bool atpc{false};
    double atpcTargetRslDbm{-45.0};
    CeragonSyncMode sync{CeragonSyncMode::NONE};
    bool headerCompression{false};
    bool carrierSleep{false};
};

/**
 * @ingroup ceragon
 * Builds Ceragon radio hops whose RF front-end, carriers, ACM tables,
 * capacities and feature set are taken from the Ceragon portfolio catalog,
 * and hops of other radios from their parameters (CeragonRadioModel).
 */
class CeragonHelper
{
  public:
    CeragonHelper();

    /// Default product used for both ends of new links
    void SetProduct(const std::string& model);
    void SetDeviceAttribute(std::string name, const AttributeValue& value);
    void SetChannelAttribute(std::string name, const AttributeValue& value);
    /// Device transmit queue size (default 100p)
    void SetQueueSize(const std::string& size);
    /// Shared weather (rain) model applied to all channels created afterwards
    void SetWeatherModel(Ptr<CeragonWeatherModel> weather);
    Ptr<CeragonWeatherModel> GetWeatherModel() const;

    NetDeviceContainer Install(Ptr<Node> a, Ptr<Node> b);
    NetDeviceContainer Install(Ptr<Node> a, Ptr<Node> b, const CeragonLinkConfig& cfg);
    NetDeviceContainer Install(const NodeContainer& pair);

    /**
     * Configure carriers, RF front-end, energy and features of a device
     * from its product spec.
     * @param dev the device (product model already set)
     * @param cfg link configuration
     */
    static void ConfigureDevice(Ptr<CeragonRadioNetDevice> dev, const CeragonLinkConfig& cfg);

    /**
     * Configure a device as a radio that is not in the portfolio.
     * @param dev the device
     * @param radio the radio
     * @param cfg link configuration: XPIC, protection, security, sync, energy
     */
    static void ConfigureRadioModel(Ptr<CeragonRadioNetDevice> dev,
                                    const CeragonRadioModel& radio,
                                    const CeragonLinkConfig& cfg);

    /**
     * Install the CeragonQosQueueDisc (8 CoS, SP + DRR, shapers, 802.1Qbv) on
     * radio devices. The InternetStack must already be installed; an existing
     * root queue disc is replaced.
     * @param devices radio devices
     * @param strictQueues number of strict-priority CoS queues
     * @return the queue discs
     */
    QueueDiscContainer InstallQos(const NetDeviceContainer& devices, uint32_t strictQueues = 2);

    /// Assign RNG streams to devices and channels; @return streams used
    int64_t AssignStreams(const NetDeviceContainer& devices, int64_t stream);

  private:
    /// Protection, security, sync and energy: what the product has; a radio-model has no gate
    static void ConfigureFeatures(Ptr<CeragonRadioNetDevice> dev, const CeragonLinkConfig& cfg);

    ObjectFactory m_deviceFactory;
    ObjectFactory m_channelFactory;
    std::string m_queueSize;
    std::string m_model;
    Ptr<CeragonWeatherModel> m_weather;
};

} // namespace ns3

#endif /* CERAGON_HELPER_H */
