"""Prints how the real test PBS answers a few questions the fake cannot settle. No secrets are printed."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "salvanza_pbs_backup"))

from pbs_client import PbsClient, PbsConfig, PbsError  # noqa: E402

CFG = json.loads((ROOT / ".test-config.json").read_text())


def cfg(which="backup", **kw):
    base = dict(
        host=CFG["host"], port=CFG["port"], datastore=CFG["datastore"], auth_id=CFG[which]["auth_id"],
        secret=CFG[which]["secret"], fingerprint=CFG["fingerprint"], backup_id="ha-live-test",
    )
    base.update(kw)
    return PbsConfig(**base)


async def parts(data):
    yield data


async def main():
    for which in ("backup", "full"):
        c = PbsClient(cfg(which))
        ds = c._ds("namespace")
        try:
            r = await c._rest("GET", ds)
            print(which, "namespace list:", [x.get("ns") for x in r])
        except PbsError as e:
            print(which, "namespace list refused:", str(e)[:120])
        await c.close()
    c = PbsClient(cfg("backup", namespace="no-such-ns"))
    try:
        r = await c._rest("GET", c._ds("snapshots"), c._group())
        print("snapshots in a missing namespace ->", r)
    except PbsError as e:
        print("snapshots in a missing namespace refused:", str(e)[:140])
    try:
        bt = await c.upload(parts(b"x" * 100), 100, {})
        print("upload into a missing namespace ACCEPTED, snapshot", bt)
        f = PbsClient(cfg("full", namespace="no-such-ns"))
        await f.delete_snapshot(bt)
        await f.close()
        print("(deleted again)")
    except PbsError as e:
        print("upload into a missing namespace refused:", str(e)[:140])
    await c.close()
    c = PbsClient(cfg("backup"))
    snaps = await c.list_snapshots()
    print("group has", len(snaps), "snapshots; newest", snaps[0]["backup-time"] if snaps else None)
    await c.close()


asyncio.run(main())
