"""Rules the real PBS enforces (found by running against it), reproduced in the fake: snapshot times,
namespaces, and chunks another client stored compressed."""

import hashlib
import os
import time

import pytest

import pbs_client
from pbs_client import CHUNK_SIZE, PbsClient, PbsConfig, PbsError, PbsNotFound

try:
    from compression import zstd  # noqa: F401

    HAVE_ZSTD = True
except ImportError:
    HAVE_ZSTD = False


def cfg(pbs, **kw) -> PbsConfig:
    base = dict(
        host=pbs.host, port=pbs.port, datastore=pbs.datastore, auth_id=pbs.token, secret=pbs.secret,
        fingerprint=pbs.fingerprint, backup_id="home",
    )
    base.update(kw)
    return PbsConfig(**base)


async def src(data: bytes):
    yield data


async def collect(stream) -> bytes:
    out = bytearray()
    async for p in stream:
        out.extend(p)
    return bytes(out)


async def test_backups_in_the_same_second_all_land(pbs, http):
    c = PbsClient(cfg(pbs), http)
    times = []
    for i in range(5):
        data = os.urandom(2000 + i)
        times.append(await c.upload(src(data), len(data), {"i": i}))
    assert times == sorted(set(times)), "times must be strictly increasing"
    assert len(pbs.snapshots) == 5
    await c.close()


async def test_clock_a_little_behind_takes_the_next_free_second(pbs, http):
    c = PbsClient(cfg(pbs), http)
    newest = int(time.time()) + 120  # the last backup is 2 minutes "in the future" as seen from this clock
    await c.upload(src(b"a" * 100), 100, {}, backup_time=newest)
    bt = await c.upload(src(b"b" * 100), 100, {})
    assert bt == newest + 1
    await c.close()


async def test_clock_far_behind_is_reported_clearly(pbs, http):
    c = PbsClient(cfg(pbs), http)
    await c.upload(src(b"a" * 100), 100, {}, backup_time=int(time.time()) + 6 * 3600)
    with pytest.raises(PbsError, match="clock"):
        await c.upload(src(b"b" * 100), 100, {})
    assert len(pbs.snapshots) == 1
    await c.close()


async def test_explicit_time_is_never_silently_changed(pbs, http):
    c = PbsClient(cfg(pbs), http)
    await c.upload(src(b"a" * 100), 100, {}, backup_time=5000)
    with pytest.raises(PbsError):
        await c.upload(src(b"b" * 100), 100, {}, backup_time=4000)
    await c.close()


async def test_a_group_that_stays_locked_is_reported_clearly(pbs, http, monkeypatch):
    monkeypatch.setattr(pbs_client, "LOCK_RETRIES", 3)
    pbs.in_progress.add(("home", 1))  # another session, which never finishes
    c = PbsClient(cfg(pbs), http)
    with pytest.raises(PbsError, match="another backup session is still open"):
        await c.upload(src(b"x" * 10), 10, {})
    assert pbs.snapshots == []
    pbs.in_progress.clear()  # the old session is gone: the next try works
    await c.upload(src(b"x" * 10), 10, {})
    assert len(pbs.snapshots) == 1
    await c.close()


async def test_group_owned_by_another_token_is_explained(pbs, http):
    """The real server answers HTTP 400 'backup owner check failed' to another token: say what it means."""
    from pbs_client import PbsAuthError

    c = PbsClient(cfg(pbs), http)
    await c.upload(src(b"a" * 100), 100, {})
    pbs.owner_check_fails = True
    with pytest.raises(PbsAuthError, match="different API token"):
        await c.upload(src(b"b" * 100), 100, {})
    with pytest.raises(PbsAuthError, match="different API token"):
        await c.delete_snapshot((await c.list_snapshots())[0]["backup-time"])
    await c.close()


async def test_missing_namespace_is_found_by_the_connection_test(pbs, http):
    """The real server lists a missing namespace as empty and only the upload fails: look it up."""
    c = PbsClient(cfg(pbs, namespace="typo"), http)
    with pytest.raises(PbsNotFound, match="typo"):
        await c.test_connection()
    assert await c.list_snapshots() == []  # as the real server does
    with pytest.raises(PbsNotFound):
        await c.upload(src(b"x" * 10), 10, {})
    await c.close()
    pbs.namespaces.add("typo")
    c = PbsClient(cfg(pbs, namespace="typo"), http)
    await c.test_connection()
    await c.close()


@pytest.mark.skipif(not HAVE_ZSTD, reason="needs Python 3.14 for the test compressor")
async def test_chunk_stored_compressed_by_another_client_restores(pbs, http):
    """Deduplication can point this backup at a chunk the official client stored zstd-compressed."""
    c = PbsClient(cfg(pbs), http)
    data = os.urandom(CHUNK_SIZE + 99)
    bt = await c.upload(src(data), len(data), {})
    first = hashlib.sha256(data[:CHUNK_SIZE]).hexdigest()
    pbs.zstd_chunks[first] = data[:CHUNK_SIZE]
    assert await collect(c.download(bt)) == data
    await c.close()


def test_unblob_rejects_a_bad_crc_and_unknown_formats():
    with pytest.raises(PbsError, match="checksum"):
        pbs_client._unblob(pbs_client.BLOB_UNCOMPRESSED + b"\x00\x00\x00\x00" + b"data")
    with pytest.raises(PbsError, match="encrypted or unknown"):
        pbs_client._unblob(bytes(8) + b"\x00" * 8)
    with pytest.raises(PbsError, match="short"):
        pbs_client._unblob(b"abc")
