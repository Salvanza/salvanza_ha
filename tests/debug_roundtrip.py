"""Run one round trip against the fake server outside pytest, with timing, to find hangs."""

import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "custom_components" / "salvanza_pbs_backup")]

import aiohttp  # noqa: E402

from fake_pbs import FakePbs  # noqa: E402
from pbs_client import CHUNK_SIZE, PbsClient, PbsConfig  # noqa: E402


async def source(data, step=700_000):
    for i in range(0, len(data), step):
        yield data[i : i + step]


async def main() -> None:
    pbs = FakePbs()
    await pbs.start()
    cfg = PbsConfig(pbs.host, pbs.port, pbs.datastore, pbs.token, pbs.secret, pbs.fingerprint, backup_id="home")
    async with aiohttp.ClientSession() as http:
        c = PbsClient(cfg, http)
        data = os.urandom(CHUNK_SIZE * 2 + 12345)
        t = time.time()
        print("upload...", flush=True)
        bt = await asyncio.wait_for(c.upload(source(data), len(data), {"a": 1}), 40)
        print("uploaded", round(time.time() - t, 2), flush=True)
        print(await asyncio.wait_for(c.list_snapshots(), 10), flush=True)
        print(await asyncio.wait_for(c.read_meta(bt), 10), flush=True)
        out = bytearray()
        async for part in c.download(bt):
            out.extend(part)
        print("downloaded", len(out) == len(data), bytes(out) == data, round(time.time() - t, 2), flush=True)
    await pbs.stop()


asyncio.run(main())
