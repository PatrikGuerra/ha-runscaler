"""HTTPS-only entries and credential handling."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.runscaler.const import EVENT_REQUEST_FINISHED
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


FIXTURE = json.loads((Path(__file__).parent / "fixtures/management-v2.json").read_text(encoding="utf-8"))


async def _https_entry(hass, aioclient_mock, caps, status):
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY, unique_id=IDENTITY)
    entry.add_to_hass(hass)
    aioclient_mock.get(BASE + "capabilities", json=caps)
    aioclient_mock.get(BASE + "status", json=status)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_contract_revision_and_missing_group(hass, aioclient_mock):
    caps = {**CAPS, "actions": ["status:read", "config:read"], "fields": ["min_runners"], "groups": ["alpha", "beta", "pending"]}
    status = {**FIXTURE["status"], "config_revision": "a" * 64}
    aioclient_mock.get(BASE + "config", json={"config": FIXTURE["config"], "revision": "a" * 64})
    entry = await _https_entry(hass, aioclient_mock, caps, status)
    c = entry.runtime_data
    assert c.data.ready is None
    assert c.data.total("busy", default=0) is None
    assert c.data.groups[1]["ready"] is False
    assert c.data.groups[0]["idle"] == 0
    previous = aioclient_mock.call_count
    await c.async_refresh()
    assert aioclient_mock.call_count == previous + 1


async def test_revision_retains_automatic_standby_and_zero(hass, aioclient_mock):
    caps = {**CAPS, "actions": ["status:read", "config:read"], "fields": ["min_runners"]}
    aioclient_mock.get(BASE + "config", json={"config": {"scale_sets": [FIXTURE["config"]["scale_sets"][0]]}, "revision": "a" * 64})
    entry = await _https_entry(hass, aioclient_mock, caps, {**STATUS, "config_revision": "a" * 64})
    c = entry.runtime_data
    assert c.data.current["config"]["minRunners"] == "auto"
    assert c.data.total("idle", default=0) == 0
    assert c.data.ready is True
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "status", json={**STATUS, "config_revision": "b" * 64})
    aioclient_mock.get(BASE + "config", json={"config": {"scale_sets": [{"name": "alpha", "min_runners": 0}]}, "revision": "b" * 64})
    await c.async_refresh()
    assert c.data.current["config"]["minRunners"] == 0
    assert not c.pending_changes


async def test_large_response_is_rejected(hass, aioclient_mock):
    api = ManagerClient(async_get_clientsession(hass), URL, "credential")
    aioclient_mock.get(BASE + "status", text=" " * (1024 * 1024) + "{}")
    with pytest.raises(APIError):
        await api.request("status")


async def test_read_only_has_no_controls(hass, aioclient_mock):
    entry = await _https_entry(hass, aioclient_mock, CAPS, STATUS)
    coordinator = entry.runtime_data
    assert not coordinator.can_press("restart")
    assert not coordinator.can_edit("maxRunners")
    assert hass.states.get("button.runscaler_restart") is None
    with pytest.raises(HomeAssistantError):
        await coordinator.async_action("restart")
    assert all(str(call[1]).startswith(BASE) for call in aioclient_mock.mock_calls)


async def test_accepted_restart_survives_reload(hass, aioclient_mock):
    caps = {**CAPS, "actions": ["status:read", "restart"], "groups": ["*"]}
    entry = await _https_entry(hass, aioclient_mock, caps, STATUS)
    coordinator = entry.runtime_data
    events = []
    hass.bus.async_listen(EVENT_REQUEST_FINISHED, events.append)
    operation_id = str(uuid4())
    aioclient_mock.post(BASE + "actions/restart", status=202, json={"id": operation_id, "state": "queued"})
    with pytest.raises(HomeAssistantError) as confirm:
        await coordinator.async_action("restart")
    assert confirm.value.translation_key == "confirm_restart"
    await coordinator.async_action("restart")
    assert coordinator.last_request["state"] == "queued"
    assert not events
    aioclient_mock.get(BASE + "operations/" + operation_id, json={"id": operation_id, "state": "draining"})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.last_request["state"] == "running"
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "operations/" + operation_id, json={"id": operation_id, "state": "succeeded"})
    aioclient_mock.get(BASE + "status", json=STATUS)
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0].data["id"] == operation_id
    assert events[0].data["ok"]
    assert not coordinator.operation_pending


async def test_settings_etag_and_stale_draft(hass, aioclient_mock):
    caps = {**CAPS, "actions": ["status:read", "settings:read", "settings:write", "restart"],
            "groups": ["*"], "fields": ["min_runners", "max_runners"]}
    aioclient_mock.get(BASE + "settings", json={"min_runners": "auto", "max_runners": 1}, headers={"ETag": '"one"'})
    entry = await _https_entry(hass, aioclient_mock, caps, STATUS)
    c = entry.runtime_data
    assert c.can_edit("maxRunners") and not c.can_edit("logLevel")
    c.set_draft("maxRunners", 2)
    aioclient_mock.patch(BASE + "settings", status=412)
    with pytest.raises(HomeAssistantError) as stale:
        await c.async_apply_config()
    assert stale.value.translation_key == "stale_config"
    assert c.draft["maxRunners"] == 2
    assert not c.operation_pending
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "status", json=STATUS)
    aioclient_mock.get(BASE + "settings", json={"min_runners": 0, "max_runners": 1}, headers={"ETag": '"two"'})
    await c.async_refresh()
    assert c.draft["minRunners"] == "auto"
    with pytest.raises(HomeAssistantError):
        await c.async_apply_config()
    c.discard_draft()
    assert c.draft["minRunners"] == 0
    c.set_draft("maxRunners", 2)
    aioclient_mock.patch(BASE + "settings", status=202, json={"id": str(uuid4()), "state": "queued"})
    await c.async_apply_config()
    method, url, payload, headers = aioclient_mock.mock_calls[-1][:4]
    assert method == "PATCH"
    assert payload == {"max_runners": 2}
    assert headers["If-Match"] == '"two"'
    assert headers["Idempotency-Key"]
    assert not c.can_press("restart")


async def test_permission_failure_never_falls_back(hass, aioclient_mock):
    caps = {**CAPS, "actions": ["status:read", "restart"], "groups": ["*"]}
    entry = await _https_entry(hass, aioclient_mock, caps, STATUS)
    c = entry.runtime_data
    with pytest.raises(HomeAssistantError):
        await c.async_action("restart")
    aioclient_mock.post(BASE + "actions/restart", status=403)
    with pytest.raises(HomeAssistantError) as denied:
        await c.async_action("restart")
    assert denied.value.translation_key == "permission_denied"
    assert not c.can_press("restart")
    assert not hasattr(c, "exchange_dir")
