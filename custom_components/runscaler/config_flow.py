"""Configure an exchange directory or a verified management connection."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from . import exchange
from .api import APIError, ManagerClient
from .const import (
    CONF_API_TOKEN,
    CONF_API_URL,
    CONF_EXCHANGE_DIR,
    CONF_HEALTH_URL,
    CONF_MANAGER_ID,
    DEFAULT_EXCHANGE_DIR,
    DEFAULT_HEALTH_URL,
    DOMAIN,
)
from .coordinator import async_fetch_health

_SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class RunscalerConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._configure("user", user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._configure("reconfigure", user_input)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors = {}
        if user_input is not None:
            try:
                api = ManagerClient(async_get_clientsession(self.hass), entry.data[CONF_API_URL], user_input[CONF_API_TOKEN])
                caps = await api.capabilities()
                if "status:read" not in caps["actions"]:
                    raise APIError(403)
                await api.request("status")
            except ConfigEntryAuthFailed:
                errors["base"] = "invalid_auth"
            except APIError:
                errors["base"] = "cannot_connect"
            else:
                if caps[CONF_MANAGER_ID] != entry.data[CONF_MANAGER_ID]:
                    return self.async_abort(reason="wrong_manager")
                return self.async_update_reload_and_abort(entry, data_updates={CONF_API_TOKEN: user_input[CONF_API_TOKEN]})
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=vol.Schema({vol.Required(CONF_API_TOKEN): _SECRET}), errors=errors
        )

    async def _configure(self, step: str, values: dict[str, Any] | None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry() if step == "reconfigure" else None
        if entry and hasattr(entry, "runtime_data") and entry.runtime_data.operation_pending:
            return self.async_abort(reason="operation_pending")
        errors = {}
        if values is not None:
            url = values.get(CONF_API_URL, "").strip()
            token = values.get(CONF_API_TOKEN, "")
            session = async_get_clientsession(self.hass)
            if url or token:
                try:
                    api = ManagerClient(session, url, token)
                    caps = await api.capabilities()
                    if "status:read" not in caps["actions"]:
                        raise APIError(403)
                    await api.request("status")
                except ConfigEntryAuthFailed:
                    errors["base"] = "invalid_auth"
                except APIError as err:
                    errors["base"] = "forbidden" if err.status == 403 else "cannot_connect"
                else:
                    uid = caps[CONF_MANAGER_ID]
                    if entry and entry.data.get(CONF_MANAGER_ID, uid) != uid:
                        return self.async_abort(reason="wrong_manager")
                    data = {CONF_API_URL: url.rstrip("/"), CONF_API_TOKEN: token, CONF_MANAGER_ID: uid}
                    title = "Runscaler"
            else:
                uid = values.get(CONF_EXCHANGE_DIR) or DEFAULT_EXCHANGE_DIR
                data = {CONF_HEALTH_URL: values.get(CONF_HEALTH_URL) or DEFAULT_HEALTH_URL, CONF_EXCHANGE_DIR: uid}
                health = await async_fetch_health(session, data[CONF_HEALTH_URL])
                current = await self.hass.async_add_executor_job(exchange.read_current_config, Path(uid))
                if health is None:
                    errors["base"] = "cannot_connect"
                elif current is None:
                    errors["base"] = "no_snapshot"
                else:
                    title = (current.get("config") or {}).get("name") or "Runscaler"
            if not errors:
                await self.async_set_unique_id(uid)
                if entry:
                    if any(other.unique_id == uid and other.entry_id != entry.entry_id for other in self._async_current_entries()):
                        return self.async_abort(reason="already_configured")
                    return self.async_update_reload_and_abort(entry, data=data, unique_id=uid)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=title, data=data)

        defaults = values or (entry.data if entry else {})
        schema = vol.Schema({
            vol.Optional(CONF_API_URL, default=defaults.get(CONF_API_URL, "")): str,
            vol.Optional(CONF_API_TOKEN): _SECRET,
            vol.Optional(CONF_HEALTH_URL, default=defaults.get(CONF_HEALTH_URL, DEFAULT_HEALTH_URL)): str,
            vol.Optional(CONF_EXCHANGE_DIR, default=defaults.get(CONF_EXCHANGE_DIR, DEFAULT_EXCHANGE_DIR)): str,
        })
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors)
