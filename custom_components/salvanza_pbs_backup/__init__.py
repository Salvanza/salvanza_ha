"""Salvanza PBS Backup: a Proxmox Backup Server location for Home Assistant backups."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_AUTH_ID,
    CONF_BACKUP_ID,
    CONF_DATASTORE,
    CONF_FINGERPRINT,
    CONF_HOST,
    CONF_NAMESPACE,
    CONF_PORT,
    CONF_SECRET,
    DATA_BACKUP_AGENT_LISTENERS,
    DOMAIN,
)
from .pbs_client import PbsAuthError, PbsClient, PbsConfig, PbsError

type PbsConfigEntry = ConfigEntry[PbsClient]


def config_from_entry(data: dict) -> PbsConfig:
    return PbsConfig(
        host=data[CONF_HOST],
        port=data[CONF_PORT],
        datastore=data[CONF_DATASTORE],
        auth_id=data[CONF_AUTH_ID],
        secret=data[CONF_SECRET],
        fingerprint=data.get(CONF_FINGERPRINT) or None,
        namespace=data.get(CONF_NAMESPACE, ""),
        backup_id=data[CONF_BACKUP_ID],
    )


async def async_setup_entry(hass: HomeAssistant, entry: PbsConfigEntry) -> bool:
    client = PbsClient(config_from_entry(entry.data), async_get_clientsession(hass))
    try:
        await client.test_connection()
    except PbsAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except (PbsError, OSError) as err:
        raise ConfigEntryNotReady(f"Cannot reach the Proxmox Backup Server: {err}") from err

    entry.runtime_data = client

    # Home Assistant deletes old backups itself (the "number of backups to keep" setting); a
    # token without Datastore.Prune cannot, so say so instead of failing quietly later.
    issue_id = f"no_prune_{entry.entry_id}"
    if await client.can_delete():
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    else:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="no_prune_right",
            translation_placeholders={"title": entry.title, "auth_id": client.cfg.auth_id},
        )

    def _notify_backup_listeners() -> None:
        for listener in hass.data.get(DATA_BACKUP_AGENT_LISTENERS, []):
            listener()

    on_state_change = getattr(entry, "async_on_state_change", None)
    if on_state_change is not None:
        entry.async_on_unload(on_state_change(_notify_backup_listeners))
    else:
        # Older Home Assistant has no state-change hook: tell the backup manager now, and again once
        # the entry has been unloaded (a moment later, when it no longer counts as loaded).
        _notify_backup_listeners()

        def _notify_once_unloaded() -> None:  # returns None: older Home Assistant awaits whatever it returns
            hass.loop.call_soon(_notify_backup_listeners)

        entry.async_on_unload(_notify_once_unloaded)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PbsConfigEntry) -> bool:
    ir.async_delete_issue(hass, DOMAIN, f"no_prune_{entry.entry_id}")
    return True
