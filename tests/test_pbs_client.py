"""The PBS protocol client against the in-process fake server."""

import asyncio
import hashlib
import os

import pytest

import pbs_client
from pbs_client import (
    CHUNK_SIZE,
    PbsAuthError,
    PbsClient,
    PbsConfig,
    PbsConnectionLost,
    PbsError,
    PbsNotFound,
)


def cfg(pbs, **kw) -> PbsConfig:
    base = dict(
        host=pbs.host, port=pbs.port, datastore=pbs.datastore, auth_id=pbs.token, secret=pbs.secret,
        fingerprint=pbs.fingerprint, backup_id="home",
    )
    base.update(kw)
    return PbsConfig(**base)


async def source(data: bytes, step: int = 700_000):
    for i in range(0, len(data), step):
        yield data[i : i + step]


async def collect(stream) -> bytes:
    out = bytearray()
    async for part in stream:
        out.extend(part)
    return bytes(out)


async def test_round_trip_several_chunks(pbs, http):
    c = PbsClient(cfg(pbs), http)
    data = os.urandom(CHUNK_SIZE * 2 + 12345)
    seen = []
    bt = await c.upload(source(data), len(data), {"backup_id": "abc", "name": "t"}, seen.append)
    assert seen[-1] == len(data)
    snaps = await c.list_snapshots()
    assert [s["backup-time"] for s in snaps] == [bt]
    assert await c.read_meta(bt) == {"backup_id": "abc", "name": "t"}
    got = await collect(c.download(bt))
    assert hashlib.sha256(got).digest() == hashlib.sha256(data).digest()
    await c.close()


async def test_exact_chunk_multiple_and_tiny(pbs, http):
    c = PbsClient(cfg(pbs), http)
    for i, size in enumerate((1, CHUNK_SIZE, CHUNK_SIZE * 3)):
        data = os.urandom(size)
        bt = await c.upload(source(data, 1_000_000), size, {"n": size}, backup_time=1000 + i)
        assert await collect(c.download(bt)) == data
    await c.close()


async def test_stream_size_must_match(pbs, http):
    c = PbsClient(cfg(pbs), http)
    data = os.urandom(5000)
    with pytest.raises(PbsError, match="expected"):
        await c.upload(source(data), 6000, {})
    with pytest.raises(PbsError, match="longer"):
        await c.upload(source(data), 4000, {})
    assert pbs.snapshots == []
    with pytest.raises(PbsError, match="empty"):
        await c.upload(source(b""), 0, {})
    await c.close()


async def test_wrong_secret(pbs, http):
    c = PbsClient(cfg(pbs, secret="nope"), http)
    with pytest.raises(PbsAuthError):
        await c.test_connection()
    with pytest.raises(PbsAuthError):
        await c.upload(source(b"x" * 10), 10, {})
    await c.close()


async def test_missing_namespace(pbs, http):
    c = PbsClient(cfg(pbs, namespace="nope"), http)
    with pytest.raises(PbsNotFound):
        await c.test_connection()
    await c.close()
    pbs.namespaces.add("home")
    c = PbsClient(cfg(pbs, namespace="home"), http)
    await c.test_connection()
    await c.close()


async def test_pinned_fingerprint_mismatch(pbs, http):
    c = PbsClient(cfg(pbs, fingerprint="00:" * 31 + "00"), http)
    with pytest.raises(PbsError):
        await c.upload(source(b"x" * 10), 10, {})
    await c.close()


async def test_delete_and_permissions(pbs, http):
    c = PbsClient(cfg(pbs), http)
    bt = await c.upload(source(b"y" * 100), 100, {})
    assert await c.can_delete() is True
    pbs.allow_delete = False
    assert await c.can_delete() is False
    with pytest.raises(PbsAuthError, match="Prune"):
        await c.delete_snapshot(bt)
    assert len(pbs.snapshots) == 1
    pbs.allow_delete = True
    await c.delete_snapshot(bt)
    assert pbs.snapshots == []
    with pytest.raises(PbsNotFound):
        await c.delete_snapshot(bt)
    await c.close()


async def test_connection_dropped_mid_upload_leaves_nothing(pbs, http):
    pbs.drop_after_chunks = 1
    c = PbsClient(cfg(pbs), http)
    data = os.urandom(CHUNK_SIZE * 4)
    with pytest.raises(PbsConnectionLost):
        await c.upload(source(data), len(data), {})
    assert pbs.snapshots == []
    await c.close()


async def test_silent_server_is_detected(pbs, http, monkeypatch):
    monkeypatch.setattr(pbs_client, "PING_EVERY", 0.2)
    monkeypatch.setattr(pbs_client, "IDLE_LIMIT", 1)
    pbs.silent_after_chunks = 1
    c = PbsClient(cfg(pbs), http)
    data = os.urandom(CHUNK_SIZE * 4)
    with pytest.raises(PbsConnectionLost, match="nothing from the server"):
        await asyncio.wait_for(c.upload(source(data), len(data), {}), 30)
    assert pbs.snapshots == []
    await c.close()


async def test_cancelled_upload_closes_session(pbs, http):
    c = PbsClient(cfg(pbs), http)

    async def slow():
        yield os.urandom(CHUNK_SIZE)
        await asyncio.sleep(60)
        yield b"never"

    task = asyncio.create_task(c.upload(slow(), CHUNK_SIZE + 5, {}))
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)
    assert pbs.sessions_open == 0
    assert pbs.snapshots == []
    await c.close()


async def test_uploads_run_chunks_in_parallel(pbs, http):
    c = PbsClient(cfg(pbs), http)
    data = os.urandom(CHUNK_SIZE * 9)
    await c.upload(source(data, 2_000_000), len(data), {})
    assert len(pbs.snapshots) == 1
    assert pbs.chunk_uploads == 9
    await c.close()
