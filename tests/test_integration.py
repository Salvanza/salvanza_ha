"""The integration inside a real Home Assistant test instance, talking to the fake PBS."""

from __future__ import annotations

import os

import pytest
from homeassistant import config_entries
from homeassistant.components.backup import AgentBackup, BackupAgentError, BackupNotFound
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.salvanza_pbs_backup import backup as agent_module
from custom_components.salvanza_pbs_backup import config_flow as flow_module
from custom_components.salvanza_pbs_backup.const import DOMAIN

CHUNK = 4 * 1024 * 1024


@pytest.fixture(autouse=True)
def initialise_backup(hass):
    """Home Assistant's own startup prepares the backup component's data on 2025.7 and later (the config flow
    needs it too, as the integration depends on `backup`): a test instance has to do the same."""
    try:
        try:
            from homeassistant.helpers.backup import async_initialize_backup
        except ImportError:
            from homeassistant.components.backup import async_initialize_backup

        async_initialize_backup(hass)
    except ImportError:
        pass  # this version has no such step
    except Exception:  # noqa: BLE001  (already initialised on this version)
        pass


@pytest.fixture(autouse=True)
def use_test_session(monkeypatch, http, hass):
    """The tests use their own aiohttp session (a plain one cannot resolve names under the test plugin)."""
    import custom_components.salvanza_pbs_backup as pkg

    for mod in (pkg, flow_module):
        monkeypatch.setattr(mod, "async_get_clientsession", lambda hass: http)
    # A client that refuses the self-signed certificate makes the fake server log a handshake
    # reset, which is expected here and not an error of the code under test.
    loop = hass.loop
    previous = loop.get_exception_handler()

    def handler(lp, context):
        if "incoming connection" in context.get("message", ""):
            return
        if previous:
            previous(lp, context)
        else:
            lp.default_exception_handler(context)

    loop.set_exception_handler(handler)
    yield
    loop.set_exception_handler(previous)


def entry_data(pbs, **kw):
    d = {
        "host": pbs.host, "port": pbs.port, "datastore": pbs.datastore, "namespace": "",
        "auth_id": pbs.token, "secret": pbs.secret, "fingerprint": pbs.fingerprint, "backup_id": "home",
    }
    d.update(kw)
    return d


async def setup_entry(hass: HomeAssistant, pbs, **kw) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(pbs, **kw), title="PBS test", unique_id=f"u{kw}")
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, "backup", {})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def make_backup(size: int, backup_id: str = "abcd1234") -> AgentBackup:
    return AgentBackup(
        addons=[], backup_id=backup_id, date="2026-11-09T02:00:00+00:00", database_included=True,
        extra_metadata={"instance_id": "x"}, folders=[], homeassistant_included=True,
        homeassistant_version="2026.11.0", name="Automatic backup", protected=False, size=size,
    )


async def stream_of(data: bytes):
    for i in range(0, len(data), 900_000):
        yield data[i : i + 900_000]


async def agent_for(hass: HomeAssistant, entry):
    agents = await agent_module.async_get_backup_agents(hass)
    return next(a for a in agents if a.unique_id == entry.entry_id)


# ---- config flow --------------------------------------------------------------


async def test_flow_pins_a_self_signed_certificate(hass: HomeAssistant, pbs):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    d = entry_data(pbs)
    d.pop("fingerprint")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], d)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "fingerprint"
    assert result["description_placeholders"]["fingerprint"] == pbs.fingerprint
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["fingerprint"] == pbs.fingerprint
    assert result["data"]["backup_id"] == "home"


async def test_flow_wrong_token_is_reported(hass: HomeAssistant, pbs):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    d = entry_data(pbs, secret="wrong")
    d.pop("fingerprint")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], d)
    assert result["step_id"] == "fingerprint"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_flow_server_not_reachable(hass: HomeAssistant, pbs):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    d = entry_data(pbs, port=1)
    d.pop("fingerprint")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], d)
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "cannot_connect"}


async def test_flow_same_datastore_twice_is_refused(hass: HomeAssistant, pbs):
    await setup_entry(hass, pbs)
    MockConfigEntry(
        domain=DOMAIN, data=entry_data(pbs), unique_id=f"{pbs.host}:{pbs.port}/{pbs.datastore}//home"
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    d = entry_data(pbs)
    d.pop("fingerprint")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], d)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


# ---- setup --------------------------------------------------------------------


async def test_setup_loads(hass: HomeAssistant, pbs):
    entry = await setup_entry(hass, pbs)
    assert entry.state is ConfigEntryState.LOADED


async def test_setup_bad_token_starts_reauth_state(hass: HomeAssistant, pbs):
    entry = await setup_entry(hass, pbs, secret="wrong")
    assert entry.state is ConfigEntryState.SETUP_ERROR


async def test_setup_unreachable_retries(hass: HomeAssistant, pbs):
    entry = await setup_entry(hass, pbs, port=1)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_repair_issue_when_the_token_cannot_delete(hass: HomeAssistant, pbs):
    from homeassistant.helpers import issue_registry as ir

    pbs.allow_delete = False
    entry = await setup_entry(hass, pbs)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"no_prune_{entry.entry_id}") is not None
    await hass.config_entries.async_unload(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"no_prune_{entry.entry_id}") is None
    pbs.allow_delete = True
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"no_prune_{entry.entry_id}") is None


async def test_reauth_with_a_new_token(hass: HomeAssistant, pbs):
    entry = await setup_entry(hass, pbs, secret="wrong")
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = [f for f in hass.config_entries.flow.async_progress() if f["context"].get("source") == "reauth"]
    assert flows, "setup with a refused token must start a re-authentication flow"
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"auth_id": pbs.token, "secret": "wrong-again"}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"auth_id": pbs.token, "secret": pbs.secret}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_the_address(hass: HomeAssistant, pbs):
    entry = await setup_entry(hass, pbs)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "port": pbs.port, "auth_id": pbs.token, "secret": pbs.secret}
    )
    # the test server has a self-signed certificate: the pinned certificate path is taken. (The address is a literal
    # IPv4 one: a name such as "localhost" can resolve to IPv6 first, where the test server is not listening, and the
    # test instance refuses other names.)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "fingerprint"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "127.0.0.1"


async def test_diagnostics_hide_secrets(hass: HomeAssistant, pbs):
    from custom_components.salvanza_pbs_backup.diagnostics import async_get_config_entry_diagnostics

    entry = await setup_entry(hass, pbs)
    out = await async_get_config_entry_diagnostics(hass, entry)
    text = str(out)
    assert pbs.secret not in text and pbs.token not in text
    assert out["snapshots"] == 0 and out["can_delete"] is True


# ---- the backup agent -----------------------------------------------------------


async def test_agent_upload_list_download_delete(hass: HomeAssistant, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    data = os.urandom(CHUNK + 777)
    backup = make_backup(len(data))
    progress = []

    async def open_stream():
        return stream_of(data)

    await agent.async_upload_backup(open_stream=open_stream, backup=backup, on_progress=lambda **kw: progress.append(kw["bytes_uploaded"]))
    assert progress and progress[-1] == len(data)
    assert pbs.snapshots[0].notes.startswith("Home Assistant 2026.11.0 backup")

    listed = await agent.async_list_backups()
    assert [b.backup_id for b in listed] == ["abcd1234"]
    assert (await agent.async_get_backup("abcd1234")).size == len(data)

    out = bytearray()
    async for part in await agent.async_download_backup("abcd1234"):
        out.extend(part)
    assert bytes(out) == data

    await agent.async_delete_backup("abcd1234")
    assert pbs.snapshots == []
    assert await agent.async_list_backups() == []
    with pytest.raises(BackupNotFound):
        await agent.async_get_backup("abcd1234")
    with pytest.raises(BackupNotFound):
        await agent.async_delete_backup("abcd1234")


async def test_agent_delete_without_prune_right_explains(hass: HomeAssistant, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    data = os.urandom(5000)

    async def open_stream():
        return stream_of(data)

    await agent.async_upload_backup(open_stream=open_stream, backup=make_backup(len(data)), on_progress=lambda **kw: None)
    pbs.allow_delete = False
    with pytest.raises(BackupAgentError, match="Prune"):
        await agent.async_delete_backup("abcd1234")
    assert len(pbs.snapshots) == 1


async def test_agent_upload_failure_is_an_agent_error(hass: HomeAssistant, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    pbs.drop_after_chunks = 0
    data = os.urandom(CHUNK * 2)

    async def open_stream():
        return stream_of(data)

    with pytest.raises(BackupAgentError):
        await agent.async_upload_backup(open_stream=open_stream, backup=make_backup(len(data)), on_progress=lambda **kw: None)
    assert pbs.snapshots == []


async def test_agent_ignores_snapshots_it_did_not_write(hass: HomeAssistant, pbs):
    from fake_pbs import Snapshot

    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    pbs.snapshots.append(Snapshot("home", 1234, {"other.pxar.didx": b"x"}))
    assert await agent.async_list_backups() == []
