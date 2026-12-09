"""Erlaubte Leseregister der MXL371x-JSON-API.

Bewusst eingefroren: im selben Adressraum liegen PUT-Schreibzugriffe und der
Reboot-Aufruf (/ms/1/0xb00, /ms/1/0xb01). Der Client kennt keinen frei
waehlbaren Pfad, sondern nur die Schluessel aus dieser Tabelle -- damit kann
keine spaetere Aenderung versehentlich schreibend zugreifen.

Alle Eintraege stammen aus dem Web-UI. eth_phy, fw_versions, privacy_cfg, dhcp,
netmask und gateway sind nur auf einem Symarix TMU 31 verifiziert.

Nie aufnehmen: 0x1050/0x1400 (MoCA-Privacy-Passwort) und 0x20e
(Admin-Passwort) -- die liefert die Firmware im Klartext bzw. als Hash.
"""

from __future__ import annotations

from types import MappingProxyType

READ_REGISTERS = MappingProxyType(
    {
        "local_info": "/ms/0/0x15",  # NodeID, NC, Link, Netzversion, Bitmask, SoC
        "net_info": "/ms/0/0x16",  # je Knoten: MAC, MoCA-Version
        "fmr": "/ms/0/0x1D",  # FMR-Rohdaten -> PHY-Raten
        "frame_info": "/ms/0/0x14",  # Ethernet-Zaehler (nur lokal)
        "misc_phy": "/ms/0/0x24",  # Beacon-Kanal
        "m25_phy": "/ms/0/0x7f",  # First Channel, Num Channels
        "lof": "/ms/0/0x1003/GET",
        "own_mac": "/ms/1/0x103/GET",
        "own_ip": "/ms/1/0x20b/GET",
        "chip_id": "/ms/1/0x303/GET",
        "eth_phy": "/ms/1/0x307/GET",  # Ethernet-PHY: Link, Speed-Code, Duplex
        "fw_versions": "/ms/1/0x302/GET",  # Firmware aktiv / Backup
        "privacy_cfg": "/ms/0/0x1059/GET",  # Bit 7: MoCA Privacy an
        "dhcp": "/ms/1/0x217/GET",  # 1 = DHCP-Client an
        "netmask": "/ms/1/0x210/GET",
        "gateway": "/ms/1/0x211/GET",
    }
)
