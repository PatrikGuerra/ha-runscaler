"""HTTPS-only entries and credential handling."""

from uuid import uuid4

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.runscaler.api import APIError, ManagerClient
from custom_components.runscaler.const import CONF_API_TOKEN, CONF_API_URL, CONF_MANAGER_ID, DOMAIN

URL = "https://manager.example:8443"
BASE = URL + "/api/v2/"
IDENTITY = str(uuid4())
ENTRY = {CONF_API_URL: URL, CONF_API_TOKEN: "test-credential", CONF_MANAGER_ID: IDENTITY}
CAPS = {"api_version": "v2", "manager_id": IDENTITY, "actions": ["status:read"], "groups": ["alpha"], "fields": []}
STATUS = {"scale_sets": [{"name": "alpha", "state": "ready", "idle": 0, "busy": 2}]}


@pytest.mark.parametrize("url", ["http://plain", "https://user@host", "https://host?token=bad", "https://host/#fragment"])
async def test_rejects_unsafe_urls(hass, url):
    with pytest.raises(APIError):
        ManagerClient(async_get_clientsession(hass), url, "private")


async def test_auth_and_redirects(hass, aioclient_mock):
    api = ManagerClient(async_get_clientsession(hass), URL, ENTRY[CONF_API_TOKEN])
    aioclient_mock.get(BASE + "capabilities", status=401)
    with pytest.raises(ConfigEntryAuthFailed):
        await api.capabilities()
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "status", status=302, headers={"Location": "https://other.example/"})
    with pytest.raises(APIError, match="302"):
        await api.request("status")
    assert aioclient_mock.call_count == 1


async def test_setup_https(hass, aioclient_mock):
    aioclient_mock.get(BASE + "capabilities", json=CAPS)
    aioclient_mock.get(BASE + "status", json=STATUS)
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    response = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_API_URL: URL, CONF_API_TOKEN: ENTRY[CONF_API_TOKEN]}
    )
    assert response["type"] is FlowResultType.CREATE_ENTRY
    assert response["data"] == ENTRY
    await hass.async_block_till_done()
    entry = response["result"]
    assert entry.unique_id == IDENTITY
    assert entry.runtime_data.data.groups[0]["busy"] == 2
    assert entry.runtime_data.data.current is None


async def test_reauth_preserves_identity(hass, aioclient_mock):
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY, unique_id=IDENTITY)
    entry.add_to_hass(hass)
    flow = await entry.start_reauth_flow(hass)
    assert flow["step_id"] == "reauth_confirm"
    aioclient_mock.get(BASE + "capabilities", json=CAPS)
    aioclient_mock.get(BASE + "status", json=STATUS)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_API_TOKEN: "replacement"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_API_TOKEN] == "replacement"
    assert entry.unique_id == IDENTITY
