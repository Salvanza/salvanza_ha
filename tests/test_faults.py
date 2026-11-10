"""Failure injection: a proxy between the client and the fake PBS cuts, stalls, slows and refuses
the connection while transfers run. Every case must end cleanly: a clear error, no half
snapshot that looks complete, no leaked session, and the next attempt must work."""

import asyncio
import hashlib
import os
import time

import pytest
import pytest_asyncio

import pbs_client
from faultproxy import FaultProxy
from pbs_client import (
    CHUNK_SIZE,
    PbsAuthError,
    PbsClient,
    PbsConfig,
    PbsConnectionLost,
    PbsError,
    PbsNotFound,
)

MIB = 1024 * 1024


@pytest.fixture(autouse=True)
def quiet_aborted_handshakes(hass):
    """A cut at the first bytes aborts the TLS handshake: the server logs that, which is expected here."""
    loop = hass.loop
    previous = loop.get_exception_handler()

    def handler(lp, context):
        if "incoming connection" in context.get("message", "") or isinstance(
            context.get("exception"), ConnectionResetError
        ):
            return
        if previous:
            previous(lp, context)
        else:
            lp.default_exception_handler(context)

    loop.set_exception_handler(handler)
    yield
    loop.set_exception_handler(previous)


@pytest_asyncio.fixture
async def proxy(pbs):
    p = FaultProxy(pbs.host, pbs.port)
    await p.start()
    yield p
    await p.stop()


def cfg(pbs, proxy, **kw) -> PbsConfig:
    base = dict(
        host=proxy.host, port=proxy.port, datastore=pbs.datastore, auth_id=pbs.token, secret=pbs.secret,
        fingerprint=pbs.fingerprint, backup_id="home",
    )
    base.update(kw)
    return PbsConfig(**base)


def parts(data: bytes, step: int = 700_000):
    async def gen():
        for i in range(0, len(data), step):
            yield data[i : i + step]

    return gen()


async def collect(stream) -> bytes:
    out = bytearray()
    async for part in stream:
        out.extend(part)
    return bytes(out)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


async def settle(pbs, seconds: float = 3.0) -> None:
    """Wait for the server to notice the dropped sessions."""
    end = time.monotonic() + seconds
    while pbs.sessions_open and time.monotonic() < end:
        await asyncio.sleep(0.05)


async def good_roundtrip(c: PbsClient, pbs, size: int = CHUNK_SIZE + 321) -> None:
    """Proves the client still works after a fault, and that nothing stale is in the way."""
    data = os.urandom(size)
    before = len(pbs.snapshots)
    bt = await c.upload(parts(data), size, {"after": "fault"})
    assert len(pbs.snapshots) == before + 1
    assert sha(await collect(c.download(bt))) == sha(data)


# ---- the connection is cut during an upload, at many points ------------------------------


@pytest.mark.parametrize("cut", [200, 3_000, 40_000, 3 * MIB, 5 * MIB, 9 * MIB, 14 * MIB, 16_790_000])
@pytest.mark.parametrize("hard", [False, True], ids=["close", "rst"])
async def test_upload_cut_at(pbs, proxy, http, cut, hard):
    c = PbsClient(cfg(pbs, proxy), http)
    proxy.cut_up_after = cut
    proxy.reset = hard
    data = os.urandom(CHUNK_SIZE * 4)  # about 16.8 MB: the cuts cover the handshake, the index call, early and late chunks
    with pytest.raises(PbsError):
        await asyncio.wait_for(c.upload(parts(data), len(data), {}), 60)
    await settle(pbs)
    assert pbs.snapshots == []
    assert pbs.sessions_open == 0
    proxy.heal()
    await good_roundtrip(c, pbs)
    await c.close()


@pytest.mark.parametrize("cut", [200, 5_000, 2 * MIB, 6 * MIB, 11 * MIB, 16 * MIB])
async def test_download_cut_at(pbs, proxy, http, cut):
    c = PbsClient(cfg(pbs, proxy), http)
    data = os.urandom(CHUNK_SIZE * 4)
    bt = await c.upload(parts(data), len(data), {})
    proxy.reset_counters()
    proxy.cut_down_after = cut
    got = bytearray()
    with pytest.raises(PbsError):
        async for part in c.download(bt):
            got.extend(part)
    # what did arrive is a true prefix, never garbage, and it is not passed off as complete
    assert bytes(got) == data[: len(got)]
    assert len(got) < len(data)
    await settle(pbs)
    assert pbs.sessions_open == 0
    proxy.heal()
    assert sha(await collect(c.download(bt))) == sha(data)
    await c.close()


# ---- a hung link --------------------------------------------------------------------------


@pytest.mark.parametrize("after", [60_000, 3 * MIB, 9 * MIB])
async def test_upload_stalls(pbs, proxy, http, monkeypatch, after):
    monkeypatch.setattr(pbs_client, "PING_EVERY", 0.2)
    monkeypatch.setattr(pbs_client, "IDLE_LIMIT", 1.5)
    c = PbsClient(cfg(pbs, proxy), http)
    proxy.stall_up_after = after
    data = os.urandom(CHUNK_SIZE * 4)
    t0 = time.monotonic()
    with pytest.raises(PbsConnectionLost):
        await asyncio.wait_for(c.upload(parts(data), len(data), {}), 30)
    assert time.monotonic() - t0 < 15, "a hung link must be given up on, not waited for"
    assert pbs.snapshots == []
    proxy.heal()
    proxy.kill_all()  # the dead middlebox is gone: the server now sees the session end
    await settle(pbs)
    await good_roundtrip(c, pbs)
    await c.close()


@pytest.mark.parametrize("after", [3 * MIB, 9 * MIB])
async def test_download_stalls(pbs, proxy, http, monkeypatch, after):
    monkeypatch.setattr(pbs_client, "PING_EVERY", 0.2)
    monkeypatch.setattr(pbs_client, "IDLE_LIMIT", 1.5)
    c = PbsClient(cfg(pbs, proxy), http)
    data = os.urandom(CHUNK_SIZE * 4)
    bt = await c.upload(parts(data), len(data), {})
    proxy.reset_counters()
    proxy.stall_down_after = after
    got = bytearray()
    t0 = time.monotonic()
    with pytest.raises(PbsConnectionLost):
        async for part in c.download(bt):
            got.extend(part)
    assert time.monotonic() - t0 < 15
    assert bytes(got) == data[: len(got)] and len(got) < len(data)
    proxy.heal()
    assert sha(await collect(c.download(bt))) == sha(data)
    await c.close()


async def test_connect_to_a_black_hole_times_out_not_forever(pbs, proxy, http, monkeypatch):
    """The server accepts the TCP connection and never speaks: the upgrade answer is waited for 60 s at most."""
    proxy.blackhole = True
    c = PbsClient(cfg(pbs, proxy), http)
    # the REST calls have their own 120 s limit; shrink it so the test does not take minutes
    real_wait_for = asyncio.wait_for

    async def short_wait_for(aw, timeout):
        return await real_wait_for(aw, 2 if timeout is None else min(timeout, 2))

    monkeypatch.setattr(pbs_client.asyncio, "wait_for", short_wait_for)
    t0 = time.monotonic()
    with pytest.raises(PbsConnectionLost):
        await c.upload(parts(b"x" * 1000), 1000, {})
    assert time.monotonic() - t0 < 10
    await c.close()


# ---- slow and laggy links ---------------------------------------------------------------


@pytest.mark.parametrize("rate", [400_000, 3_000_000])
async def test_slow_link_still_exact(pbs, proxy, http, rate):
    c = PbsClient(cfg(pbs, proxy), http)
    proxy.rate = rate
    data = os.urandom(CHUNK_SIZE + 900_000 if rate < 1_000_000 else CHUNK_SIZE * 3)
    t0 = time.monotonic()
    bt = await asyncio.wait_for(c.upload(parts(data), len(data), {}), 120)
    got = await asyncio.wait_for(collect(c.download(bt)), 120)
    assert sha(got) == sha(data)
    assert time.monotonic() - t0 > 1  # the limit really applied
    await c.close()


async def test_high_latency_link(pbs, proxy, http):
    c = PbsClient(cfg(pbs, proxy), http)
    proxy.latency = 0.05
    data = os.urandom(CHUNK_SIZE * 2 + 5)
    bt = await asyncio.wait_for(c.upload(parts(data), len(data), {}), 120)
    assert sha(await asyncio.wait_for(collect(c.download(bt)), 120)) == sha(data)
    await c.close()


# ---- nobody home ------------------------------------------------------------------------


async def test_everything_fails_clearly_when_the_server_is_down(pbs, proxy, http):
    c = PbsClient(cfg(pbs, proxy), http)
    data = os.urandom(2000)
    bt = await c.upload(parts(data), len(data), {})
    proxy.refuse = True
    with pytest.raises(PbsConnectionLost):
        await c.test_connection()
    with pytest.raises(PbsConnectionLost):
        await c.list_snapshots()
    with pytest.raises(PbsConnectionLost):
        await c.delete_snapshot(bt)
    with pytest.raises(PbsConnectionLost):
        await c.upload(parts(data), len(data), {})
    with pytest.raises(PbsConnectionLost):
        await c.read_meta(bt)
    with pytest.raises(PbsConnectionLost):
        await collect(c.download(bt))
    assert await c.can_delete() is True  # cannot tell: stays quiet rather than nag
    proxy.heal()
    await c.test_connection()
    assert sha(await collect(c.download(bt))) == sha(data)
    await c.close()


async def test_connection_killed_between_requests_recovers(pbs, proxy, http):
    c = PbsClient(cfg(pbs, proxy), http)
    await good_roundtrip(c, pbs)
    proxy.kill_all()
    await good_roundtrip(c, pbs)
    await c.close()


async def test_server_comes_back_mid_job_series(pbs, proxy, http):
    """Down, up, down, up: each attempt independent, ending with the right snapshot count."""
    c = PbsClient(cfg(pbs, proxy), http)
    ok = 0
    for i in range(6):
        proxy.refuse = i % 2 == 0
        data = os.urandom(CHUNK_SIZE // 2 + i)
        try:
            bt = await c.upload(parts(data), len(data), {"i": i})
        except PbsConnectionLost:
            assert proxy.refuse
            continue
        ok += 1
        assert sha(await collect(c.download(bt))) == sha(data)
        await asyncio.sleep(0)
    assert ok == 3 and len(pbs.snapshots) == 3
    await c.close()


# ---- the server changes its mind ----------------------------------------------------------


async def test_token_revoked_between_list_and_download(pbs, proxy, http):
    c = PbsClient(cfg(pbs, proxy), http)
    data = os.urandom(5000)
    bt = await c.upload(parts(data), len(data), {})
    assert len(await c.list_snapshots()) == 1
    pbs.secret = "rotated"
    with pytest.raises(PbsAuthError):
        await collect(c.download(bt))
    with pytest.raises(PbsAuthError):
        await c.list_snapshots()
    with pytest.raises(PbsAuthError):
        await c.upload(parts(data), len(data), {})
    pbs.secret = "s3cret"
    assert sha(await collect(c.download(bt))) == sha(data)
    await c.close()


async def test_snapshot_removed_between_list_and_download(pbs, proxy, http):
    c = PbsClient(cfg(pbs, proxy), http)
    data = os.urandom(5000)
    bt = await c.upload(parts(data), len(data), {})
    pbs.snapshots.clear()
    with pytest.raises(PbsNotFound):
        await collect(c.download(bt))
    with pytest.raises(PbsNotFound):
        await c.read_meta(bt)
    with pytest.raises(PbsNotFound):
        await c.delete_snapshot(bt)
    await c.close()


async def test_snapshot_time_already_taken_is_refused_not_overwritten(pbs, proxy, http):
    c = PbsClient(cfg(pbs, proxy), http)
    a, b = os.urandom(3000), os.urandom(4000)
    bt = await c.upload(parts(a), len(a), {"n": 1}, backup_time=7000)
    with pytest.raises(PbsError):
        await c.upload(parts(b), len(b), {"n": 2}, backup_time=7000)
    assert sha(await collect(c.download(bt))) == sha(a)
    assert len(pbs.snapshots) == 1
    await c.close()


# ---- several things at once ----------------------------------------------------------------


async def test_parallel_uploads_and_downloads_do_not_mix(pbs, proxy, http):
    # one writing session per backup group at a time (as on the real server): six groups at once
    clients = [PbsClient(cfg(pbs, proxy, backup_id=f"home{i}"), http) for i in range(6)]
    blobs = [os.urandom(CHUNK_SIZE * (1 + i % 3) + i * 11) for i in range(6)]
    times = await asyncio.gather(
        *(c.upload(parts(b, 600_000), len(b), {"i": i}) for i, (c, b) in enumerate(zip(clients, blobs, strict=True)))
    )
    got = await asyncio.gather(*(collect(c.download(t)) for c, t in zip(clients, times, strict=True)))
    for want, have in zip(blobs, got, strict=True):
        assert sha(want) == sha(have)
    assert len(pbs.snapshots) == 6
    for c in clients:
        await c.close()


async def test_uploads_to_one_group_at_once_take_turns(pbs, proxy, http, monkeypatch):
    """The server lets one session write to a group at a time: the others wait for it, none is lost."""
    monkeypatch.setattr(pbs_client, "LOCK_RETRIES", 600)
    c = PbsClient(cfg(pbs, proxy), http)
    blobs = [os.urandom(CHUNK_SIZE + i) for i in range(3)]
    times = await asyncio.gather(*(c.upload(parts(b), len(b), {"i": i}) for i, b in enumerate(blobs)))
    assert len(set(times)) == 3
    for t, b in zip(times, blobs, strict=True):
        assert sha(await collect(c.download(t))) == sha(b)
    await c.close()


async def test_one_failing_upload_does_not_hurt_the_others(pbs, proxy, http):
    cs = [PbsClient(cfg(pbs, proxy, backup_id=f"home{i}"), http) for i in range(3)]
    blobs = [os.urandom(CHUNK_SIZE * 2) for _ in range(3)]

    async def bad_source():
        yield blobs[1][: CHUNK_SIZE]
        raise RuntimeError("HA's own backup stream broke")

    results = await asyncio.gather(
        cs[0].upload(parts(blobs[0]), len(blobs[0]), {}),
        cs[1].upload(bad_source(), len(blobs[1]), {}),
        cs[2].upload(parts(blobs[2]), len(blobs[2]), {}),
        return_exceptions=True,
    )
    assert isinstance(results[1], BaseException)
    assert isinstance(results[0], int) and isinstance(results[2], int)
    assert sorted(s.backup_id for s in pbs.snapshots) == ["home0", "home2"]
    await settle(pbs)
    assert pbs.sessions_open == 0
    for c in cs:
        await c.close()


async def test_source_stream_failure_leaves_nothing(pbs, proxy, http):
    """HA's own stream (the tar being built) dies half way: no snapshot, session closed."""
    c = PbsClient(cfg(pbs, proxy), http)

    async def broken():
        yield os.urandom(CHUNK_SIZE + 10)
        raise OSError("disk read error in HA")

    with pytest.raises(OSError):
        await c.upload(broken(), CHUNK_SIZE * 3, {})
    await settle(pbs)
    assert pbs.snapshots == [] and pbs.sessions_open == 0
    await good_roundtrip(c, pbs)
    await c.close()


async def test_cancelled_download_closes_the_session(pbs, proxy, http):
    c = PbsClient(cfg(pbs, proxy), http)
    data = os.urandom(CHUNK_SIZE * 6)
    bt = await c.upload(parts(data), len(data), {})
    gen = c.download(bt)
    first = await gen.__anext__()
    assert first == data[: len(first)]
    await gen.aclose()
    await settle(pbs)
    assert pbs.sessions_open == 0
    await c.close()


async def test_upload_memory_does_not_grow_with_the_backup(pbs, proxy, http):
    """The memory beyond what the (fake) server stores is the same for 8 chunks and for 40:
    only the chunks in flight are held, never the whole backup."""
    import tracemalloc

    c = PbsClient(cfg(pbs, proxy), http)

    async def run(n: int, bid: int) -> float:
        async def gen():
            for i in range(n):
                yield os.urandom(CHUNK_SIZE)

        pbs.chunks.clear()
        tracemalloc.start()
        base = tracemalloc.get_traced_memory()[0]
        await c.upload(gen(), n * CHUNK_SIZE, {}, backup_time=bid)
        stored = sum(len(v) for v in pbs.chunks.values())
        peak = tracemalloc.get_traced_memory()[1] - base
        tracemalloc.stop()
        return (peak - stored) / MIB

    small = await run(8, 100)
    big = await run(40, 101)
    assert big - small < 10, f"client memory grew with the backup: {small:.0f} MiB for 8 chunks, {big:.0f} MiB for 40"
    assert big < 60
    await c.close()
