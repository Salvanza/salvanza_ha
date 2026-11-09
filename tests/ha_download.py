"""Download a backup from HA through the PBS agent and check it is a valid tar."""

import asyncio
import hashlib
import json
import sys
import tarfile
import io
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / ".test-config.json").read_text())["ha"]
H = {"Authorization": f"Bearer {CFG['token']}"}


async def main() -> None:
    bid, agent = sys.argv[1], sys.argv[2]
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{CFG['base']}/api/backup/download/{bid}?agent_id={agent}", headers=H) as r:
            data = await r.read()
            print("status", r.status, "bytes", len(data), "sha256", hashlib.sha256(data).hexdigest()[:16])
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        print("tar members:", [m.name for m in t.getmembers()][:8])


asyncio.run(main())
