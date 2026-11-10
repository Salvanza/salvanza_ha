"""Byte-exact round trips: whatever HA hands over must come back identical, for every size,
content shape and stream shape the integration can meet. Runs against the fake PBS."""

import hashlib
import os

import pytest

import pbs_client
from pbs_client import CHUNK_SIZE, PbsClient, PbsConfig, PbsError

K = 1024


def cfg(pbs, **kw) -> PbsConfig:
    base = dict(
        host=pbs.host, port=pbs.port, datastore=pbs.datastore, auth_id=pbs.token, secret=pbs.secret,
        fingerprint=pbs.fingerprint, backup_id="home",
    )
    base.update(kw)
    return PbsConfig(**base)


def shape_parts(data: bytes, step: int, with_empty: bool = False):
    async def gen():
        for i in range(0, len(data), step):
            if with_empty and (i // step) % 3 == 0:
                yield b""
            yield data[i : i + step]

    return gen()


async def collect(stream) -> bytes:
    out = bytearray()
    async for part in stream:
        out.extend(part)
    return bytes(out)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---- sizes around every boundary that matters ---------------------------------------

SIZES = [
    1, 2, 511, 512, 4095, 4096, 4097,
    CHUNK_SIZE - 1, CHUNK_SIZE, CHUNK_SIZE + 1,
    2 * CHUNK_SIZE - 1, 2 * CHUNK_SIZE, 2 * CHUNK_SIZE + 1,
    pbs_client.UPLOAD_PARALLEL * CHUNK_SIZE, pbs_client.UPLOAD_PARALLEL * CHUNK_SIZE + 1,
    (pbs_client.UPLOAD_PARALLEL + 1) * CHUNK_SIZE - 1,
    7 * CHUNK_SIZE + 123,
]


@pytest.mark.parametrize("size", SIZES)
async def test_size_round_trip(pbs, http, size):
    c = PbsClient(cfg(pbs), http)
    data = os.urandom(size)
    bt = await c.upload(shape_parts(data, 1_300_000), size, {"size": size})
    got = await collect(c.download(bt))
    assert len(got) == size
    assert sha(got) == sha(data)
    await c.close()


# ---- content shapes -----------------------------------------------------------------


def contents(size: int) -> dict[str, bytes]:
    return {
        "zeros": bytes(size),
        "ones": b"\xff" * size,
        "repeat-chunk": (os.urandom(CHUNK_SIZE) * (size // CHUNK_SIZE + 1))[:size],
        "repeat-short": (b"home assistant " * (size // 15 + 1))[:size],
        "random": os.urandom(size),
        "half-zero-half-random": bytes(size // 2) + os.urandom(size - size // 2),
        "tar-like": b"".join((b"homeassistant.tar.gz".ljust(100, b"\0") + os.urandom(412)) for _ in range(size // 512 + 1))[:size],
    }


@pytest.mark.parametrize("kind", ["zeros", "ones", "repeat-chunk", "repeat-short", "random", "half-zero-half-random", "tar-like"])
async def test_content_shapes(pbs, http, kind):
    c = PbsClient(cfg(pbs), http)
    size = 3 * CHUNK_SIZE + 4321
    data = contents(size)[kind]
    bt = await c.upload(shape_parts(data, 1_000_000), size, {})
    assert sha(await collect(c.download(bt))) == sha(data)
    await c.close()


# ---- how HA hands the stream over ------------------------------------------------------


@pytest.mark.parametrize(
    "step,with_empty",
    [(1, False), (7, False), (4096, False), (CHUNK_SIZE - 1, False), (CHUNK_SIZE, False), (CHUNK_SIZE + 1, False), (3 * CHUNK_SIZE, False), (100_000, True)],
)
async def test_stream_shapes(pbs, http, step, with_empty):
    c = PbsClient(cfg(pbs), http)
    size = 9_000 if step == 1 else 2 * CHUNK_SIZE + 99
    data = os.urandom(size)
    bt = await c.upload(shape_parts(data, step, with_empty), size, {})
    assert sha(await collect(c.download(bt))) == sha(data)
    await c.close()


# ---- the index is written in batches of 128: test around that edge with small chunks ----


@pytest.mark.parametrize("chunks", [127, 128, 129, 255, 256, 257])
async def test_index_batches(pbs, http, monkeypatch, chunks):
    monkeypatch.setattr(pbs_client, "CHUNK_SIZE", 4096)
    c = PbsClient(cfg(pbs), http)
    size = chunks * 4096 - 17
    data = os.urandom(size)
    bt = await c.upload(shape_parts(data, 50_000), size, {})
    assert sha(await collect(c.download(bt))) == sha(data)
    await c.close()


# ---- the data is not changed on the way, even when the server has a problem -----------


async def test_download_detects_a_chunk_with_wrong_content(pbs, http):
    """A server (or a disk) that returns a damaged chunk with a valid frame must not be believed."""
    c = PbsClient(cfg(pbs), http)
    data = os.urandom(CHUNK_SIZE + 5)
    bt = await c.upload(shape_parts(data, 1_000_000), len(data), {})
    pbs.corrupt_chunk_downloads = True
    with pytest.raises(PbsError):
        await collect(c.download(bt))
    await c.close()


async def test_two_uploads_one_download_each(pbs, http):
    c = PbsClient(cfg(pbs), http)
    a, b = os.urandom(CHUNK_SIZE + 1), os.urandom(CHUNK_SIZE * 2)
    ta = await c.upload(shape_parts(a, 900_000), len(a), {"n": "a"}, backup_time=5000)
    tb = await c.upload(shape_parts(b, 900_000), len(b), {"n": "b"}, backup_time=5001)
    assert sha(await collect(c.download(ta))) == sha(a)
    assert sha(await collect(c.download(tb))) == sha(b)
    assert await c.read_meta(ta) == {"n": "a"} and await c.read_meta(tb) == {"n": "b"}
    await c.close()


async def test_metadata_with_unicode_and_size(pbs, http):
    c = PbsClient(cfg(pbs), http)
    meta = {"name": "Sicherung über ☃ \U0001f3e0", "extra_metadata": {"k" * 50: "v" * 50_000}, "n": list(range(2000))}
    bt = await c.upload(shape_parts(b"x" * 10, 10), 10, meta)
    assert await c.read_meta(bt) == meta
    await c.close()
