"""Dekodierung der rohen 32-Bit-Woerter aus der JSON-API."""

from __future__ import annotations

# Feldindizes, alle aus devStatus.html / phyRates.html belegt.
LOCAL_NODE_ID = 0
LOCAL_NC_ID = 1
LOCAL_LINK_STATUS = 5
LOCAL_NET_MOCA_VER = 11
LOCAL_NODE_BITMASK = 12
LOCAL_SOC_VERSION = 21

# Kanalberechnung wie im Web-UI (MocaStatusView).
LOCAL_PRIMARY_OFFSET = 18  # 0: = Beacon, 1: +25 MHz, 2: -25 MHz
LOCAL_SECONDARY_SIDE = 19  # 0: ungenutzt, 1: darunter, 2: darueber
LOCAL_TURBO = 28  # Abstand des Sekundaerkanals: 125 statt 100 MHz

# ethPhy (0x307)
ETH_LINK = 3
ETH_SPEED = 4
ETH_DUPLEX = 5
# 3 = Auto-Negotiation laeuft, 5 = nicht verfuegbar -> kein Wert.
ETH_SPEED_MBIT = {0: 10, 1: 100, 2: 1000, 4: 2500}

PRIVACY_ENABLED_BIT = 0x80

# Marken, die ihr Web-UI im <title> nennen ("SYMARIX TMU31"). Das generische
# MaxLinear-Referenz-UI (z. B. Kiwee) heisst nur "Moca Setup" und verraet nichts.
TITLE_BRANDS = {"SYMARIX": "Symarix"}


def vendor_from_title(title: str | None) -> tuple[str, str] | None:
    """(Hersteller, Modell) aus dem Seitentitel des Web-UI, falls erkennbar."""
    if not title:
        return None
    brand, _, model = title.strip().partition(" ")
    name = TITLE_BRANDS.get(brand.upper())
    if name is None or not model.strip():
        return None
    return name, model.strip()

# Bandmaske 0x1009: Bit i = BAND_NAMES[i] (Reihenfolge aus dem Kiwee-Web-UI;
# auf TMU 31 nicht gegengeprueft).
BAND_NAMES = ("D-Ext", "D-Low", "D-High", "E", "F-SAT", "F-CBL", "H", "Custom")


def band_names(mask: int) -> str:
    """Bandmaske als lesbare Liste, z. B. 'D-Ext, D-Low, D-High'."""
    names = [name for bit, name in enumerate(BAND_NAMES) if mask & (1 << bit)]
    return ", ".join(names) if names else f"0x{mask:x}"

NET_MAC_HI = 0
NET_MAC_LO = 1
NET_MOCA_VER = 4

# frameInfo: 64-Bit-Zaehler, jeweils high word + low word.
FRAME_TX_GOOD = 12
FRAME_TX_BAD = 30
FRAME_TX_DROPPED = 48
FRAME_RX_GOOD = 66
FRAME_RX_BAD = 84
FRAME_RX_DROPPED = 102


def u64(words: list[int], index: int) -> int:
    """Setzt einen 64-Bit-Zaehler aus zwei aufeinanderfolgenden Woertern zusammen."""
    return (words[index] << 32) | words[index + 1]


def mac_from_words(hi: int, lo: int) -> str:
    """MAC aus zwei Woertern; die unteren 16 Bit von `lo` sind ungenutzt."""
    raw = f"{hi:08x}{lo >> 16:04x}"
    return ":".join(raw[i : i + 2] for i in range(0, 12, 2))


def normalize_mac(mac: str) -> str:
    """Trennzeichenfreie Kleinschreibung -- Form fuer Device-Identifier."""
    return mac.replace(":", "").replace("-", "").lower()


def moca_version(raw: int) -> str:
    """0x25 -> '2.5'."""
    return f"{(raw >> 4) & 0xF}.{raw & 0xF}"


def soc_version(words: list[int], start: int = LOCAL_SOC_VERSION) -> str:
    """Liest den ASCII-String, der ab `start` in den Woertern steckt.

    Das Web-UI liest so lange weiter, bis ein Wort keine druckbaren
    ASCII-Bytes mehr liefert.
    """
    out: list[str] = []
    for word in words[start:]:
        chunk = ""
        for shift in (24, 16, 8, 0):
            byte = (word >> shift) & 0xFF
            if not 0 < byte < 0x80:
                break
            chunk += chr(byte)
        if not chunk:
            break
        out.append(chunk)
        if len(chunk) < 4:  # abgeschnitten -> String ist zu Ende
            break
    return "".join(out)


def nodes_from_bitmask(bitmask: int, max_nodes: int = 16) -> list[int]:
    """Node-IDs, deren Bit in der Bitmask gesetzt ist."""
    return [n for n in range(max_nodes) if bitmask & (1 << n)]


def dotted_version(word: int) -> str:
    """0x04010800 -> '4.1.8.0'."""
    return ".".join(str((word >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def channels(local: list[int], beacon: int | None) -> tuple[int | None, int | None]:
    """Primaer- und Sekundaerkanal in MHz, wie das Web-UI sie berechnet.

    Sekundaer ist None, wenn kein zweiter Kanal benutzt wird.
    """
    if beacon is None or len(local) <= LOCAL_TURBO:
        return None, None
    offset = {0: 0, 1: 25, 2: -25}.get(local[LOCAL_PRIMARY_OFFSET])
    if offset is None:
        return None, None
    primary = beacon + offset
    gap = 125 if local[LOCAL_TURBO] else 100
    side = local[LOCAL_SECONDARY_SIDE]
    secondary = primary - gap if side == 1 else primary + gap if side == 2 else None
    return primary, secondary


def ipv4(word: int) -> str:
    """0xC0A84428 -> '192.168.68.40'."""
    return dotted_version(word)
