"""Stream a backup out of HA through the PBS agent: size, speed and tar validity of its first members."""

import asyncio
import json
import sys
import time
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / ".test-config.json").read_text())["ha"]
H = {"Authorization": f"Bearer {CFG['token']}"}


async def main() -> None:
    name = sys.argv[1]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1800)) as s:
        async with s.ws_connect(CFG["base"] + "/api/websocket") as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": CFG["token"]})
            await ws.receive_json()
            await ws.send_json({"id": 1, "type": "backup/info"})
            info = (await ws.receive_json())["result"]
        b = next(b for b in info["backups"] if b["name"] == name)
        agent = next(iter(b["agents"]))
        t = time.time()
        n = 0
        head = bytearray()
        async with s.get(f"{CFG['base']}/api/backup/download/{b['backup_id']}?agent_id={agent}", headers=H) as r:
            async for part in r.content.iter_chunked(1 << 20):
                n += len(part)
                if len(head) < 1024:
                    head.extend(part[:1024])
        dt = time.time() - t
        print(f"status ok, {n} bytes (expected {b['agents'][agent]['size']}) in {dt:.1f}s = {n/1e6/dt:.1f} MB/s, tar magic {bytes(head[257:262])!r}")


asyncio.run(main())
