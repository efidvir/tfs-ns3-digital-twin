"""
Equipment files: how a kind of equipment or a medium is simulated
=================================================================
Files are data, so a new vendor needs no code (docs/EQUIPMENT.md). Ours are in data/equipment;
TWIN_EQUIPMENT_DIR adds a folder, and its profiles win over ours. In a folder the most specific
match wins: model, vendor, driver, device type, kind; between equals the first in the file.
A profile with a mistake is left out, and the answer says which and why.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .model import KINDS, MEDIA, Node
from .radio import is_range, modulation_name, wrong

OUR_FOLDER = Path(__file__).resolve().parents[2] / "data" / "equipment"
TEMPLATE = "TEMPLATE.json"              # what a partner fills in; no equipment itself

CONDITIONS = ("device_types", "drivers", "vendor", "model")        # the last one is the most specific
NODE_VALUES = ("forwarding_us", "buffer_ms")
MEDIUM_VALUES = ("us_per_km", "length_m", "loss_pct", "rate_mbps", "rate_up_mbps", "grant_delay_us")
RADIO_VALUES = ("product", "band", "frequency_mhz", "channel_mhz", "carriers", "max_modulation", "min_modulation",
                "tx_power_dbm", "antenna_m", "noise_figure_db", "latency_us", "capacity_mbps", "duplex")
RADIO_WORDS = ("product", "band", "max_modulation", "min_modulation", "duplex")     # the others are numbers
# What can be set on a product of the NS-3 module's portfolio; the rest is the product's own
PRODUCT_SETTINGS = ("frequency_mhz", "channel_mhz", "carriers", "max_modulation", "min_modulation", "antenna_m", "tx_power_dbm")
# The names of our radios the NS-3 module finds itself (CeragonPortfolio::Resolve), once written its way
KNOWN_TO_NS3 = re.compile(r"IP-(?!20ALH)(20|50|100)|EH-|MH-|T26[015]|T280|N265|N36[67]|TG-T261|TG265|EVOLUTION-LH")


@dataclass
class Profile:
    id: str
    kind: Optional[str] = None              # of a device, or
    medium: Optional[str] = None            # of a link
    applies_to: Dict[str, Any] = field(default_factory=dict)
    simulation: Dict[str, float] = field(default_factory=dict)
    radio: Dict[str, Any] = field(default_factory=dict)
    basis: str = ""
    file: str = ""
    partner: bool = False

    @property
    def generic(self) -> bool:
        """Values for a kind or a type of device, not for a vendor's equipment."""
        return not ({"vendor", "model"} & set(self.applies_to))

    def fits(self, node: Node) -> bool:
        wanted = self.applies_to
        return (_one_of(wanted.get("device_types"), [node.tfs_type]) and _one_of(wanted.get("drivers"), node.drivers)
                and _matches(wanted.get("vendor"), node.vendor) and _matches(wanted.get("model"), node.model))

    def rank(self) -> Tuple[bool, int, int]:
        named = [i + 1 for i, c in enumerate(CONDITIONS) if c in self.applies_to]
        return self.partner, max(named, default=0), len(named)


def _one_of(wanted: Optional[List[str]], have: List[Optional[str]]) -> bool:
    return wanted is None or bool({w.lower() for w in wanted} & {str(h).lower() for h in have})


def _matches(pattern: Optional[str], value: Optional[str]) -> bool:
    """Case does not matter, an underscore in the value may stand for a space, and an unknown value is an empty text."""
    value = value or ""
    return pattern is None or any(re.search(pattern, text, re.I) for text in (value, value.replace("_", " ")))


class Equipment:
    def __init__(self, partner_folder: Optional[str] = None):
        self.profiles: List[Profile] = []
        self.problems: List[str] = []
        if not OUR_FOLDER.is_dir():
            raise RuntimeError("the twin's equipment files (data/equipment) are missing")
        self._read(OUR_FOLDER, partner=False)
        if partner_folder:
            self._read(Path(partner_folder), partner=True)

    @classmethod
    def from_environment(cls) -> "Equipment":
        return cls(os.getenv("TWIN_EQUIPMENT_DIR", "").strip() or None)

    def _read(self, folder: Path, partner: bool) -> None:
        if not folder.is_dir():
            self.problems.append(f"no equipment folder {folder.name}")
            return
        for path in sorted(folder.glob("*.json")):
            if path.name == TEMPLATE:
                continue
            try:
                entries = json.loads(path.read_text(encoding="utf-8"))["profiles"]
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.problems.append(f"{path.name}: not an equipment file ({type(exc).__name__}: {exc})")
                continue
            for entry in entries:
                try:
                    profile = _profile(entry, path.name, partner)
                    products = {p.radio.get("product") for p in self.profiles}
                    if partner and profile.radio.get("product") and profile.radio["product"] not in products:
                        raise ValueError(f"radio.product '{profile.radio['product']}' is not in the NS-3 module's portfolio")
                    self.profiles.append(profile)
                except (ValueError, TypeError, AttributeError, re.error) as exc:
                    name = entry.get("id") if isinstance(entry, dict) else entry
                    self.problems.append(f"{path.name}: profile '{name}' left out: {exc}")

    def _best(self, profiles: List[Profile]) -> Optional[Profile]:
        return max(profiles, key=Profile.rank, default=None)        # max() keeps the first of equals

    def for_node(self, node: Node) -> Optional[Profile]:
        """
        The profile of a device. For a type the twin does not know, a profile that names the type, vendor
        or model also says the kind. The generic radios differ by band, which the link decides: see for_band.
        """
        def may_be(p: Profile) -> bool:
            return p.kind == node.kind or (node.kind == "other" and bool(node.tfs_type and p.kind and p.applies_to))
        fitting = [p for p in self.profiles if may_be(p) and p.fits(node)]
        return self._best([p for p in fitting if p.kind != "radio" or p.applies_to])

    def for_band(self, band: str) -> Profile:
        """The generic radio of a band."""
        return self._best([p for p in self.profiles if p.kind == "radio" and not p.applies_to and p.radio["band"] == band])

    def for_medium(self, medium: str) -> Profile:
        return self._best([p for p in self.profiles if p.medium == medium])

    def named(self, profile_id: str) -> Optional[Profile]:
        return self._best([p for p in self.profiles if p.id == profile_id])

    def of_product(self, product: str) -> Dict[str, Any]:
        """The catalogue values of a product of the NS-3 module's portfolio."""
        return next((p.radio for p in self.profiles if not p.partner and p.radio.get("product") == product), {})

    def simulation(self, profile: Profile) -> Dict[str, float]:
        """The profile's values; what it leaves out is the plain value of its kind or medium."""
        plain = next(p for p in self.profiles if (p.kind, p.medium) == (profile.kind, profile.medium) and not p.applies_to)
        return {**plain.simulation, **profile.simulation}


def _profile(entry: Dict[str, Any], file: str, partner: bool) -> Profile:
    known = {"id", "kind", "medium", "applies_to", "simulation", "radio", "basis"}
    _only(entry, known, "")
    profile = Profile(file=file, partner=partner, **{k: v for k, v in entry.items() if not k.startswith("_")})
    if not profile.id or not profile.basis:
        raise ValueError("it needs an id and a basis (where its values come from)")
    if (profile.kind in KINDS) == (profile.medium in MEDIA):
        raise ValueError(f"it needs a kind ({', '.join(KINDS)}) or a medium ({', '.join(MEDIA)})")
    _only(profile.applies_to, CONDITIONS, "applies_to.")
    for condition in ("vendor", "model"):
        re.compile(profile.applies_to.get(condition) or "")
    for condition in ("device_types", "drivers"):
        if not isinstance(profile.applies_to.get(condition, []), list):
            raise ValueError(f"applies_to.{condition} must be a list")
    check_values(profile.simulation, NODE_VALUES if profile.kind else MEDIUM_VALUES, "simulation.")
    profile.radio = radio_values(profile.radio, "radio.")
    says_something = bool(profile.radio) or not profile.applies_to
    if profile.kind == "radio" and says_something and not (profile.radio.get("band") or profile.radio.get("product")):
        raise ValueError("radio.band is missing: MW, E or V")
    return profile


def product_name(profile: Profile, model: Optional[str]) -> Optional[str]:
    """
    The name of a radio the NS-3 module has in its portfolio, or None. For our own radios that is the model as
    TeraFlowSDN has it, where the module finds it: it knows variants too. It has no spaces in names, and takes a
    dash instead.
    """
    product = profile.radio.get("product")
    if not product or not model or profile.partner:
        return product
    written = "-".join(model.split())
    plain = re.sub(r"^(CERAGON-|SIKLU-|FIBEAIR-)+", "", re.sub(r"[-_]+", "-", written.upper()))      # as CeragonPortfolio::Normalize
    plain = re.sub(r"^MULTIHAUL-(TG-)?", "MH-", re.sub(r"^ETHERHAUL-", "EH-", plain))
    plain = re.sub(r"^(IP|EH)(\d)", r"\1-\2", plain)
    return written if KNOWN_TO_NS3.match(plain) and "#" not in written else product      # a # starts a comment in the scenario


def _only(entry: Dict[str, Any], known: Any, where: str) -> None:
    unknown = [k for k in entry if k not in known and not k.startswith("_")]    # "_comment" and the like are free
    if unknown:
        raise ValueError(f"unknown {where}{unknown[0]}")


def check_values(values: Dict[str, Any], known: Tuple[str, ...], where: str) -> Dict[str, Any]:
    """Only known names; numbers that are numbers, not negative (a transmit power may be)."""
    _only(values, known, where)
    for name, value in values.items():
        if name in RADIO_WORDS or name.startswith("_"):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (value < 0 and name != "tx_power_dbm"):
            raise ValueError(f"{where}{name} must be a number, not {value!r}")
        if (name.startswith("rate_") and value == 0) or (name == "loss_pct" and value > 100):
            raise ValueError(f"{where}{name} cannot be {value:g}")
    if values.get("band") not in (None, "MW", "E", "V"):
        raise ValueError(f"{where}band must be MW, E or V, not {values['band']!r}")
    if values.get("duplex") not in (None, "fdd", "tdd"):
        raise ValueError(f"{where}duplex must be fdd or tdd, not {values['duplex']!r}")
    return values


def radio_values(values: Dict[str, Any], where: str) -> Dict[str, Any]:
    """The values of a radio when NS-3 can take them, with the modulations as it writes them."""
    check_values(values, RADIO_VALUES, where)
    for name, value in values.items():
        problem = wrong(name, value)
        if problem:
            raise ValueError(f"{where}{name} {problem}")
    lowest, highest = values.get("min_modulation"), values.get("max_modulation")
    if lowest and highest and not is_range(lowest, highest):
        raise ValueError(f"{where}min_modulation {lowest} and max_modulation {highest} are no range of one family")
    return {name: modulation_name(value) if name.endswith("_modulation") else value for name, value in values.items()}
