"""Polls runscaler and sends it requests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import Any

import aiohttp

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import exchange
from .api import APIError, ManagerClient
from .const import (
    CONF_API_TOKEN,
    CONF_API_URL,
    CONF_MANAGER_ID,
    CONF_EXCHANGE_DIR,
    CONF_HEALTH_URL,
    DOMAIN,
    EVENT_REQUEST_FINISHED,
    HEALTH_TIMEOUT,
    REQUEST_TIMEOUT,
    SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

API_FIELDS = {
    "min_runners": "minRunners",
    "max_runners": "maxRunners",
    "drain_timeout": "drainTimeout",
    "log_level": "logLevel",
}


async def async_fetch_health(session: aiohttp.ClientSession, url: str) -> dict[str, Any] | None:
    """GET /healthz; None when runscaler is down or answers something unexpected."""
    try:
        async with asyncio.timeout(HEALTH_TIMEOUT):
            async with session.get(url) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@dataclass
class RunscalerData:
    health: dict[str, Any] | None
    current: dict[str, Any] | None  # outbox/current-config.json
    result: dict[str, Any] | None  # outbox/result.json
    log_lines: list[str] = field(default_factory=list)

    @property
    def groups(self) -> list[dict[str, Any]]:
        groups = (self.health or {}).get("scale_sets")
        if not isinstance(groups, list):
            return []
        return [group for group in groups if isinstance(group, dict)]

    @property
    def disks(self) -> list[dict[str, Any]]:
        disks = (self.health or {}).get("disk")
        return [disk for disk in disks if isinstance(disk, dict)] if isinstance(disks, list) else []

    def total(self, key: str, section: str | None = None, default: int | None = None) -> int | None:
        """An absent section means unknown. Go omits some zero counters within a section."""
        values = []
        for group in self.groups:
            if group.get("state") == "missing":
                return None
            source = group.get(section) if section else group
            if not isinstance(source, dict):
                return None
            value = source.get(key, default)
            if type(value) is not int:
                return None
            values.append(value)
        return sum(values) if values else None

    def any_runtime(self, key: str) -> bool | None:
        """An old runner may omit the entire runtime section."""
        values = [group.get("runtime") for group in self.groups]
        values = [section.get(key) if isinstance(section, dict) else None for section in values]
        if True in values:
            return True
        return False if values and all(v is False for v in values) else None

    @property
    def ready(self) -> bool | None:
        groups = self.groups
        if not groups or any(group.get("state") == "missing" for group in groups):
            return None
        return all(group.get("ready") is True for group in groups)

    @property
    def last_error(self) -> str | None:
        for group in sorted(self.groups, key=lambda g: str(g.get("name"))):
            if error := group.get("last_error"):
                return str(error) if len(self.groups) == 1 else f"{group.get('name')}: {error}"
        return None


class RunscalerCoordinator(DataUpdateCoordinator[RunscalerData]):
    """Reads /healthz and the exchange directory every SCAN_INTERVAL."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=SCAN_INTERVAL
        )
        self._session = async_get_clientsession(hass)
        self.api = None
        self.grants: dict[str, Any] = {}
        self._revision: str | None = None
        self._snapshot: dict[str, Any] | None = None
        self._draft_original: dict[str, Any] = {}
        if CONF_API_URL in entry.data:
            self.api = ManagerClient(self._session, entry.data[CONF_API_URL], entry.data[CONF_API_TOKEN])
        else:
            self.health_url: str = entry.data[CONF_HEALTH_URL]
            self.exchange_dir = Path(entry.data[CONF_EXCHANGE_DIR])
        # Editable config as the user is changing it; sent only by apply_config().
        self.draft: dict[str, Any] | None = None
        self._draft_base: str | None = None  # writtenAt of the snapshot the draft started from
        self._pending: dict[str, Any] | None = None
        self.last_request: dict[str, Any] = {}

    def _read_files(self) -> tuple[dict | None, dict | None, list[str]]:
        return (
            exchange.read_current_config(self.exchange_dir),
            exchange.read_result(self.exchange_dir),
            exchange.tail_log(self.exchange_dir),
        )

    async def _async_setup(self) -> None:
        if self.api:
            try:
                self.grants = await self.api.capabilities()
            except APIError as err:
                raise UpdateFailed("Management service unavailable") from err
            if self.grants[CONF_MANAGER_ID] != self.config_entry.data[CONF_MANAGER_ID]:
                raise UpdateFailed("Unexpected manager identity")

    async def _async_read_api(self) -> RunscalerData:
        if not self.last_update_success:
            await self._async_setup()
            self._revision = None
        status, _ = await self.api.request("status")
        groups = status.get("scale_sets")
        if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
            raise UpdateFailed("Invalid management status")
        for group in groups:
            state = group.get("state")
            if state not in ("ready", "missing", "reconnecting"):
                raise UpdateFailed("Invalid group state")
            if state != "missing":
                group["ready"] = state == "ready"
        if groups and all(g["state"] != "missing" for g in groups):
            status["status"] = "ok" if all(g["ready"] for g in groups) else "degraded"

        actions = self.grants["actions"]
        revision = status.get("config_revision")
        if "config:read" in actions and not isinstance(revision, str):
            raise UpdateFailed("Missing management configuration revision")
        if self._snapshot is None or revision != self._revision:
            values = {}
            etag = None
            if "config:read" in actions:
                response, _ = await self.api.request("config")
                visible = response.get("config")
                if not isinstance(visible, dict) or response.get("revision") != revision:
                    raise UpdateFailed("Management configuration changed while reading")
                groups_config = visible.get("scale_sets", [])
                if not isinstance(groups_config, list) or any(not isinstance(g, dict) for g in groups_config):
                    raise UpdateFailed("Invalid group configuration")
                if len(groups_config) == 1:
                    values.update(groups_config[0])
                values.update({k: v for k, v in visible.items() if k in API_FIELDS})
            if "settings:read" in actions:
                desired, etag = await self.api.request("settings")
                if not etag:
                    raise UpdateFailed("Missing settings revision")
                values.update(desired)
            self._revision = revision
            if values or "config:read" in actions:
                config = {API_FIELDS[k]: v for k, v in values.items() if k in API_FIELDS and k in self.grants["fields"]}
                if "name" in values:
                    config["name"] = values["name"]
                self._snapshot = {"config": config, "writtenAt": etag or revision}
                if "settings:read" in actions and (self.draft is None or self.draft == self._draft_original):
                    self._reset_draft(self._snapshot)
        return RunscalerData(health=status, current=self._snapshot, result=None)

    def _reset_draft(self, current: dict[str, Any]) -> None:
        self.draft = dict(current["config"])
        self._draft_original = dict(self.draft)
        self._draft_base = current["writtenAt"]

    async def _async_update_data(self) -> RunscalerData:
        if self.api:
            try:
                return await self._async_read_api()
            except APIError as err:
                raise UpdateFailed("Management service unavailable") from err
        health = await async_fetch_health(self._session, self.health_url)
        current, result, lines = await self.hass.async_add_executor_job(self._read_files)
        if health is None and current is None:
            raise UpdateFailed(f"runscaler not reachable at {self.health_url} and no snapshot")
        data = RunscalerData(health=health, current=current, result=result, log_lines=lines)

        if current and current.get("writtenAt") != self._draft_base:
            self.draft = dict(current.get("config") or {})
            self._draft_base = current.get("writtenAt")
        self._track_request(result)
        return data

    def _track_request(self, result: dict[str, Any] | None) -> None:
        if self._pending is None:
            if not self.last_request and result:
                self.last_request = _from_result(result, kind=None)
            return
        if result and result.get("id") == self._pending["id"]:
            self._finish(_from_result(result, kind=self._pending["kind"]))
        elif dt_util.utcnow() - self._pending["sent_at"] > REQUEST_TIMEOUT:
            self._finish(
                {
                    "state": "timeout",
                    "id": self._pending["id"],
                    "kind": self._pending["kind"],
                    "error": "runscaler did not answer in time",
                    "finished_at": None,
                }
            )

    def _finish(self, outcome: dict[str, Any]) -> None:
        self._pending = None
        self.last_request = outcome
        self.hass.bus.async_fire(EVENT_REQUEST_FINISHED, {**outcome, "ok": outcome["state"] == "applied"})
        if outcome["state"] != "applied":
            persistent_notification.async_create(
                self.hass,
                f"Request {outcome['kind']} was {outcome['state']}: {outcome['error']}",
                title="Runscaler",
                notification_id=f"{DOMAIN}_request",
            )

    @property
    def pending_changes(self) -> bool:
        if not self.data or not self.data.current or self.draft is None:
            return False
        if self.api:
            return self.draft != self._draft_original
        return self.draft != self.data.current.get("config")

    def set_draft(self, key: str, value: Any) -> None:
        if self.draft is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_snapshot")
        self.draft[key] = value
        self.async_update_listeners()

    def discard_draft(self) -> None:
        if self.data and self.data.current:
            self._reset_draft(self.data.current)
        self.async_update_listeners()

    async def async_apply_config(self) -> None:
        if self.draft is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_snapshot")
        if error := exchange.validate_config(self.draft):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="invalid_config",
                translation_placeholders={"error": error},
            )
        await self._async_submit(exchange.new_request(exchange.KIND_CONFIG, config=self.draft))

    async def async_action(self, action: str) -> None:
        await self._async_submit(exchange.new_request(exchange.KIND_ACTION, action=action))

    async def _async_submit(self, request: dict[str, Any]) -> None:
        if self.api:
            raise HomeAssistantError("Action unavailable for this client")
        if self._pending is not None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="request_pending")
        try:
            await self.hass.async_add_executor_job(
                exchange.write_request, self.exchange_dir, request
            )
        except exchange.RequestPendingError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="request_pending"
            ) from err
        except OSError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._pending = {"id": request["id"], "kind": request["kind"], "sent_at": dt_util.utcnow()}
        self.last_request = {
            "state": "pending",
            "id": request["id"],
            "kind": request["kind"],
            "error": None,
            "finished_at": None,
        }
        self.async_update_listeners()


def _from_result(result: dict[str, Any], kind: str | None) -> dict[str, Any]:
    return {
        "state": "applied" if result.get("ok") else "rejected",
        "id": result.get("id"),
        "kind": kind,
        "error": result.get("error"),
        "finished_at": result.get("finishedAt"),
    }
