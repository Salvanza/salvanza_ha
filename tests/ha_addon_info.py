"""Print an add-on's current options and schema (no secrets involved)."""

import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / ".test-config.json").read_text())["ha"]
SLUG = sys.argv[1]


async def main() -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(CFG["base"] + "/api/websocket") as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": CFG["token"]})
            await ws.receive_json()
            await ws.send_json({"id": 1, "type": "supervisor/api", "endpoint": f"/addons/{SLUG}/info", "method": "get"})
            res = await ws.receive_json()
            d = res["result"]
            print("state", d.get("state"), "version", d.get("version"))
            print("network", d.get("network"), "host_network", d.get("host_network"))
            print("options", json.dumps(d.get("options"))[:800].replace(d["options"]["authorized_keys"][0] if d["options"].get("authorized_keys") else "", "<key>"))
            print("schema", json.dumps(d.get("schema"))[:1500])


asyncio.run(main())
