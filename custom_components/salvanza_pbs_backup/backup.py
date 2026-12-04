"""Backup agent: Home Assistant backups stored as snapshots on a Proxmox Backup Server."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import TYPE_CHECKING, Any

from homeassistant.components.backup import (
    AgentBackup,
    BackupAgent,
    BackupAgentError,
    BackupNotFound,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from . import PbsConfigEntry
from .const import DATA_BACKUP_AGENT_LISTENERS, DOMAIN
from .pbs_client import PbsAuthError, PbsClient, PbsError, PbsNotFound

if TYPE_CHECKING:
    # Newer Home Assistant versions only: older ones neither export it nor pass on_progress.
    from homeassistant.components.backup import OnProgressCallback

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1


async def async_get_backup_agents(hass: HomeAssistant) -> list[BackupAgent]:
    entries: list[PbsConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    return [PbsBackupAgent(hass, entry) for entry in entries]


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant,
    *,
    listener: Callable[[], None],
    **kwargs: Any,
) -> Callable[[], None]:
    hass.data.setdefault(DATA_BACKUP_AGENT_LISTENERS, []).append(listener)

    @callback
    def remove_listener() -> None:
        hass.data[DATA_BACKUP_AGENT_LISTENERS].remove(listener)
        if not hass.data[DATA_BACKUP_AGENT_LISTENERS]:
            del hass.data[DATA_BACKUP_AGENT_LISTENERS]

    return remove_listener


def _wrap(err: Exception) -> BackupAgentError:
    if isinstance(err, PbsAuthError):
        return BackupAgentError(f"The Proxmox Backup Server refused the request: {err}")
    return BackupAgentError(f"Proxmox Backup Server error: {err}")


def _finished(snap: dict) -> bool:
    """Whether a snapshot from the server's list is complete.

    PBS writes the manifest, index.json.blob, when a backup finishes. A snapshot that is still
    being written is listed with only the files it has so far, no manifest and no size, and
    reading it is refused until it finishes."""
    files = snap.get("files")
    if files is not None:
        return any(f.get("filename") == "index.json.blob" for f in files)
    return "size" in snap


class PbsBackupAgent(BackupAgent):
    """One PBS datastore (and namespace, and backup group)."""

    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, entry: PbsConfigEntry) -> None:
        super().__init__()
        self._client: PbsClient = entry.runtime_data
        self.name = entry.title
        self.unique_id = entry.entry_id
        # PBS snapshot time -> AgentBackup as a dict. Reading a snapshot's metadata
        # costs one protocol session, so what was learned is remembered.
        self._store: Store[dict[str, dict]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._meta: dict[str, dict] | None = None

    async def _load(self) -> dict[str, dict]:
        if self._meta is None:
            self._meta = await self._store.async_load() or {}
        return self._meta

    async def _save(self) -> None:
        await self._store.async_save(self._meta or {})

    async def _snapshot_index(self) -> dict[str, tuple[int, AgentBackup]]:
        """HA backup id -> (PBS snapshot time, metadata), for what is on the server now."""
        try:
            snaps = await self._client.list_snapshots()
        except PbsError as err:
            raise _wrap(err) from err
        meta = await self._load()
        present = {str(s["backup-time"]) for s in snaps}
        changed = False
        for stale in [k for k in meta if k not in present]:
            del meta[stale]
            changed = True
        out: dict[str, tuple[int, AgentBackup]] = {}
        for s in snaps:
            key = str(s["backup-time"])
            if not _finished(s):
                # still being written (this agent's own upload, or another writer): it shows once it is finished
                _LOGGER.debug("Snapshot %s is not finished yet, not listed", key)
                continue
            if key not in meta:
                try:
                    meta[key] = await self._client.read_meta(int(key))
                    changed = True
                except PbsError as err:
                    _LOGGER.warning("Skipping snapshot %s: no Home Assistant metadata (%s)", key, err)
                    continue
            try:
                backup = AgentBackup.from_dict(meta[key])
            except (KeyError, TypeError, ValueError):
                _LOGGER.warning("Skipping snapshot %s: unreadable metadata", key)
                continue
            out[backup.backup_id] = (int(key), backup)
        if changed:
            await self._save()
        return out

    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        return [b for _, b in (await self._snapshot_index()).values()]

    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup:
        index = await self._snapshot_index()
        if backup_id not in index:
            raise BackupNotFound(f"Backup {backup_id} is not on the Proxmox Backup Server")
        return index[backup_id][1]

    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        on_progress: OnProgressCallback | None = None,
        **kwargs: Any,
    ) -> None:
        stream = await open_stream()
        try:
            bt = await self._client.upload(
                stream,
                backup.size,
                backup.as_dict(),
                on_progress=(lambda n: on_progress(bytes_uploaded=n)) if on_progress else None,
            )
        except PbsError as err:
            raise _wrap(err) from err
        except OSError as err:
            raise BackupAgentError(f"Cannot reach the Proxmox Backup Server: {err}") from err
        (await self._load())[str(bt)] = backup.as_dict()
        await self._save()
        note = f"Home Assistant {backup.homeassistant_version or ''} backup: {backup.name}".strip()
        try:
            await self._client.set_notes(bt, note)
        except PbsError as err:
            _LOGGER.debug("Could not set the snapshot comment: %s", err)

    async def async_download_backup(self, backup_id: str, **kwargs: Any) -> AsyncIterator[bytes]:
        index = await self._snapshot_index()
        if backup_id not in index:
            raise BackupNotFound(f"Backup {backup_id} is not on the Proxmox Backup Server")
        bt = index[backup_id][0]

        async def _stream() -> AsyncIterator[bytes]:
            try:
                async for part in self._client.download(bt):
                    yield part
            except PbsNotFound as err:
                raise BackupNotFound(str(err)) from err
            except PbsError as err:
                raise _wrap(err) from err

        return _stream()

    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        index = await self._snapshot_index()
        if backup_id not in index:
            raise BackupNotFound(f"Backup {backup_id} is not on the Proxmox Backup Server")
        bt = index[backup_id][0]
        try:
            await self._client.delete_snapshot(bt)
        except PbsNotFound as err:
            raise BackupNotFound(str(err)) from err
        except PbsAuthError as err:
            if "different API token" in str(err):
                raise _wrap(err) from err
            raise BackupAgentError(
                f"{err}. Deleting needs a PBS role with Datastore.Prune (for example DatastorePowerUser) "
                "for this token; with only DatastoreBackup, let a PBS prune job apply retention."
            ) from err
        except PbsError as err:
            raise BackupAgentError(
                f"{err}. Deleting needs a PBS role with Datastore.Prune (for example DatastorePowerUser) "
                "for this token; with only DatastoreBackup, let a PBS prune job apply retention."
            ) from err
        meta = await self._load()
        meta.pop(str(bt), None)
        await self._save()
