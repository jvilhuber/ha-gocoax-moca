"""Datenmodell eines MoCA-Netzes, wie es der Coordinator liefert."""

from __future__ import annotations

from dataclasses import dataclass, field

from .api.fmr import PhyRate


@dataclass(frozen=True, slots=True)
class LocalStats:
    """Ethernet-Zaehler eines Adapters.

    Nur von diesem Adapter selbst lesbar (Register 0x14) -- ist er nicht
    erreichbar, ist das Feld None und die Sensoren werden unavailable.
    """

    tx_good: int
    tx_bad: int
    tx_dropped: int
    rx_good: int
    rx_bad: int
    rx_dropped: int


@dataclass(frozen=True, slots=True)
class AdapterInfo:
    """Zustand und Stammdaten eines Adapters, nur von ihm selbst lesbar.

    Jedes Feld ist einzeln optional: eine Firmware ohne eines der Register
    soll nur diesen einen Wert verlieren.
    """

    eth_link: bool | None = None
    eth_speed: int | None = None  # Mbit/s
    eth_full_duplex: bool | None = None
    privacy: bool | None = None
    fw_active: str | None = None
    fw_backup: str | None = None
    soc_version: str | None = None
    dhcp: bool | None = None
    # Aktuelle Adresse (0x20b) -- mit DHCP vermutlich die bezogene, ungetestet.
    ip_address: str | None = None
    netmask: str | None = None
    gateway: str | None = None
    # MoCA-Einstellungen (0x10a8, 0x100e, 0x1009, 0x1002).
    tx_power: int | None = None
    beacon_power: int | None = None
    band_mask: int | None = None
    preferred_nc: bool | None = None


@dataclass(frozen=True, slots=True)
class MocaNode:
    """Ein Knoten im MoCA-Netz, identifiziert ueber seine MAC."""

    mac: str  # normalisiert, ohne Trennzeichen
    mac_pretty: str  # 94:cc:04:00:aa:01
    node_id: int  # nicht stabil -- nur zur Anzeige
    moca_version: str
    gcd: int | None
    is_nc: bool
    local: LocalStats | None = None
    info: AdapterInfo | None = None


@dataclass(frozen=True, slots=True)
class MocaNetwork:
    """Gesamtzustand des Netzes aus Sicht eines Polls."""

    link_up: bool
    moca_version: str
    node_mask: int
    nc_mac: str | None
    nodes: dict[str, MocaNode]  # key: normalisierte MAC
    rates: dict[tuple[str, str], PhyRate]  # (von_mac, nach_mac)
    beacon_channel: int | None = None
    primary_channel: int | None = None
    secondary_channel: int | None = None
    first_channel: int | None = None
    num_channels: int | None = None
    lof: int | None = None
    # Hosts, die in diesem Poll nicht erreichbar waren (normalisierte MACs).
    unreachable: set[str] = field(default_factory=set)

    @property
    def node_count(self) -> int:
        return len(self.nodes)
