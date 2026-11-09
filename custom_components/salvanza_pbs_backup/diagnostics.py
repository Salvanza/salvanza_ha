"""Diagnostics: the settings with secrets removed, and whether the server answers."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import PbsConfigEntry
from .pbs_client import PbsError

TO_REDACT = {"secret", "auth_id", "host", "fingerprint"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: PbsConfigEntry) -> dict[str, Any]:
    client = entry.runtime_data
    out: dict[str, Any] = {"entry": async_redact_data(dict(entry.data), TO_REDACT)}
    try:
        snaps = await client.list_snapshots()
        out["snapshots"] = len(snaps)
        out["can_delete"] = await client.can_delete()
    except PbsError as err:
        out["error"] = type(err).__name__
    return out
