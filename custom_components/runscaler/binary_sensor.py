"""Binary sensors: reachable, connected to GitHub, unsaved config changes."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import RunscalerConfigEntry
from .coordinator import RunscalerCoordinator
from .entity import RunscalerEntity

REACHABLE = BinarySensorEntityDescription(
    key="reachable", translation_key="reachable", device_class=BinarySensorDeviceClass.CONNECTIVITY
)
CONNECTED = BinarySensorEntityDescription(
    key="connected", translation_key="connected", device_class=BinarySensorDeviceClass.CONNECTIVITY
)
PENDING_CHANGES = BinarySensorEntityDescription(
    key="pending_changes", translation_key="pending_changes"
)


HEALTH_FLAGS = tuple(
    BinarySensorEntityDescription(key=key, translation_key=key)
    for key in ("waiting_for_capacity", "draining", "degraded", "cache_ready", "cache_degraded")
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RunscalerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        RunscalerBinarySensor(coordinator, d) for d in (REACHABLE, CONNECTED, PENDING_CHANGES, *HEALTH_FLAGS)
    )


class RunscalerBinarySensor(RunscalerEntity, BinarySensorEntity):
    def __init__(self, coordinator: RunscalerCoordinator, description: BinarySensorEntityDescription) -> None:
        super().__init__(coordinator, description, Platform.BINARY_SENSOR)

    @property
    def available(self) -> bool:
        if self.entity_description.key not in (REACHABLE.key, PENDING_CHANGES.key):
            return super().available and self.coordinator.data.health is not None
        return super().available

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data
        match self.entity_description.key:
            case "reachable":
                return data.health is not None
            case "connected":
                return data.ready
            case "waiting_for_capacity" | "draining" | "degraded" as key:
                return data.any_runtime(key)
            case "cache_ready" | "cache_degraded" as key:
                cache = (data.health or {}).get("cache") or {}
                if not cache.get("enabled"):
                    return None
                return cache.get("ready") if key == "cache_ready" else cache.get("degraded", False)
        return self.coordinator.pending_changes
