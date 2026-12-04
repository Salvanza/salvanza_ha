"""The backup agent inside a Home Assistant test instance, with things going wrong on the PBS side.
What matters here is what HA sees: the right exception type, no stale listing, no leftovers."""

from __future__ import annotations

import asyncio
import hashlib
import os

import pytest
from homeassistant.components.backup import BackupAgentError, BackupNotFound

from faultproxy import FaultProxy
from fake_pbs import Snapshot
from test_integration import (  # noqa: F401  (fixtures and helpers shared with the integration tests)
    CHUNK,
    agent_for,
    initialise_backup,
    make_backup,
    setup_entry,
    stream_of,
    use_test_session,
)


async def put(agent, data: bytes, backup_id: str = "abcd1234") -> None:
    async def open_stream():
        return stream_of(data)

    await agent.async_upload_backup(
        open_stream=open_stream, backup=make_backup(len(data), backup_id), on_progress=lambda **kw: None
    )


async def read_all(agent, backup_id: str) -> bytes:
    out = bytearray()
    async for part in await agent.async_download_backup(backup_id):
        out.extend(part)
    return bytes(out)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


async def test_server_down_every_call_is_an_agent_error(hass, pbs):
    proxy = FaultProxy(pbs.host, pbs.port)
    await proxy.start()
    try:
        entry = await setup_entry(hass, pbs, host=proxy.host, port=proxy.port)
        agent = await agent_for(hass, entry)
        data = os.urandom(3000)
        await put(agent, data)
        proxy.refuse = True
        with pytest.raises(BackupAgentError):
            await agent.async_list_backups()
        with pytest.raises(BackupAgentError):
            await agent.async_get_backup("abcd1234")
        with pytest.raises(BackupAgentError):
            await put(agent, data, "second")
        with pytest.raises(BackupAgentError):
            await agent.async_delete_backup("abcd1234")
        with pytest.raises(BackupAgentError):
            await read_all(agent, "abcd1234")
        proxy.heal()
        assert [b.backup_id for b in await agent.async_list_backups()] == ["abcd1234"]
        assert sha(await read_all(agent, "abcd1234")) == sha(data)
    finally:
        await proxy.stop()


async def test_upload_cut_midway_leaves_no_listing_and_the_retry_works(hass, pbs):
    proxy = FaultProxy(pbs.host, pbs.port)
    await proxy.start()
    try:
        entry = await setup_entry(hass, pbs, host=proxy.host, port=proxy.port)
        agent = await agent_for(hass, entry)
        data = os.urandom(CHUNK * 3)
        proxy.cut_up_after = CHUNK + CHUNK // 2
        with pytest.raises(BackupAgentError):
            await put(agent, data)
        assert pbs.snapshots == []
        assert await agent.async_list_backups() == []
        proxy.heal()
        await put(agent, data)
        assert [b.backup_id for b in await agent.async_list_backups()] == ["abcd1234"]
        assert sha(await read_all(agent, "abcd1234")) == sha(data)
    finally:
        await proxy.stop()


async def test_download_cut_midway_raises_and_retry_is_exact(hass, pbs):
    proxy = FaultProxy(pbs.host, pbs.port)
    await proxy.start()
    try:
        entry = await setup_entry(hass, pbs, host=proxy.host, port=proxy.port)
        agent = await agent_for(hass, entry)
        data = os.urandom(CHUNK * 3)
        await put(agent, data)
        proxy.reset_counters()
        proxy.cut_down_after = CHUNK + 100_000
        got = bytearray()
        with pytest.raises(BackupAgentError):
            async for part in await agent.async_download_backup("abcd1234"):
                got.extend(part)
        assert len(got) < len(data) and bytes(got) == data[: len(got)]
        proxy.heal()
        assert sha(await read_all(agent, "abcd1234")) == sha(data)
    finally:
        await proxy.stop()


async def test_snapshot_deleted_on_the_server_disappears_from_the_listing(hass, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    await put(agent, os.urandom(4000), "one")
    await asyncio.sleep(1.1)  # distinct snapshot time
    await put(agent, os.urandom(5000), "two")
    assert {b.backup_id for b in await agent.async_list_backups()} == {"one", "two"}
    pbs.snapshots.pop(0)  # someone prunes it on the PBS
    assert {b.backup_id for b in await agent.async_list_backups()} == {"two"}
    with pytest.raises(BackupNotFound):
        await agent.async_get_backup("one")
    with pytest.raises(BackupNotFound):
        await read_all(agent, "one")


async def test_snapshot_removed_between_listing_and_download(hass, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    await put(agent, os.urandom(4000))
    stream = await agent.async_download_backup("abcd1234")  # resolved now
    pbs.snapshots.clear()  # pruned before the first byte is read
    with pytest.raises(BackupNotFound):
        async for _ in stream:
            pass


async def test_metadata_is_read_once_then_cached(hass, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    for i in range(5):
        pbs.snapshots.append(
            Snapshot("home", 50_000 + i, {"x": b"", "index.json.blob": b"{}"})
        )  # foreign finished snapshots: no HA metadata, must be skipped, and not re-read forever
    await put(agent, os.urandom(2000), "mine")
    reads0 = pbs.meta_reads
    for _ in range(3):
        assert [b.backup_id for b in await agent.async_list_backups()] == ["mine"]
    # the foreign ones are retried each time (they cannot be cached as ours), my own backup never again
    assert pbs.meta_reads - reads0 <= 3 * 5


async def test_corrupt_metadata_blob_is_skipped_not_fatal(hass, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    await put(agent, os.urandom(2000), "good")
    pbs.snapshots.append(Snapshot("home", 60_000, {"ha-backup.json.blob": b"\x00" * 40, "index.json.blob": b"x"}))
    assert [b.backup_id for b in await agent.async_list_backups()] == ["good"]


async def test_unfinished_snapshot_is_left_out_quietly(hass, pbs, caplog):
    """HA lists backups while one is still being written (seen on a real PBS 4.2: reading the
    unfinished snapshot is refused with 400). It is left out, without a warning and without a
    read, and shows once its manifest is there."""
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    await put(agent, os.urandom(2000), "done")
    writing = Snapshot("home", 70_000, {"backup.img.fidx": b"x", "ha-backup.json.blob": b"y"})
    pbs.snapshots.append(writing)
    reads0 = pbs.meta_reads
    caplog.clear()
    assert [b.backup_id for b in await agent.async_list_backups()] == ["done"]
    assert pbs.meta_reads == reads0
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    pbs.snapshots.remove(writing)
    await put(agent, os.urandom(3000), "later")
    assert {b.backup_id for b in await agent.async_list_backups()} == {"done", "later"}


async def test_token_rotated_then_every_call_reports_the_refusal(hass, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    data = os.urandom(3000)
    await put(agent, data)
    pbs.secret = "rotated"
    with pytest.raises(BackupAgentError, match="refused"):
        await agent.async_list_backups()
    with pytest.raises(BackupAgentError, match="refused"):
        await put(agent, data, "x")
    pbs.secret = "s3cret"
    assert [b.backup_id for b in await agent.async_list_backups()] == ["abcd1234"]


async def test_two_backups_at_once_both_land_intact(hass, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    a, b = os.urandom(CHUNK + 5), os.urandom(CHUNK * 2 + 7)
    await asyncio.gather(put(agent, a, "aaa"), put(agent, b, "bbb"))
    assert len(pbs.snapshots) == 2  # started in the same second: the second takes the next free time
    assert sha(await read_all(agent, "aaa")) == sha(a)
    assert sha(await read_all(agent, "bbb")) == sha(b)


async def test_upload_cancelled_by_ha_shutdown_leaves_nothing(hass, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)

    async def slow():
        yield os.urandom(CHUNK)
        await asyncio.sleep(60)
        yield b"never"

    async def open_stream():
        return slow()

    task = asyncio.create_task(
        agent.async_upload_backup(
            open_stream=open_stream, backup=make_backup(CHUNK + 5), on_progress=lambda **kw: None
        )
    )
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)
    assert pbs.snapshots == [] and pbs.sessions_open == 0
    assert await agent.async_list_backups() == []


async def test_corrupt_chunk_on_the_server_fails_the_restore(hass, pbs):
    entry = await setup_entry(hass, pbs)
    agent = await agent_for(hass, entry)
    await put(agent, os.urandom(CHUNK + 5))
    pbs.corrupt_chunk_downloads = True
    with pytest.raises(BackupAgentError, match="digest"):
        await read_all(agent, "abcd1234")
