"""Poll-Koordinator fuer ein MoCA-Netz.

Ein Coordinator bedient den gesamten Config-Entry: Die Register 0x16 und 0x1D
liefern Daten fuer alle Knoten, ein Poll gegen einen Adapter genuegt also
netzwerkweit. Nur die Ethernet-Zaehler (0x14) sind pro Adapter verschieden.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from aiohttp import ClientError
from homeassistant.config_entries import SOURCE_DHCP, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import discovery_flow
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import GoCoaxAuthError, GoCoaxClient, GoCoaxCsrfError, GoCoaxError
from .api.decode import (
    FRAME_RX_BAD,
    FRAME_RX_DROPPED,
    FRAME_RX_GOOD,
    FRAME_TX_BAD,
    FRAME_TX_DROPPED,
    FRAME_TX_GOOD,
    ETH_DUPLEX,
    ETH_LINK,
    ETH_SPEED,
    ETH_SPEED_MBIT,
    LOCAL_LINK_STATUS,
    LOCAL_NC_ID,
    LOCAL_NET_MOCA_VER,
    LOCAL_NODE_BITMASK,
    NET_MAC_HI,
    NET_MAC_LO,
    NET_MOCA_VER,
    PRIVACY_ENABLED_BIT,
    channels,
    dotted_version,
    ipv4,
    mac_from_words,
    moca_version,
    nodes_from_bitmask,
    normalize_mac,
    soc_version,
    u64,
    vendor_from_title,
)
from .api.fmr import compute_phy_rates
from .const import CONF_VENDOR_OVERRIDES, DEFAULT_VENDOR, DOMAIN
from .models import AdapterInfo, LocalStats, MocaNetwork, MocaNode

_LOGGER = logging.getLogger(__name__)

# How long 401s must persist before we ask the user to re-enter the password.
# After a power cut the adapters reject correct credentials for a while (about
# 30 minutes observed) while they boot. Giving up on the first 401 left the
# integration dead until someone reloaded it by hand.
AUTH_GRACE = timedelta(hours=1)

# Firmware, SoC-Version und DHCP-Modus aendern sich praktisch nie -- die werden
# nur so oft gelesen statt bei jedem Poll.
STATIC_INFO_INTERVAL = timedelta(hours=1)
STATIC_RETRY_INTERVAL = timedelta(minutes=5)

type GoCoaxConfigEntry = ConfigEntry[GoCoaxCoordinator]


class GoCoaxCoordinator(DataUpdateCoordinator[MocaNetwork]):
    """Pollt das MoCA-Netz und faellt bei Bedarf auf einen anderen Adapter zurueck."""

    config_entry: GoCoaxConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: GoCoaxConfigEntry,
        clients: list[GoCoaxClient],
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="GoCoax MoCA",
            update_interval=timedelta(seconds=scan_interval),
        )
        self._clients = clients
        # Host-MAC je Client; wird in _async_setup gefuellt und ordnet die
        # Ethernet-Zaehler dem richtigen Knoten-Device zu.
        self._host_macs: dict[str, str] = {}
        self._primary: GoCoaxClient = clients[0]
        # Registry-ID des Netz-Devices. Wird in async_setup_entry gesetzt,
        # sobald das Device existiert -- via_device_id braucht die echte ID,
        # nicht den Identifier-Tupel.
        self.network_device_id: str | None = None
        # When the current run of 401s started; None while auth is working.
        self._auth_failing_since: datetime | None = None
        # Je Host: (Zeitpunkt, {Feld: letzter guter Wert}) fuer AdapterInfo-Felder,
        # die sich praktisch nie aendern (Firmware, SoC, IP-Konfiguration).
        self._static_info: dict[str, tuple[datetime, dict[str, Any]]] = {}
        # MACs, fuer die schon in HAs DHCP-Daten nach einer IP gesucht wurde.
        self._ip_lookup_done: set[str] = set()
        # (Host, Register), die die Firmware ablehnt (400 auch nach Token-Refresh).
        # Gilt bis zum naechsten Laden der Integration: die Kiwee-Firmware kennt
        # z. B. 0x307 gar nicht, und jede Ablehnung kostet einen Token-Refresh,
        # der offene Web-UI-Sitzungen am Adapter abmeldet.
        self._unsupported: set[tuple[str, str]] = set()
        # (Hersteller, Modell) je MAC, wie das Web-UI des Adapters sie nennt.
        self._web_vendor: dict[str, tuple[str, str]] = {}

    @property
    def network_id(self) -> str:
        """Identifier des Service-Devices, das fuer das Netz als Ganzes steht."""
        entry = self.config_entry
        return f"net_{entry.unique_id or entry.entry_id}"

    async def _async_setup(self) -> None:
        """Einmalige Stammdaten.

        Laeuft nur beim ersten Refresh -- hier gehoert ausschliesslich Identitaet
        hinein. Alles, was sich erholen koennen muss, wird pro Poll geholt.
        """
        for client in self._clients:
            try:
                words = await client.async_own_mac()
            except GoCoaxAuthError as err:
                # Retry the whole setup rather than continuing without this
                # adapter's MAC: host MACs are only read here, so skipping it
                # would lose its counters until the next reload. HA turns
                # UpdateFailed during the first refresh into ConfigEntryNotReady
                # and retries with backoff.
                raise UpdateFailed(str(err)) from err
            except (GoCoaxError, ClientError, TimeoutError) as err:
                # Ein beim Setup nicht erreichbarer Peer darf die Integration
                # nicht blockieren -- seine Zaehler fehlen dann eben.
                _LOGGER.warning(
                    "MAC von %s beim Setup nicht lesbar: %s", client.host, err
                )
                continue
            mac = normalize_mac(mac_from_words(words[0], words[1]))
            self._host_macs[client.host] = mac
            # Marke aus dem Web-UI: nur ein Komfortwert, ein Fehler hier darf
            # das Setup nicht aufhalten.
            try:
                vendor = vendor_from_title(await client.async_page_title())
            except (GoCoaxError, ClientError, TimeoutError) as err:
                _LOGGER.debug("Seitentitel von %s nicht lesbar: %s", client.host, err)
                vendor = None
            if vendor is not None:
                self._web_vendor[mac] = vendor

    def auto_vendor(self, mac: str) -> tuple[str, str]:
        """(Hersteller, Modell) ohne Nutzerangabe: Web-UI, sonst der Chip."""
        return self._web_vendor.get(mac, DEFAULT_VENDOR)

    def vendor_for(self, mac: str) -> tuple[str, str]:
        """(Hersteller, Modell): Nutzerangabe > Web-UI > Chip."""
        override = self.config_entry.options.get(CONF_VENDOR_OVERRIDES, {}).get(mac)
        if override and (override.get("manufacturer") or override.get("model")):
            default = self._web_vendor.get(mac, DEFAULT_VENDOR)
            return (
                override.get("manufacturer") or default[0],
                override.get("model") or default[1],
            )
        return self._web_vendor.get(mac, DEFAULT_VENDOR)

    def _ordered_clients(self) -> list[GoCoaxClient]:
        """Zuletzt erfolgreicher Host zuerst."""
        return [self._primary] + [c for c in self._clients if c is not self._primary]

    async def _async_update_data(self) -> MocaNetwork:
        last_exc: Exception | None = None
        auth_err: GoCoaxAuthError | None = None
        network: MocaNetwork | None = None

        for client in self._ordered_clients():
            try:
                network = await self._fetch_network(client)
            except GoCoaxAuthError as err:
                # Try the other adapter: the two boot independently.
                auth_err = last_exc = err
                _LOGGER.debug("Netzdaten von %s: %s", client.host, err)
                continue
            except (GoCoaxError, ClientError, TimeoutError, IndexError, KeyError) as err:
                last_exc = err
                _LOGGER.debug("Netzdaten von %s fehlgeschlagen: %s", client.host, err)
                continue
            self._primary = client
            break

        if network is None:
            if auth_err is not None:
                self._check_auth_grace(auth_err)
            raise UpdateFailed(f"kein Adapter erreichbar: {last_exc}")

        self._auth_failing_since = None

        network = await self._add_local_stats(network)
        self._sync_device_versions(network)
        self._lookup_unknown_ips(network)
        return network

    async def _fetch_network(self, client: GoCoaxClient) -> MocaNetwork:
        """Netzwerkweite Register -- gelten unabhaengig vom befragten Adapter."""
        local = await client.async_local_info()
        node_ids = nodes_from_bitmask(local[LOCAL_NODE_BITMASK])

        net_info = {n: await client.async_net_info(n) for n in node_ids}
        nc_id = local[LOCAL_NC_ID] & 0xFF
        nc_ver = net_info[nc_id][NET_MOCA_VER] & 0xFF

        fmr_raw = {}
        for node in node_ids:
            version = 1 if min(nc_ver, net_info[node][NET_MOCA_VER] & 0xFF) < 0x20 else 2
            fmr_raw[node] = await client.async_fmr(node, version)

        rates_by_id, gcd_by_id = compute_phy_rates(local, net_info, fmr_raw)

        macs = {
            node: normalize_mac(
                mac_from_words(words[NET_MAC_HI], words[NET_MAC_LO])
            )
            for node, words in net_info.items()
        }

        nodes = {
            macs[node]: MocaNode(
                mac=macs[node],
                mac_pretty=format_mac(macs[node]),
                node_id=node,
                moca_version=moca_version(words[NET_MOCA_VER] & 0xFF),
                gcd=gcd_by_id.get(node),
                is_nc=node == nc_id,
            )
            for node, words in net_info.items()
        }

        # Raten auf MACs umschluesseln: Node-IDs sind nicht stabil.
        rates = {
            (macs[src], macs[dst]): rate
            for (src, dst), rate in rates_by_id.items()
            if src in macs and dst in macs
        }

        misc = await client.async_misc_phy()
        m25 = await client.async_m25_phy()
        lof = await client.async_lof()
        beacon = misc[1] if len(misc) > 1 else None
        primary, secondary = channels(local, beacon)

        return MocaNetwork(
            link_up=bool(local[LOCAL_LINK_STATUS]),
            moca_version=moca_version(local[LOCAL_NET_MOCA_VER]),
            node_mask=local[LOCAL_NODE_BITMASK],
            nc_mac=macs.get(nc_id),
            nodes=nodes,
            rates=rates,
            beacon_channel=beacon,
            primary_channel=primary,
            secondary_channel=secondary,
            first_channel=m25[2] if len(m25) > 2 else None,
            num_channels=m25[3] if len(m25) > 3 else None,
            lof=lof[0] if lof else None,
        )

    async def _add_local_stats(self, network: MocaNetwork) -> MocaNetwork:
        """Ethernet-Zaehler je Adapter -- best effort.

        Ein toter Adapter macht seine eigenen Sensoren unavailable, invalidiert
        aber nicht den gesamten Poll: die netzwerkweiten Werte stehen ja.
        """
        for client in self._clients:
            mac = self._host_macs.get(client.host)
            if mac is None or mac not in network.nodes:
                continue
            try:
                words = await client.async_frame_info()
            except (GoCoaxError, ClientError, TimeoutError, IndexError) as err:
                # GoCoaxAuthError lands here too: one adapter's counters are
                # best effort, and persistent 401s are caught by the network
                # poll above.
                _LOGGER.debug("Zaehler von %s nicht lesbar: %s", client.host, err)
                network.unreachable.add(mac)
                # Nach einem Neustart (z. B. Firmware-Update) alles frisch lesen.
                self._static_info.pop(client.host, None)
                continue

            network.nodes[mac] = replace(
                network.nodes[mac],
                info=await self._fetch_adapter_info(client),
                local=LocalStats(
                    tx_good=u64(words, FRAME_TX_GOOD),
                    tx_bad=u64(words, FRAME_TX_BAD),
                    tx_dropped=u64(words, FRAME_TX_DROPPED),
                    rx_good=u64(words, FRAME_RX_GOOD),
                    rx_bad=u64(words, FRAME_RX_BAD),
                    rx_dropped=u64(words, FRAME_RX_DROPPED),
                ),
            )
        return network

    async def _fetch_adapter_info(self, client: GoCoaxClient) -> AdapterInfo:
        """Zustand und Stammdaten dieses Adapters -- jedes Register einzeln.

        Verifiziert auf Symarix TMU 31 und Kiwee Broadband 2.5G (letztere kennt
        0x307 nicht). Regeln:
        - Ein Register, das die Firmware ablehnt (400 auch nach Token-Refresh),
          wird bis zum naechsten Laden der Integration nicht mehr gefragt --
          jede Ablehnung kostet einen Token-Refresh und wirft offene
          Web-UI-Sitzungen raus.
        - Beim ersten Timeout/Verbindungsfehler bricht dieser Host fuer diesen
          Poll ab: ein haengender Adapter darf den Poll nicht um n x 10 s
          verlaengern.
        - Statische Werte werden feldweise gemerkt; ein einzelner Fehlschlag
          ueberschreibt keinen guten Wert.
        """
        host = client.host
        now = dt_util.utcnow()
        aborted = False

        async def read(
            name: str, fn: Callable[[], Awaitable[list[int]]]
        ) -> list[int] | None:
            nonlocal aborted
            if aborted:
                return None
            if (host, name) in self._unsupported:
                return None
            try:
                return await fn()
            except GoCoaxCsrfError as err:
                _LOGGER.debug("%s: %s abgelehnt, pausiert: %s", host, name, err)
                if (host, name) not in self._unsupported:
                    _LOGGER.info(
                        "%s: Register %s wird von dieser Firmware nicht unterstuetzt,"
                        " wird bis zum Neuladen nicht mehr abgefragt",
                        host,
                        name,
                    )
                self._unsupported.add((host, name))
            except (GoCoaxError, ClientError, TimeoutError) as err:
                _LOGGER.debug("%s: %s nicht lesbar: %s", host, name, err)
                aborted = True
            return None

        phy = await read("eth_phy", client.async_eth_phy)
        if phy is not None and len(phy) <= ETH_DUPLEX:
            phy = None
        privacy = await read("privacy_cfg", client.async_privacy_cfg)

        cached_at, static = self._static_info.get(host, (None, {}))
        # Fehlt noch ein Wert, frueher erneut versuchen -- aber nicht bei jedem Poll.
        interval = (
            STATIC_RETRY_INTERVAL if None in static.values() else STATIC_INFO_INTERVAL
        )
        if cached_at is None or now - cached_at >= interval:
            fw = await read("fw_versions", client.async_fw_versions)
            local = await read("local_info", client.async_local_info)
            dhcp = await read("dhcp", client.async_dhcp)
            ip = await read("own_ip", client.async_own_ip)
            mask = await read("netmask", client.async_netmask)
            gw = await read("gateway", client.async_gateway)
            txp = await read("tx_power", client.async_tx_power)
            bcp = await read("beacon_power", client.async_beacon_power)
            band = await read("band_mask", client.async_band_mask)
            pnc = await read("preferred_nc", client.async_preferred_nc)
            fresh = {
                "fw_active": dotted_version(fw[0]) if fw else None,
                "fw_backup": dotted_version(fw[1]) if fw and len(fw) > 1 else None,
                "soc_version": (soc_version(local) or None) if local else None,
                "dhcp": bool(dhcp[0]) if dhcp else None,
                "ip_address": ipv4(ip[0]) if ip else None,
                "netmask": ipv4(mask[0]) if mask else None,
                "gateway": ipv4(gw[0]) if gw else None,
                "tx_power": txp[0] if txp else None,
                "beacon_power": bcp[0] if bcp else None,
                "band_mask": band[0] if band else None,
                "preferred_nc": bool(pnc[0] & 1) if pnc else None,
            }
            # Feldweise: neuer Wert gewinnt, sonst bleibt der letzte gute.
            static = {k: v if v is not None else static.get(k) for k, v in fresh.items()}
            if not aborted:
                self._static_info[host] = (now, static)

        return AdapterInfo(
            eth_link=bool(phy[ETH_LINK]) if phy else None,
            eth_speed=ETH_SPEED_MBIT.get(phy[ETH_SPEED]) if phy else None,
            eth_full_duplex=bool(phy[ETH_DUPLEX]) if phy else None,
            privacy=bool(privacy[0] & PRIVACY_ENABLED_BIT) if privacy else None,
            **static,
        )

    @callback
    def _lookup_unknown_ips(self, network: MocaNetwork) -> None:
        """Neuer Knoten ohne IP: kennt HA seine IP schon (DHCP, Tracker, Scan)?

        Der dhcp-Matcher "registered_devices" greift erst bei der naechsten
        Meldung fuer diese MAC -- bei einer DHCP-Lease kann das Stunden dauern.
        Deshalb einmal je MAC sofort nachsehen und denselben Flow anstossen.
        """
        if "dhcp" not in self.hass.config.components:
            return
        missing = (
            set(network.nodes) - set(self._host_macs.values()) - self._ip_lookup_done
        )
        if not missing:
            return
        from homeassistant.components import dhcp  # noqa: PLC0415

        known = {
            normalize_mac(info.macaddress): info
            for info in dhcp.async_discovered_service_info(self.hass)
        }
        for mac in missing:
            self._ip_lookup_done.add(mac)
            if (info := known.get(mac)) is None:
                continue
            discovery_flow.async_create_flow(
                self.hass, DOMAIN, {"source": SOURCE_DHCP}, info
            )

    @callback
    def _sync_device_versions(self, network: MocaNetwork) -> None:
        """Firmware-Version am Device nachziehen, z. B. nach einem Update."""
        registry = dr.async_get(self.hass)
        for node in network.nodes.values():
            fw = node.info.fw_active if node.info else None
            if fw is None:
                continue
            identifier = (DOMAIN, node.mac)
            # async_get_device(identifiers=...) ist ab 2026.11 deprecated; der
            # Nachfolger fehlt in aelteren Versionen.
            if hasattr(registry, "async_get_device_by_identifier"):
                device = registry.async_get_device_by_identifier(
                    identifier, self.config_entry.entry_id
                )
            else:
                device = registry.async_get_device(identifiers={identifier})
            if device is not None and device.sw_version != fw:
                registry.async_update_device(device.id, sw_version=fw)

    def _check_auth_grace(self, err: GoCoaxAuthError) -> None:
        """Escalate to reauth only once 401s have lasted longer than AUTH_GRACE."""
        now = dt_util.utcnow()
        if self._auth_failing_since is None:
            self._auth_failing_since = now
        if now - self._auth_failing_since >= AUTH_GRACE:
            raise ConfigEntryAuthFailed(str(err)) from err

    @property
    def host_macs(self) -> dict[str, str]:
        """MAC je konfiguriertem Host -- nur diese liefern Ethernet-Zaehler."""
        return self._host_macs
