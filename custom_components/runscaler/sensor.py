"""Sensors from /healthz, the log and the last request."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util, slugify

from . import RunscalerConfigEntry
from .coordinator import RunscalerCoordinator, RunscalerData
from .entity import RunscalerEntity

MAX_STATE = 255


def _disk_free(data: RunscalerData) -> StateType:
    return min(
        (d["free_percent"] for d in data.disks if isinstance(d.get("free_percent"), (int, float))),
        default=None,
    )


def _next_retry(data: RunscalerData) -> datetime | None:
    times = []
    for group in data.groups:
        raw = (group.get("runtime") or {}).get("next_retry_at")
        if isinstance(raw, str) and (stamp := dt_util.parse_datetime(raw)) and stamp.tzinfo:
            times.append(stamp)
    return min(times, default=None)


def _clip(value: Any) -> StateType:
    return str(value)[:MAX_STATE] if value else None


@dataclass(frozen=True, kw_only=True)
class RunscalerSensorDescription(SensorEntityDescription):
    value_fn: Callable[[RunscalerData], StateType | datetime]
    needs_health: bool = True


def _failure_reason(data: RunscalerData) -> StateType:
    failures = [(g.get("runtime") or {}).get("last_failure") for g in data.groups]
    latest = max(
        (f for f in failures if isinstance(f, dict) and f.get("timestamp")),
        key=lambda f: f["timestamp"],
        default={},
    )
    return _clip(latest.get("reason"))


SENSORS = (
    RunscalerSensorDescription(
        key="capacity_in_use",
        translation_key="capacity_in_use",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: ((d.health or {}).get("capacity") or {}).get("in_use"),
    ),
    RunscalerSensorDescription(
        key="capacity_limit",
        translation_key="capacity_limit",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: ((d.health or {}).get("capacity") or {}).get("limit"),
    ),
    RunscalerSensorDescription(
        key="desired_runners",
        translation_key="desired_runners",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("desired_runners", "metrics"),
    ),
    RunscalerSensorDescription(
        key="busy_runners",
        translation_key="busy_runners",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("busy", default=0),
    ),
    RunscalerSensorDescription(
        key="provisioning_runners",
        translation_key="provisioning_runners",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("provisioning", default=0),
    ),
    RunscalerSensorDescription(
        key="removing_runners",
        translation_key="removing_runners",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("removing", default=0),
    ),
    RunscalerSensorDescription(
        key="available_jobs",
        translation_key="available_jobs",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("available_jobs", "metrics", 0),
    ),
    RunscalerSensorDescription(
        key="consecutive_start_failures",
        translation_key="consecutive_start_failures",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("consecutive_start_failures", "runtime"),
    ),
    RunscalerSensorDescription(
        key="cache_entries",
        translation_key="cache_entries",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: ((d.health or {}).get("cache") or {}).get("entries"),
    ),
    RunscalerSensorDescription(
        key="next_retry",
        translation_key="next_retry",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_next_retry,
    ),
    RunscalerSensorDescription(
        key="cache_bytes",
        translation_key="cache_bytes",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement="B",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: ((d.health or {}).get("cache") or {}).get("bytes"),
    ),
    RunscalerSensorDescription(
        key="last_failure_reason",
        translation_key="last_failure_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_failure_reason,
    ),
    RunscalerSensorDescription(
        key="status", translation_key="status", value_fn=lambda d: (d.health or {}).get("status")
    ),
    # busy stays 0 while a job runs; assigned/running jobs are the live signal.
    RunscalerSensorDescription(
        key="assigned_jobs",
        translation_key="assigned_jobs",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("assigned_jobs", "metrics", 0),
    ),
    RunscalerSensorDescription(
        key="running_jobs",
        translation_key="running_jobs",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("running_jobs", "metrics", 0),
    ),
    RunscalerSensorDescription(
        key="idle_runners",
        translation_key="idle_runners",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.total("idle", default=0),
    ),
    # These reset when runscaler restarts; total_increasing treats that as a reset.
    RunscalerSensorDescription(
        key="jobs_started",
        translation_key="jobs_started",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: d.total("jobs_started", "metrics"),
    ),
    RunscalerSensorDescription(
        key="jobs_completed",
        translation_key="jobs_completed",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: d.total("jobs_completed", "metrics"),
    ),
    RunscalerSensorDescription(
        key="disk_free",
        translation_key="disk_free",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_disk_free,
    ),
    RunscalerSensorDescription(
        key="last_error",
        translation_key="last_error",
        value_fn=lambda d: _clip(d.last_error),
    ),
    RunscalerSensorDescription(
        key="version",
        translation_key="version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (d.health or {}).get("version"),
    ),
    RunscalerSensorDescription(
        key="last_log_line",
        translation_key="last_log_line",
        needs_health=False,
        value_fn=lambda d: _clip(d.log_lines[-1] if d.log_lines else None),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RunscalerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [RunscalerSensor(coordinator, d) for d in SENSORS]
    entities.append(LastRequestSensor(coordinator))
    async_add_entities(entities)
    known: set[tuple[str, str]] = set()

    @callback
    def discover() -> None:
        """Discover optional resources on the same poll, including after startup outages."""
        new = []
        for kind, rows, field in (
            ("group", coordinator.data.groups, "name"),
            ("disk", coordinator.data.disks, "filesystem"),
        ):
            for row in rows:
                name = row.get(field)
                if not isinstance(name, str) or not name or (kind, name) in known:
                    continue
                known.add((kind, name))
                new.append(ResourceSensor(coordinator, kind, name))
        if new:
            async_add_entities(new)

    discover()
    entry.async_on_unload(coordinator.async_add_listener(discover))


class ResourceSensor(RunscalerEntity, SensorEntity):
    """One stable status per scale set or filesystem, independent of array order."""

    def __init__(self, coordinator: RunscalerCoordinator, kind: str, name: str) -> None:
        self.kind = kind
        self.resource = name
        self._attr_translation_placeholders = {"resource": name}
        description = SensorEntityDescription(
            key=f"{kind}_{name.encode().hex()}",
            translation_key=f"{kind}_status",
            native_unit_of_measurement=PERCENTAGE if kind == "disk" else None,
            state_class=SensorStateClass.MEASUREMENT if kind == "disk" else None,
        )
        super().__init__(coordinator, description, Platform.SENSOR)
        self.entity_id = f"sensor.runscaler_{slugify(f'{kind}_{name}')}"

    @property
    def row(self) -> dict[str, Any] | None:
        data = self.coordinator.data
        if self.kind == "disk":
            return next((d for d in data.disks if d.get("filesystem") == self.resource), None)
        return next((g for g in data.groups if g.get("name") == self.resource), None)

    @property
    def available(self) -> bool:
        return super().available and self.row is not None

    @property
    def native_value(self) -> StateType:
        row = self.row or {}
        if self.kind == "disk":
            return row.get("free_percent")
        if row.get("state") == "missing":
            return None
        runtime = row.get("runtime") or {}
        if runtime.get("draining"):
            return "draining"
        if runtime.get("degraded"):
            return "degraded"
        if runtime.get("waiting_for_capacity"):
            return "waiting"
        return "ready" if row.get("ready") else "not_ready"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        row = self.row or {}
        if self.kind == "disk":
            return {field: row.get(field) for field in ("filesystem", "free_bytes", "total_bytes")}
        return {
            **{k: row[k] for k in ("name", "state", "ready", "idle", "busy", "provisioning", "removing", "last_connected") if k in row},
            **(row.get("metrics") or {}),
            **(row.get("runtime") or {}),
        }


class RunscalerSensor(RunscalerEntity, SensorEntity):
    entity_description: RunscalerSensorDescription
    # The log tail would bloat the recorder database.
    _unrecorded_attributes = frozenset({"lines"})

    def __init__(self, coordinator: RunscalerCoordinator, description: RunscalerSensorDescription) -> None:
        super().__init__(coordinator, description, Platform.SENSOR)

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        return not self.entity_description.needs_health or self.coordinator.data.health is not None

    @property
    def native_value(self) -> StateType | datetime:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.key == "last_log_line":
            return {"lines": self.coordinator.data.log_lines}
        return None


class LastRequestSensor(RunscalerEntity, SensorEntity):
    def __init__(self, coordinator: RunscalerCoordinator) -> None:
        super().__init__(
            coordinator,
            SensorEntityDescription(
                key="last_request",
                translation_key="last_request",
                device_class=SensorDeviceClass.ENUM,
                options=["pending", "applied", "rejected", "timeout", "queued", "running", "indeterminate"],
            ),
            Platform.SENSOR,
        )

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    @property
    def native_value(self) -> StateType:
        return self.coordinator.last_request.get("state")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        r = self.coordinator.last_request
        return {k: r.get(k) for k in ("id", "kind", "error", "finished_at")}
