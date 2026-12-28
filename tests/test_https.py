"""HTTPS-only entries and credential handling."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import ssl
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.helpers import entity_registry as er
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.runscaler.const import EVENT_REQUEST_FINISHED
from custom_components.runscaler.api import APIError, ManagerClient
from custom_components.runscaler.const import CONF_API_TOKEN, CONF_API_URL, CONF_MANAGER_ID, DOMAIN
from custom_components.runscaler.const import CONF_HEALTH_URL, CONF_EXCHANGE_DIR

from .conftest import HEALTH, HEALTH_URL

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


async def test_switch_connection_in_place(hass, aioclient_mock, exchange_dir):
    files = {CONF_HEALTH_URL: HEALTH_URL, CONF_EXCHANGE_DIR: str(exchange_dir)}
    entry = MockConfigEntry(domain=DOMAIN, data=files, unique_id=str(exchange_dir))
    entry.add_to_hass(hass)
    aioclient_mock.get(HEALTH_URL, json=HEALTH)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    entity = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_busy_runners")
    assert entity and hass.states.get(entity).state == "0"

    async def switch(data):
        flow = await entry.start_reconfigure_flow(hass)
        assert flow["step_id"] == "reconfigure"
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], data)
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        assert len(hass.config_entries.async_entries(DOMAIN)) == 1
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_busy_runners") == entity

    aioclient_mock.get(BASE + "capabilities", json=CAPS)
    aioclient_mock.get(BASE + "status", json=STATUS)
    await switch({CONF_API_URL: URL, CONF_API_TOKEN: ENTRY[CONF_API_TOKEN]})
    assert hass.states.get(entity).state == "2"
    assert CONF_EXCHANGE_DIR not in entry.data
    await switch({**files, CONF_API_URL: ""})
    assert hass.states.get(entity).state == "0"
    assert CONF_API_TOKEN not in entry.data
    assert CONF_API_URL not in entry.data


async def test_grants_are_refreshed_on_reconnect(hass, aioclient_mock):
    caps = {**CAPS, "actions": ["status:read", "restart"], "groups": ["*"]}
    entry = await _https_entry(hass, aioclient_mock, caps, STATUS)
    c = entry.runtime_data
    assert c.can_press("restart")
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "status", status=503, headers={"Retry-After": "45"})
    await c.async_refresh()
    assert not c.last_update_success
    assert not c.can_press("restart")
    count = aioclient_mock.call_count
    await c.async_refresh()
    assert aioclient_mock.call_count == count
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "capabilities", json=CAPS)
    aioclient_mock.get(BASE + "status", json=STATUS)
    c._next_check = 0
    await c.async_refresh()
    assert c.last_update_success
    assert not c.can_press("restart")
    assert len(c.data.groups) == 1


async def test_revoked_token_never_sends_files(hass, aioclient_mock):
    entry = await _https_entry(hass, aioclient_mock, CAPS, STATUS)
    aioclient_mock.clear_requests()
    aioclient_mock.get(BASE + "status", status=401)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert not entry.runtime_data.last_update_success
    assert aioclient_mock.call_count == 1
    assert entry.data == ENTRY
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["context"]["source"] == "reauth"


async def test_reject_untrusted_certificate_before_sending_token(hass, tmp_path, socket_enabled):
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .sign(key, algorithm=None)
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "private.pem"

    def prepare_tls():
        cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        return context

    connected = []

    class Probe(BaseHTTPRequestHandler):
        def do_GET(self):
            connected.append(True)
            self.send_error(403)

    def start_probe():
        server = HTTPServer(("127.0.0.1", 0), Probe)
        server.timeout = 4
        server.socket = prepare_tls().wrap_socket(server.socket, server_side=True)
        return server

    with await hass.async_add_executor_job(start_probe) as server:
        waiting = hass.async_add_executor_job(server.handle_request)
        port = server.server_port
        api = ManagerClient(async_get_clientsession(hass), f"https://127.0.0.1:{port}", ENTRY[CONF_API_TOKEN])
        with pytest.raises(APIError) as failure:
            await api.capabilities()
        await waiting
        assert not connected
        assert ENTRY[CONF_API_TOKEN] not in str(failure.value)


async def test_reauth_rejects_a_different_server(hass, aioclient_mock):
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY, unique_id=IDENTITY)
    entry.add_to_hass(hass)
    flow = await entry.start_reauth_flow(hass)
    aioclient_mock.get(BASE + "capabilities", json={**CAPS, CONF_MANAGER_ID: str(uuid4())})
    aioclient_mock.get(BASE + "status", json=STATUS)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_API_TOKEN: "other"})
    assert result["reason"] == "wrong_manager"
    assert entry.data == ENTRY
