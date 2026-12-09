"""Konstanten der Integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "gocoax_moca"

CONF_PEERS: Final = "peers"  # {mac: host} fuer Adapter mit bekannter IP

DEFAULT_USERNAME: Final = "admin"
DEFAULT_PASSWORD: Final = "gocoax"
DEFAULT_SCAN_INTERVAL: Final = 30
MIN_SCAN_INTERVAL: Final = 10
MAX_SCAN_INTERVAL: Final = 300

CONF_SCAN_INTERVAL: Final = "scan_interval"

# ChipID 0x16 = MXL371x. Abweichende Werte sind kein Abbruchgrund, aber eine
# Warnung wert -- die Feldindizes sind nur fuer diese Familie belegt.
CHIP_ID_MXL371X: Final = 0x16

# Hersteller/Modell je MAC-Praefix (OUI), aus den Adaptern im eigenen Netz
# abgelesen -- keine offizielle Herstellerliste. Unbekannte Praefixe bleiben
# beim generischen Eintrag.
VENDOR_BY_OUI: Final[dict[str, tuple[str, str]]] = {
    "181454": ("Symarix", "TMU31"),
    "fcd2b6": ("Kiwee Broadband", "MoCA 2.5 adapter (2x 2.5GbE)"),
}
DEFAULT_VENDOR: Final[tuple[str, str]] = ("GoCoax", "MXL371x")


def vendor_for_mac(mac: str) -> tuple[str, str]:
    """(Hersteller, Modell) fuer eine normalisierte MAC ohne Trennzeichen."""
    return VENDOR_BY_OUI.get(mac[:6].lower(), DEFAULT_VENDOR)
