"""Live checks against the throwaway test PBS (secrets come from the git-ignored .test-config.json).

Runs on a machine that can reach the PBS and has h2 + aiohttp (the Mint test VM):
    python tests/live_suite.py [--big MB]
Everything it stores goes in the backup group `ha-live-test` and is deleted at the end.
It prints results only, never a secret."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import resource
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "salvanza_pbs_backup"))
sys.path.insert(0, str(ROOT / "tests"))

import pbs_client  # noqa: E402
from faultproxy import FaultProxy  # noqa: E402
from pbs_client import (  # noqa: E402
    CHUNK_SIZE,
    PbsAuthError,
    PbsClient,
    PbsConfig,
    PbsConnectionLost,
    PbsError,
    PbsNotFound,
)

CFG = json.loads((ROOT / ".test-config.json").read_text())
GROUP = "ha-live-test"
MIB = 1024 * 1024
results: list[tuple[str, bool, str]] = []


def cfg(which: str = "backup", **kw) -> PbsConfig:
    base = dict(
        host=CFG["host"], port=CFG["port"], datastore=CFG["datastore"], auth_id=CFG[which]["auth_id"],
        secret=CFG[which]["secret"], fingerprint=CFG["fingerprint"], backup_id=GROUP,
    )
    base.update(kw)
    return PbsConfig(**base)


def parts(data: bytes, step: int = 1_000_000):
    async def gen():
        for i in range(0, len(data), step):
            yield data[i : i + step]

    return gen()


async def collect(stream) -> bytes:
    out = bytearray()
    async for p in stream:
        out.extend(p)
    return bytes(out)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""), flush=True)


async def check(name: str, coro) -> None:
    try:
        detail = await coro
        record(name, True, detail or "")
    except AssertionError as err:
        record(name, False, f"assert: {err}")
    except Exception as err:  # noqa: BLE001
        record(name, False, f"{type(err).__name__}: {str(err)[:200]}")


async def cleanup() -> int:
    """Only the owning token may delete a group's snapshots (PBS checks ownership even with the Prune right)."""
    b = PbsClient(cfg())
    n = 0
    try:
        for s in await b.list_snapshots():
            await b.delete_snapshot(s["backup-time"])
            n += 1
    finally:
        await b.close()
    return n


async def remaining() -> int:
    b = PbsClient(cfg())
    try:
        return len(await b.list_snapshots())
    finally:
        await b.close()


# ---- checks ---------------------------------------------------------------------------------


async def t_sizes():
    c = PbsClient(cfg())
    out = []
    for size in (1, 4097, CHUNK_SIZE - 1, CHUNK_SIZE, CHUNK_SIZE + 1, 3 * CHUNK_SIZE + 77):
        data = os.urandom(size)
        bt = await c.upload(parts(data), size, {"size": size})
        got = await collect(c.download(bt))
        assert sha(got) == sha(data), f"size {size} came back different"
        out.append(size)
        await asyncio.sleep(1.05)  # distinct snapshot seconds
    await c.close()
    return f"{len(out)} sizes exact"


async def t_shapes():
    c = PbsClient(cfg())
    for name, data in {
        "zeros": bytes(20 * MIB),
        "repeat-chunk": os.urandom(CHUNK_SIZE) * 5,
        "random": os.urandom(20 * MIB),
    }.items():
        bt = await c.upload(parts(data), len(data), {"k": name})
        assert sha(await collect(c.download(bt))) == sha(data), name
        await asyncio.sleep(1.05)
    await c.close()
    return "zeros, repeated chunk, random exact (dedup path included)"


async def t_listing_and_meta():
    c = PbsClient(cfg())
    snaps = await c.list_snapshots()
    assert snaps, "no snapshots listed"
    s = snaps[0]
    meta = await c.read_meta(s["backup-time"])
    assert isinstance(meta, dict)
    return f"{len(snaps)} snapshots, newest meta keys {sorted(meta)[:3]}"


async def t_same_second_sequential():
    c = PbsClient(cfg())
    ts = []
    blobs = [os.urandom(3000 + i) for i in range(4)]
    for i, b in enumerate(blobs):  # back to back: all inside the same second or two
        ts.append(await c.upload(parts(b), len(b), {"i": i}))
    assert ts == sorted(set(ts)), f"times not strictly increasing: {ts}"
    for t, b in zip(ts, blobs, strict=True):
        assert sha(await collect(c.download(t))) == sha(b)
    await c.close()
    return f"4 back-to-back uploads got times {ts[-1] - ts[0]} s apart, all exact"


async def t_concurrent_same_group():
    """The real server lets one session write to a group at a time: the client waits its turn."""
    saved = pbs_client.LOCK_RETRY_DELAY
    pbs_client.LOCK_RETRY_DELAY = 1
    c = PbsClient(cfg())
    try:
        blobs = [os.urandom(CHUNK_SIZE + 1 + i) for i in range(3)]
        ts = await asyncio.gather(*(c.upload(parts(b), len(b), {"i": i}) for i, b in enumerate(blobs)))
        assert len(set(ts)) == 3, f"snapshot times collided: {ts}"
        for t, b in zip(ts, blobs, strict=True):
            assert sha(await collect(c.download(t))) == sha(b)
    finally:
        pbs_client.LOCK_RETRY_DELAY = saved
        await c.close()
    return "three simultaneous uploads to one group took turns, all exact"


async def t_explicit_duplicate_time():
    c = PbsClient(cfg())
    x = os.urandom(5000)
    bt = await c.upload(parts(x), len(x), {})
    try:
        await c.upload(parts(x), len(x), {}, backup_time=bt)
    except PbsError as err:
        await c.close()
        return f"duplicate refused: {str(err)[:90]}"
    raise AssertionError("PBS accepted a duplicate snapshot time")


async def t_older_than_latest():
    """A backup older than the newest snapshot of the group is refused by PBS (an explicit time is never bent)."""
    c = PbsClient(cfg())
    x = os.urandom(5000)
    try:
        await c.upload(parts(x), len(x), {}, backup_time=int(time.time()) - 5 * 86400)
    except PbsError as err:
        assert "older than last backup" in str(err), str(err)
        await c.close()
        return "refused with PBS's own message"
    raise AssertionError("PBS accepted a backup older than the newest one")


async def t_clock_behind():
    real = time.time
    c = PbsClient(cfg())
    try:
        x = os.urandom(4000)
        newest = max(s["backup-time"] for s in await c.list_snapshots())
        pbs_client.time.time = lambda: newest - 100  # this clock is 100 s behind the last backup
        bt = await c.upload(parts(x), len(x), {})
        assert bt == newest + 1, f"expected {newest + 1}, got {bt}"
        assert sha(await collect(c.download(bt))) == sha(x)
        pbs_client.time.time = lambda: newest - 5000  # far behind: must be reported, not guessed
        try:
            await c.upload(parts(x), len(x), {})
            raise AssertionError("a clock 5000 s behind was accepted")
        except PbsError as err:
            assert "clock" in str(err), str(err)
    finally:
        pbs_client.time.time = real
        await c.close()
    return "100 s behind takes the next second; 5000 s behind is reported as a clock problem"


async def t_permissions():
    b = PbsClient(cfg())
    x = os.urandom(3000)
    bt = await b.upload(parts(x), len(x), {})
    can = await b.can_delete()
    other = PbsClient(cfg("full"))  # a different token than the one that owns the group
    try:
        await other.delete_snapshot(bt)
        raise AssertionError("a token that does not own the group deleted its snapshot")
    except PbsAuthError as err:
        assert "different API token" in str(err), str(err)
    try:
        await other.upload(parts(x), len(x), {})
        raise AssertionError("a token that does not own the group wrote into it")
    except PbsAuthError as err:
        assert "different API token" in str(err), str(err)
    await b.delete_snapshot(bt)
    try:
        await b.delete_snapshot(bt)
        raise AssertionError("second delete of the same snapshot succeeded")
    except PbsNotFound:
        pass
    await b.close()
    await other.close()
    return f"owner may delete (can_delete={can}); another token is refused with the owner explanation, for delete and upload"


async def t_auth_and_pins():
    for name, c, want in [
        ("wrong secret", cfg(secret="0" * 36), PbsAuthError),
        ("wrong fingerprint", cfg(fingerprint="00:" * 31 + "00"), PbsError),
        ("missing namespace", cfg(namespace="no-such-ns"), PbsNotFound),
        ("missing datastore", cfg(datastore="nope"), (PbsNotFound, PbsAuthError)),
    ]:
        cl = PbsClient(c)
        try:
            await cl.test_connection()
            raise AssertionError(f"{name}: no error")
        except want:
            pass
        await cl.close()
        cl = PbsClient(c)
        try:
            await cl.upload(parts(b"abc"), 3, {})
            raise AssertionError(f"{name}: upload went through")
        except want:
            pass
        await cl.close()
    return "wrong secret, wrong pin, missing namespace/datastore all refused clearly for REST and protocol"


async def t_cuts_on_real_pbs():
    proxy = FaultProxy(CFG["host"], CFG["port"])
    await proxy.start()
    try:
        c = PbsClient(cfg(host=proxy.host, port=proxy.port))
        data = os.urandom(CHUNK_SIZE * 4)
        before = len(await c.list_snapshots())
        done = []
        for cut in (500, 40_000, 3 * MIB, 6 * MIB, 11 * MIB, 16_790_000):
            for hard in (False, True):
                proxy.heal()
                proxy.reset_counters()
                proxy.cut_up_after = cut
                proxy.reset = hard
                try:
                    await asyncio.wait_for(c.upload(parts(data), len(data), {}), 90)
                    raise AssertionError(f"cut at {cut} did not break the upload")
                except PbsError:
                    pass
                done.append(cut)
        proxy.heal()
        await asyncio.sleep(2)  # PBS notices the dropped sessions
        after = len(await c.list_snapshots())
        assert after == before, f"{after - before} snapshot(s) left behind by failed uploads"
        ok = os.urandom(CHUNK_SIZE + 5)
        bt = await c.upload(parts(ok), len(ok), {})
        assert sha(await collect(c.download(bt))) == sha(ok)
        await c.close()
        return f"{len(done)} cut uploads left nothing behind, next upload exact"
    finally:
        await proxy.stop()


async def t_download_cuts_on_real_pbs():
    proxy = FaultProxy(CFG["host"], CFG["port"])
    await proxy.start()
    try:
        c = PbsClient(cfg(host=proxy.host, port=proxy.port))
        data = os.urandom(CHUNK_SIZE * 4)
        bt = await c.upload(parts(data), len(data), {})
        for cut in (2000, 3 * MIB, 9 * MIB, 15 * MIB):
            proxy.heal()
            proxy.reset_counters()
            proxy.cut_down_after = cut
            got = bytearray()
            try:
                async for p in c.download(bt):
                    got.extend(p)
                raise AssertionError(f"download cut at {cut} looked complete")
            except PbsError:
                assert bytes(got) == data[: len(got)] and len(got) < len(data)
        proxy.heal()
        assert sha(await collect(c.download(bt))) == sha(data)
        await c.close()
        return "4 cut downloads all raised, partial data was a true prefix, retry exact"
    finally:
        await proxy.stop()


async def t_stall_on_real_pbs():
    saved = (pbs_client.PING_EVERY, pbs_client.IDLE_LIMIT)
    pbs_client.PING_EVERY, pbs_client.IDLE_LIMIT = 0.5, 4
    proxy = FaultProxy(CFG["host"], CFG["port"])
    await proxy.start()
    try:
        c = PbsClient(cfg(host=proxy.host, port=proxy.port))
        data = os.urandom(CHUNK_SIZE * 4)
        proxy.stall_up_after = 6 * MIB
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(c.upload(parts(data), len(data), {}), 60)
            raise AssertionError("a stalled upload completed")
        except PbsConnectionLost:
            pass
        took = time.monotonic() - t0
        assert took < 30, f"took {took:.0f} s to give up"
        await c.close()
        return f"hung link given up on after {took:.1f} s"
    finally:
        pbs_client.PING_EVERY, pbs_client.IDLE_LIMIT = saved
        await proxy.stop()


async def t_slow_link():
    proxy = FaultProxy(CFG["host"], CFG["port"])
    await proxy.start()
    try:
        proxy.rate = 1_500_000
        c = PbsClient(cfg(host=proxy.host, port=proxy.port))
        data = os.urandom(CHUNK_SIZE * 2)
        t0 = time.monotonic()
        bt = await asyncio.wait_for(c.upload(parts(data), len(data), {}), 180)
        got = await asyncio.wait_for(collect(c.download(bt)), 180)
        assert sha(got) == sha(data)
        await c.close()
        return f"{len(data) / MIB:.0f} MiB both ways over a 1.5 MB/s link in {time.monotonic() - t0:.0f} s, exact"
    finally:
        await proxy.stop()


async def t_big(mb: int):
    c = PbsClient(cfg())
    total = mb * MIB
    h = hashlib.sha256()

    async def gen():
        left = total
        block = os.urandom(CHUNK_SIZE)
        i = 0
        while left > 0:
            n = min(left, 1_000_000)
            piece = (block[i % 1000 :] + block[: i % 1000])[:n]  # varies so chunks differ
            if i % 4 == 0:
                piece = os.urandom(n)
            h.update(piece)
            left -= n
            i += 1
            yield piece

    base = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    t0 = time.monotonic()
    bt = await c.upload(gen(), total, {"big": True})
    up = time.monotonic() - t0
    peak_up = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    d = hashlib.sha256()
    n = 0
    t0 = time.monotonic()
    async for p in c.download(bt):
        d.update(p)
        n += len(p)
    down = time.monotonic() - t0
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    assert n == total and d.hexdigest() == h.hexdigest(), "big backup came back different"
    await c.close()
    return (
        f"{mb} MiB exact; up {total / MIB / up:.0f} MiB/s, down {total / MIB / down:.0f} MiB/s; "
        f"process peak {base:.0f} MiB at start, {peak_up:.0f} after upload, {peak:.0f} after download"
    )


async def main() -> int:
    big = int(sys.argv[sys.argv.index("--big") + 1]) if "--big" in sys.argv else 0
    print(f"live PBS {CFG['host']} datastore {CFG['datastore']}, group {GROUP}")
    await cleanup()
    only_big = "--only-big" in sys.argv
    for name, fn in [] if only_big else [
        ("sizes round trip", t_sizes),
        ("content shapes round trip", t_shapes),
        ("listing and metadata", t_listing_and_meta),
        ("same-second back-to-back uploads", t_same_second_sequential),
        ("concurrent uploads to one group", t_concurrent_same_group),
        ("explicit duplicate time refused", t_explicit_duplicate_time),
        ("time older than newest snapshot", t_older_than_latest),
        ("clock behind the last backup", t_clock_behind),
        ("permissions (Backup vs PowerUser)", t_permissions),
        ("auth, pin, namespace, datastore errors", t_auth_and_pins),
        ("upload cut at 12 points", t_cuts_on_real_pbs),
        ("download cut at 4 points", t_download_cuts_on_real_pbs),
        ("hung link detected", t_stall_on_real_pbs),
        ("slow link", t_slow_link),
    ]:
        await check(name, fn())
    if big:
        await check(f"big {big} MiB", t_big(big))
    n = await cleanup()
    print(f"cleanup: deleted {n} snapshots, left {await remaining()}")
    bad = [r for r in results if not r[1]]
    print(f"{len(results) - len(bad)} passed, {len(bad)} failed")
    return 1 if bad else 0


sys.exit(asyncio.run(main()))
