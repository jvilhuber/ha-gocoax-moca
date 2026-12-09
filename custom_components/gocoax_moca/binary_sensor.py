"""Link- und Knoten-Status."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GoCoaxConfigEntry, GoCoaxCoordinator
from .entity import GoCoaxNetworkEntity, GoCoaxNodeEntity
from .models import AdapterInfo


@dataclass(frozen=True, kw_only=True)
class GoCoaxInfoBinarySensorDescription(BinarySensorEntityDescription):
    """Binaerwert aus AdapterInfo -- nur fuer Adapter mit bekannter IP."""

    value_fn: Callable[[AdapterInfo], bool | None]


INFO_BINARY_SENSORS: tuple[GoCoaxInfoBinarySensorDescription, ...] = (
    GoCoaxInfoBinarySensorDescription(
        key="eth_link",
        translation_key="eth_link",
        entity_registry_enabled_default=False,
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value_fn=lambda info: info.eth_link,
    ),
    GoCoaxInfoBinarySensorDescription(
        key="eth_full_duplex",
        translation_key="eth_full_duplex",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda info: info.eth_full_duplex,
    ),
    # MoCA-Verschluesselung auf dem Koax. Bewusst nur der Schalter (0x1059),
    # nie das Passwort (0x1050), das der Adapter im Klartext liefern wuerde.
    GoCoaxInfoBinarySensorDescription(
        key="privacy",
        translation_key="privacy",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda info: info.privacy,
    ),
    GoCoaxInfoBinarySensorDescription(
        key="preferred_nc",
        translation_key="preferred_nc",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda info: info.preferred_nc,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GoCoaxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    known: set[str] = set()

    async_add_entities([GoCoaxLinkSensor(coordinator)])

    @callback
    def _add_new_nodes() -> None:
        new = set(coordinator.data.nodes) - known
        if not new:
            return
        known.update(new)
        entities: list[BinarySensorEntity] = [
            GoCoaxNodeOnlineSensor(coordinator, mac) for mac in new
        ]
        entities += [
            GoCoaxInfoBinarySensor(coordinator, mac, description)
            for mac in new
            if mac in coordinator.host_macs.values()
            for description in INFO_BINARY_SENSORS
        ]
        async_add_entities(entities)

    _add_new_nodes()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_nodes))


class GoCoaxLinkSensor(GoCoaxNetworkEntity, BinarySensorEntity):
    """MoCA-Link des Netzes."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "link"

    def __init__(self, coordinator: GoCoaxCoordinator) -> None:
        super().__init__(coordinator, "link")

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.link_up


class GoCoaxNodeOnlineSensor(GoCoaxNodeEntity, BinarySensorEntity):
    """Ist dieser Adapter im MoCA-Netz sichtbar?

    Verschwindet er, bleibt die Entity bestehen und geht auf 'off' -- ein Knoten,
    der wegen eines Kabelproblems zehn Minuten fehlt, soll seine Historie behalten.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "node_online"

    def __init__(self, coordinator: GoCoaxCoordinator, mac: str) -> None:
        super().__init__(coordinator, mac, "online")

    @property
    def available(self) -> bool:
        # Bewusst nicht die Basisklasse: gerade das Fehlen des Knotens ist hier
        # die Information, nicht ein Grund fuer unavailable.
        return self.coordinator.last_update_success

    @property
    def is_on(self) -> bool:
        return self._mac in self.coordinator.data.nodes


class GoCoaxInfoBinarySensor(GoCoaxNodeEntity, BinarySensorEntity):
    """Binaerwert aus den lokal gelesenen Adapterdaten."""

    entity_description: GoCoaxInfoBinarySensorDescription

    def __init__(
        self,
        coordinator: GoCoaxCoordinator,
        mac: str,
        description: GoCoaxInfoBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator, mac, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        node = self.node
        return (
            super().available
            and node is not None
            and node.info is not None
            and self.entity_description.value_fn(node.info) is not None
        )

    @property
    def is_on(self) -> bool | None:
        node = self.node
        if node is None or node.info is None:
            return None
        return self.entity_description.value_fn(node.info)
