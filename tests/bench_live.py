"""Throughput of upload and download against the test PBS for several parallelism settings."""

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "salvanza_pbs_backup"))
import pbs_client  # noqa: E402
from pbs_client import PbsClient, PbsConfig  # noqa: E402

CFG = json.loads((ROOT / ".test-config.json").read_text())
SIZE = int(sys.argv[1]) if len(sys.argv) > 1 else 160_000_000


async def source(data, step=1_000_000):
    for i in range(0, len(data), step):
        yield data[i : i + step]


async def main() -> None:
    data = os.urandom(SIZE)
    want = hashlib.sha256(data).digest()
    cfg = PbsConfig(CFG["host"], CFG["port"], CFG["datastore"], CFG["backup"]["auth_id"], CFG["backup"]["secret"], CFG["fingerprint"], backup_id="ha-bench")
    for n in (1, 2, 4, 8):
        pbs_client.UPLOAD_PARALLEL = n
        pbs_client.DOWNLOAD_PARALLEL = n
        c = PbsClient(cfg)
        t = time.time()
        bt = await c.upload(source(data), SIZE, {"n": n})
        up = SIZE / 1e6 / (time.time() - t)
        t = time.time()
        h = hashlib.sha256()
        async for part in c.download(bt):
            h.update(part)
        down = SIZE / 1e6 / (time.time() - t)
        print(f"parallel {n}: up {up:5.1f} MB/s  down {down:5.1f} MB/s  ok={h.digest() == want}", flush=True)
        await c.delete_snapshot(bt)
        await c.close()


asyncio.run(main())
