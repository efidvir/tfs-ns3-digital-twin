"""
What a radio carries, and which values can be simulated
=======================================================
Modulations, rates and limits as the NS-3 module has them (model/ceragon-acm.cc and
helper/ceragon-twin-helper.cc), for what has to be known before a run: whether NS-3 takes a value,
and which radio carries the capacity somebody holds for its link.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, Optional, Tuple

from .model import Link

QAM = ("BPSK", "QPSK", "8PSK", "16QAM", "32QAM", "64QAM", "128QAM", "256QAM", "512QAM", "1024QAM", "2048QAM", "4096QAM")
MCS = tuple(f"MCS{i}" for i in range(1, 13))
MCS_MBPS = (385.0, 770.0, 962.5, 1155.0, 1251.25, 1540.0, 1925.0, 2310.0, 2502.5, 3080.0, 3850.0, 4620.0)     # in a channel of 2160 MHz
QAM_SHARE = 0.90 / 1.15                 # what coding and roll-off leave of it
MCS_SHARE = 0.80                        # what the 802.11ad frames leave
TDD_SHARE = 0.5                         # of the air for each direction

# What NS-3 takes for a radio that is no product, from the lowest to the highest value
LIMITS: Dict[str, Tuple[float, float]] = {
    "frequency_mhz": (1000, 1000000), "channel_mhz": (1, 10000), "carriers": (1, 16), "tx_power_dbm": (-50, 60), "antenna_m": (0.01, 10),
    "noise_figure_db": (0, 30), "latency_us": (0, 1000000), "capacity_mbps": (0, 1000000)}
HIGHEST_FREQUENCY_MHZ = 100000          # its propagation ends there: a radio above is simulated as a cable
WIDEST_CHANNEL_MHZ = {"MW": 112, "E": 2000, "V": 2160}      # in use in these bands; a higher capacity takes more carriers


# ── modulations ──────────────────────────────────────────────────────────────

def modulation_name(value: Any) -> Optional[str]:
    """ "256QAM" for 256-qam, "QAM 256" and the like; None for what the module has no modulation for."""
    plain = re.sub(r"^QAM(\d+)$", r"\1QAM", re.sub(r"[-_ ]", "", str(value or "")).upper())
    return plain if plain in QAM or plain in MCS else None


def modulation_rank(value: Any) -> Optional[int]:
    """1 to 12 in its own family (BPSK to 4096QAM, MCS1 to MCS12)."""
    name = modulation_name(value)
    return next((family.index(name) + 1 for family in (QAM, MCS) if name in family), None)


def same_family(one: Any, other: Any) -> bool:
    return any(modulation_name(one) in family and modulation_name(other) in family for family in (QAM, MCS))


def is_range(lowest: Any, highest: Any) -> bool:
    return same_family(lowest, highest) and modulation_rank(lowest) <= modulation_rank(highest)


def lowest_below(highest: str) -> str:
    """The floor of a radio of which only the highest modulation is known."""
    return "MCS1" if highest in MCS else ("BPSK" if highest == "BPSK" else "QPSK")


# ── values and capacity ──────────────────────────────────────────────────────

def wrong(name: str, value: Any) -> Optional[str]:
    """Why a value of a radio cannot be simulated, or None."""
    if name in ("max_modulation", "min_modulation"):
        return None if modulation_name(value) else f"must be BPSK to 4096QAM or MCS1 to MCS12, not {value!r}"
    if name in LIMITS:
        low, high = LIMITS[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            return f"must be a number from {low:g} to {high:g}, not {value!r}"
        if name == "carriers" and value != int(value):
            return f"must be a whole number, not {value!r}"
    return None


def _mbps_per_mhz(radio: Dict[str, Any]) -> float:
    """At the highest modulation, in one direction."""
    highest = radio["max_modulation"]
    rate = MCS_MBPS[MCS.index(highest)] / 2160 * MCS_SHARE if highest in MCS else (QAM.index(highest) + 1) * QAM_SHARE
    return rate * (TDD_SHARE if radio.get("duplex") == "tdd" else 1.0)


def clear_sky_mbps(radio: Dict[str, Any]) -> float:
    """What a radio carries in each direction at its highest modulation."""
    rate = radio["channel_mhz"] * radio.get("carriers", 1) * _mbps_per_mhz(radio)
    return min(rate, radio.get("capacity_mbps") or math.inf)


def give_capacity(link: Link, mbps: float) -> bool:
    """
    Makes the radio of a link carry this much in clear weather, with the values nobody gave: the channel
    as wide as it has to be, and more carriers where one is not enough. False when the values that are
    known do not allow it; the radio then stays as it was.
    """
    radio = link.radio
    channel, carriers = radio["channel_mhz"], radio.get("carriers", 1)
    needed = mbps / _mbps_per_mhz(radio)                # MHz in all
    channel_is_free = "radio.channel_mhz" not in link.origin
    if "radio.carriers" not in link.origin:
        widest = WIDEST_CHANNEL_MHZ[radio["band"]] if channel_is_free else channel
        carriers = min(LIMITS["carriers"][1], max(1, math.ceil(needed / widest - 1e-9)))
    if channel_is_free:
        channel = max(LIMITS["channel_mhz"][0], math.ceil(10 * needed / carriers - 1e-9) / 10)
    if channel * carriers < needed - 1e-9 or wrong("channel_mhz", channel):
        return False
    radio.update(channel_mhz=channel, carriers=carriers, capacity_mbps=mbps)
    return True


def in_words(radio: Dict[str, Any]) -> str:
    """ "18 GHz, 3 x 85.2 MHz, up to 1024QAM" """
    carriers = f"{radio['carriers']:g} x " if radio.get("carriers", 1) > 1 else ""
    return f"{radio['frequency_mhz'] / 1000:g} GHz, {carriers}{round(radio['channel_mhz'], 1):g} MHz, up to {radio['max_modulation']}"
