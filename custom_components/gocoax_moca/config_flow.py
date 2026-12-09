"""Config Flow: Einrichtung, Peers, Reauth, Reconfigure, Optionen."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import async_get as async_get_device_registry
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .api import GoCoaxAuthError, GoCoaxClient, GoCoaxError
from .api.decode import (
    LOCAL_NODE_BITMASK,
    NET_MAC_HI,
    NET_MAC_LO,
    mac_from_words,
    nodes_from_bitmask,
    normalize_mac,
)
from .const import (
    CHIP_ID_MXL371X,
    CONF_PEERS,
    CONF_SCAN_INTERVAL,
    CONF_VENDOR_OVERRIDES,
    DEFAULT_PASSWORD,
    DEFAULT_VENDOR,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USERNAME,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .coordinator import GoCoaxConfigEntry

_LOGGER = logging.getLogger(__name__)

# So viele Adapter-Abschnitte hat der Optionsdialog (MoCA: max. 16 Knoten); fuer
# jeden gibt es einen Eintrag in strings.json.
MAX_SECTIONS = 16

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_USERNAME, default=DEFAULT_USERNAME): str,
        vol.Required(CONF_PASSWORD, default=DEFAULT_PASSWORD): str,
    }
)


async def _probe(hass, host: str, username: str, password: str) -> dict[str, Any]:
    """Liest Identitaet und Knotenliste eines Adapters.

    Rueckgabe: {"own_mac": str, "node_macs": {node_id: mac}, "chip_id": int}
    """
    session = async_get_clientsession(hass)
    client = GoCoaxClient(session, host, username, password)

    own = await client.async_own_mac()
    own_mac = normalize_mac(mac_from_words(own[0], own[1]))
    chip_id = (await client.async_chip_id())[0]

    local = await client.async_local_info()
    node_macs = {}
    for node in nodes_from_bitmask(local[LOCAL_NODE_BITMASK]):
        words = await client.async_net_info(node)
        node_macs[node] = normalize_mac(
            mac_from_words(words[NET_MAC_HI], words[NET_MAC_LO])
        )

    return {"own_mac": own_mac, "node_macs": node_macs, "chip_id": chip_id}


class GoCoaxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ein Config-Entry steht fuer ein ganzes MoCA-Netz."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._node_macs: dict[int, str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await _probe(
                    self.hass,
                    user_input[CONF_HOST],
                    user_input[CONF_USERNAME],
                    user_input[CONF_PASSWORD],
                )
            except GoCoaxAuthError:
                errors["base"] = "invalid_auth"
            except (GoCoaxError, ClientError, TimeoutError) as err:
                # %s, not %r: the repr of aiohttp errors carries the request headers,
                # including the Basic-Auth credentials.
                _LOGGER.warning("Adapter not reachable: %s: %s", type(err).__name__, err)
                errors["base"] = "cannot_connect"
            except (IndexError, KeyError, ValueError):
                _LOGGER.exception("Unerwartete Antwort von %s", user_input[CONF_HOST])
                errors["base"] = "unknown"
            else:
                if info["chip_id"] != CHIP_ID_MXL371X:
                    # Kein Abbruch: die Feldindizes sind nur fuer MXL371x belegt,
                    # aber verwandte Chips koennen trotzdem funktionieren.
                    _LOGGER.warning(
                        "Unerwartete ChipID 0x%x -- Feldindizes sind nur fuer "
                        "MXL371x belegt",
                        info["chip_id"],
                    )

                await self.async_set_unique_id(info["own_mac"])
                self._abort_if_unique_id_configured()

                if self._network_already_configured(info["node_macs"].values()):
                    return self.async_abort(reason="already_configured_network")

                self._data = dict(user_input)
                self._node_macs = info["node_macs"]
                return await self.async_step_peers()

        return self.async_show_form(
            step_id="user", data_schema=USER_SCHEMA, errors=errors
        )

    def _network_already_configured(self, node_macs) -> bool:
        """Wurde dasselbe Netz schon ueber einen anderen Adapter angelegt?

        Der unique_id-Check greift dafuer nicht: die Host-MACs unterscheiden
        sich, obwohl es dasselbe Netz ist.
        """
        registry = async_get_device_registry(self.hass)
        for mac in node_macs:
            device = registry.async_get_device(identifiers={(DOMAIN, mac)})
            if device is not None:
                return True
        return False

    async def async_step_peers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optionale IPs der weiteren Adapter.

        MoCA transportiert nur die MAC, nicht die IP -- HA kann sie also nicht
        selbst herausfinden. Ohne IP wird der Knoten trotzdem angelegt, ihm
        fehlen dann nur die Ethernet-Zaehler.
        """
        own_mac = normalize_mac(self.unique_id or "")
        peers = {
            mac: node for node, mac in self._node_macs.items() if mac != own_mac
        }

        if not peers:
            return self._create_entry({})

        errors: dict[str, str] = {}
        if user_input is not None:
            configured: dict[str, str] = {}
            for mac in peers:
                host = (user_input.get(mac) or "").strip()
                if not host:
                    continue
                try:
                    info = await _probe(
                        self.hass,
                        host,
                        self._data[CONF_USERNAME],
                        self._data[CONF_PASSWORD],
                    )
                except GoCoaxAuthError:
                    errors["base"] = "invalid_auth"
                    break
                except (GoCoaxError, ClientError, TimeoutError) as err:
                    # %s, not %r: the repr of aiohttp errors carries the request headers,
                    # including the Basic-Auth credentials.
                    _LOGGER.warning("Adapter not reachable: %s: %s", type(err).__name__, err)
                    errors["base"] = "cannot_connect"
                    break
                # Eine vertippte IP wuerde sonst die Ethernet-Zaehler eines
                # fremden Adapters still dem falschen Knoten zuordnen.
                if info["own_mac"] != mac:
                    errors["base"] = "peer_mac_mismatch"
                    break
                configured[mac] = host
            else:
                return self._create_entry(configured)

        schema = vol.Schema(
            {vol.Optional(mac, default=""): str for mac in peers}
        )
        return self.async_show_form(
            step_id="peers",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "peers": ", ".join(sorted(peers)),
            },
        )

    def _create_entry(self, peers: dict[str, str]) -> ConfigFlowResult:
        return self.async_create_entry(
            title=f"MoCA-Netz ({self._data[CONF_HOST]})",
            data={**self._data, CONF_PEERS: peers},
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """HA kennt die IP zur MAC eines unserer Adapter -> IP eintragen.

        Ausgeloest vom dhcp-Matcher "registered_devices" (DHCP-Anfragen, Router-
        Device-Tracker, HAs Netzwerk-Scan) oder vom Coordinator, wenn ein neuer
        Knoten im MoCA-Netz auftaucht. Pflegt nur bestehende Entries; ein neues
        Netz wird weiterhin von Hand angelegt. Die IP wird nur uebernommen, wenn
        der Adapter dort mit den Zugangsdaten des Entries antwortet und seine
        eigene MAC die erwartete ist.
        """
        mac = normalize_mac(discovery_info.macaddress)
        ip = discovery_info.ip
        await self.async_set_unique_id(mac)

        entry = self._entry_for_mac(mac)
        if entry is None:
            return self.async_abort(reason="not_moca_node")

        is_host = entry.unique_id == mac
        peers = dict(entry.data.get(CONF_PEERS, {}))
        current = entry.data[CONF_HOST] if is_host else peers.get(mac)
        if current == ip:
            return self.async_abort(reason="already_configured")

        try:
            info = await _probe(
                self.hass, ip, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD]
            )
        except GoCoaxAuthError:
            # Typisch: neuer Adapter noch mit Werkspasswort.
            _LOGGER.warning(
                "MoCA-Adapter %s unter %s gefunden, aber das Passwort des "
                "Eintrags passt nicht -- gleiches Admin-Passwort setzen",
                format_mac(mac),
                ip,
            )
            return self.async_abort(reason="invalid_auth")
        except (GoCoaxError, ClientError, TimeoutError, IndexError, KeyError) as err:
            _LOGGER.debug("DHCP-Discovery %s: %s nicht erreichbar: %s", mac, ip, err)
            return self.async_abort(reason="cannot_connect")
        if info["own_mac"] != mac:
            return self.async_abort(reason="wrong_device")

        if is_host:
            data = {**entry.data, CONF_HOST: ip}
        else:
            data = {**entry.data, CONF_PEERS: {**peers, mac: ip}}
        _LOGGER.info("MoCA-Adapter %s: IP %s uebernommen", format_mac(mac), ip)
        return self.async_update_reload_and_abort(entry, data=data, reason="ip_updated")

    @callback
    def _entry_for_mac(self, mac: str) -> GoCoaxConfigEntry | None:
        """Der Entry, zu dessen MoCA-Netz diese MAC gehoert."""
        registry = dr.async_get(self.hass)
        for entry in self._async_current_entries(include_ignore=False):
            if entry.unique_id == mac or mac in entry.data.get(CONF_PEERS, {}):
                return entry
            # Gerade erst im MoCA-Netz aufgetaucht: Device evtl. noch nicht angelegt.
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is not None and coordinator.data is not None:
                if mac in coordinator.data.nodes:
                    return entry
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
                if (DOMAIN, mac) in device.identifiers:
                    return entry
        return None

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                await _probe(
                    self.hass,
                    entry.data[CONF_HOST],
                    user_input[CONF_USERNAME],
                    user_input[CONF_PASSWORD],
                )
            except GoCoaxAuthError:
                errors["base"] = "invalid_auth"
            except (GoCoaxError, ClientError, TimeoutError) as err:
                # %s, not %r: the repr of aiohttp errors carries the request headers,
                # including the Basic-Auth credentials.
                _LOGGER.warning("Adapter not reachable: %s: %s", type(err).__name__, err)
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates=user_input
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME, default=DEFAULT_USERNAME): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """IP-Wechsel (DHCP). Unkritisch, weil die Identitaet an der MAC haengt."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await _probe(
                    self.hass,
                    user_input[CONF_HOST],
                    user_input[CONF_USERNAME],
                    user_input[CONF_PASSWORD],
                )
            except GoCoaxAuthError:
                errors["base"] = "invalid_auth"
            except (GoCoaxError, ClientError, TimeoutError) as err:
                # %s, not %r: the repr of aiohttp errors carries the request headers,
                # including the Basic-Auth credentials.
                _LOGGER.warning("Adapter not reachable: %s: %s", type(err).__name__, err)
                errors["base"] = "cannot_connect"
            else:
                if info["own_mac"] != entry.unique_id:
                    errors["base"] = "wrong_device"
                else:
                    return self.async_update_reload_and_abort(
                        entry, data_updates=user_input
                    )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, entry.data
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: GoCoaxConfigEntry) -> OptionsFlow:
        return GoCoaxOptionsFlow()


class GoCoaxOptionsFlow(OptionsFlow):
    """Poll-Intervall und je Adapter: IP, Hersteller, Modell -- auf einer Seite.

    Ein Abschnitt je Adapter (adapter_0 ... adapter_15, MoCA erlaubt hoechstens
    16 Knoten), betitelt mit dem Geraetenamen; die MAC steht darunter. Die IPs
    gehoeren hierher und nicht nur in den Einrichtungsdialog: wer sie dort leer
    laesst -- was ausdruecklich erlaubt ist -- soll sie spaeter nachtragen
    koennen, ohne die Integration neu anzulegen.
    """

    # Abschnitt -> MAC des zuletzt angezeigten Formulars.
    _sections: dict[str, str] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}

        if user_input is not None:
            result = await self._async_save(user_input, errors, placeholders)
            if result is not None:
                return result

        adapters = self._adapters()
        # Beim Absenden genau diese Zuordnung verwenden, auch wenn sich das Netz
        # inzwischen geaendert hat.
        self._sections = {f"adapter_{i}": mac for i, (mac, _, _) in enumerate(adapters)}
        interval = (
            user_input[CONF_SCAN_INTERVAL]
            if user_input
            else self.config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        schema: dict[Any, Any] = {
            vol.Required(CONF_SCAN_INTERVAL, default=interval): vol.All(
                vol.Coerce(int),
                vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
            )
        }
        for i, (mac, label, info) in enumerate(adapters):
            key = f"adapter_{i}"
            placeholders[key] = label
            placeholders[f"{key}_info"] = info
            if user_input and key in user_input:
                # Nach einem Fehler die Eingaben stehen lassen.
                values = dict(user_input[key])
            else:
                manufacturer, model = self._vendor(mac)
                values = {
                    CONF_HOST: self._configured_host(mac) or "",
                    "manufacturer": manufacturer,
                    "model": model,
                }
            schema[vol.Required(key)] = section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_HOST,
                            description={"suggested_value": values.get(CONF_HOST, "")},
                        ): str,
                        vol.Optional(
                            "manufacturer",
                            description={
                                "suggested_value": values.get("manufacturer", "")
                            },
                        ): str,
                        vol.Optional(
                            "model",
                            description={"suggested_value": values.get("model", "")},
                        ): str,
                    }
                ),
                {"collapsed": False},
            )
        placeholders.setdefault("error_adapter", "")
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_save(
        self,
        user_input: dict[str, Any],
        errors: dict[str, str],
        placeholders: dict[str, str],
    ) -> ConfigFlowResult | None:
        """Prueft die IPs und speichert alles; None bei einem Fehler."""
        own = self.config_entry.unique_id
        host = self.config_entry.data[CONF_HOST]
        peers: dict[str, str] = {}
        overrides: dict[str, dict[str, str]] = {}
        names = {mac: label for mac, label, _ in self._adapters()}

        for key, mac in self._sections.items():
            values = user_input.get(key) or {}
            ip = (values.get(CONF_HOST) or "").strip()
            current = self._configured_host(mac)
            if mac == own and not ip:
                # Ohne Host-IP gibt es keinen Einstiegspunkt ins Netz.
                errors["base"] = "host_required"
                placeholders["error_adapter"] = names.get(mac, format_mac(mac))
                return None
            if ip and ip != current:
                error = await self._async_check_ip(ip, mac)
                if error is not None:
                    errors["base"] = error
                    placeholders["error_adapter"] = names.get(mac, format_mac(mac))
                    return None
            if mac == own:
                host = ip
            elif ip:
                peers[mac] = ip

            auto = dict(zip(("manufacturer", "model"), self._auto_vendor(mac)))
            for attr in ("manufacturer", "model"):
                value = (values.get(attr) or "").strip()
                # Nur Abweichungen von der Automatik speichern: wer den
                # vorausgefuellten Wert stehen laesst, friert ihn nicht ein.
                if value and value != auto[attr]:
                    overrides.setdefault(mac, {})[attr] = value

        # Adapter, die gerade nicht im Formular stehen, behalten ihre IP.
        for mac, ip in self.config_entry.data.get(CONF_PEERS, {}).items():
            if mac not in self._sections.values():
                peers[mac] = ip
        # Host und Peers liegen im Entry-Data (der Setup-Pfad schreibt sie dort),
        # Intervall und Hersteller/Modell in den Optionen.
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_HOST: host, CONF_PEERS: peers},
        )
        return self.async_create_entry(
            data={
                **self.config_entry.options,
                CONF_SCAN_INTERVAL: user_input[CONF_SCAN_INTERVAL],
                CONF_VENDOR_OVERRIDES: overrides,
            }
        )

    async def _async_check_ip(self, ip: str, mac: str) -> str | None:
        """Fehlerschluessel, falls unter ip nicht genau dieser Adapter antwortet."""
        try:
            info = await _probe(
                self.hass,
                ip,
                self.config_entry.data[CONF_USERNAME],
                self.config_entry.data[CONF_PASSWORD],
            )
        except GoCoaxAuthError:
            return "invalid_auth"
        except (GoCoaxError, ClientError, TimeoutError) as err:
            # %s, not %r: the repr of aiohttp errors carries the request headers,
            # including the Basic-Auth credentials.
            _LOGGER.warning("Adapter not reachable: %s: %s", type(err).__name__, err)
            return "cannot_connect"
        if info["own_mac"] != mac:
            return "peer_mac_mismatch"
        return None

    def _configured_host(self, mac: str) -> str | None:
        """Die in der Integration hinterlegte IP dieses Adapters."""
        if mac == self.config_entry.unique_id:
            return self.config_entry.data.get(CONF_HOST)
        return self.config_entry.data.get(CONF_PEERS, {}).get(mac)

    def _vendor(self, mac: str) -> tuple[str, str]:
        """Was gerade gilt: Nutzerangabe > Web-UI > Chip."""
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is None:
            return DEFAULT_VENDOR
        return coordinator.vendor_for(mac)

    def _auto_vendor(self, mac: str) -> tuple[str, str]:
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is None:
            return DEFAULT_VENDOR
        return coordinator.auto_vendor(mac)

    def _adapters(self) -> list[tuple[str, str, str]]:
        """(MAC, Ueberschrift, Detailzeile) aller bekannten Adapter.

        Erst die im Netz sichtbaren, dann konfigurierte, die gerade fehlen.
        Ueberschrift ist der Geraetename (der den Raum nennt) -- niemand erkennt
        einen Adapter an seiner MAC; die steht in der Detailzeile. Hoechstens
        MAX_SECTIONS -- so viele Abschnitte sind uebersetzt.
        """
        coordinator = getattr(self.config_entry, "runtime_data", None)
        in_network: list[str] = []
        if coordinator is not None and coordinator.data is not None:
            in_network = sorted(coordinator.data.nodes)
        known = {self.config_entry.unique_id} if self.config_entry.unique_id else set()
        known |= set(self.config_entry.data.get(CONF_PEERS, {}))
        known |= set(self.config_entry.options.get(CONF_VENDOR_OVERRIDES, {}))
        others = sorted(known - set(in_network))
        registry = async_get_device_registry(self.hass)
        adapters: list[tuple[str, str, str]] = []
        for mac in (in_network + others)[:MAX_SECTIONS]:
            identifier = (DOMAIN, mac)
            if hasattr(registry, "async_get_device_by_identifier"):
                device = registry.async_get_device_by_identifier(
                    identifier, self.config_entry.entry_id
                )
            else:
                device = registry.async_get_device(identifiers={identifier})
            name = (device.name_by_user or device.name) if device else None
            pretty = format_mac(mac)
            adapters.append((mac, name or pretty, f"MAC {pretty}"))
        return adapters
