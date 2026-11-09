"""Live round trip against the throwaway test PBS: upload, list, read back, delete."""

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "salvanza_pbs_backup"))

from pbs_client import PbsClient, PbsConfig, PbsError  # noqa: E402

CFG = json.loads((ROOT / ".test-config.json").read_text())


def config(which: str) -> PbsConfig:
    return PbsConfig(
        host=CFG["host"],
        port=CFG["port"],
        datastore=CFG["datastore"],
        auth_id=CFG[which]["auth_id"],
        secret=CFG[which]["secret"],
        fingerprint=CFG["fingerprint"],
        backup_id="ha-proto-test",
    )


async def source(data: bytes, step: int = 1_000_000):
    for i in range(0, len(data), step):
        yield data[i : i + step]


async def main() -> None:
    size = int(sys.argv[1]) if len(sys.argv) > 1 else 9_500_000
    data = os.urandom(size)
    want = hashlib.sha256(data).hexdigest()
    meta = {"backup_id": "abc123", "name": "Test backup", "size": size, "protected": True}

    c = PbsClient(config("backup"))
    await c.test_connection()
    print("connection ok")

    t0 = time.time()
    last = 0

    def progress(n: int) -> None:
        nonlocal last
        last = n

    bt = await c.upload(source(data), size, meta, progress)
    dt = time.time() - t0
    print(f"upload ok, snapshot {bt}, {size/1e6:.1f} MB in {dt:.1f}s ({size/1e6/dt:.1f} MB/s)")

    snaps = await c.list_snapshots()
    print("listed", [(s["backup-time"], s.get("size")) for s in snaps][:3])
    print("meta:", await c.read_meta(bt))

    got = hashlib.sha256()
    n = 0
    t0 = time.time()
    async for part in c.download(bt):
        got.update(part)
        n += len(part)
    dt = time.time() - t0
    print(f"download {n} bytes in {dt:.1f}s ({n/1e6/dt:.1f} MB/s), match: {got.hexdigest() == want}")

    try:
        await c.delete_snapshot(bt)
        print("delete with Backup role: OK (unexpected)")
    except PbsError as err:
        print("delete with Backup role refused:", str(err)[:120])
    await c.close()

    f = PbsClient(config("full"))
    await f.delete_snapshot(bt)
    print("delete with PowerUser role: OK")
    print("left:", len(await f.list_snapshots()))
    await f.close()


asyncio.run(main())
