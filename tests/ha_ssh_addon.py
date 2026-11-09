"""Install and start the official Terminal & SSH add-on on the test VM with Mick's key."""

import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / ".test-config.json").read_text())["ha"]
KEY = Path(sys.argv[1]).read_text().strip()


async def call(ws, n: int, endpoint: str, method: str = "get", data: dict | None = None):
    msg = {"id": n, "type": "supervisor/api", "endpoint": endpoint, "method": method}
    if data is not None:
        msg["data"] = data
    msg["timeout"] = 600
    await ws.send_json(msg)
    while True:
        res = await ws.receive_json()
        if res.get("id") == n:
            return res


async def main() -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(CFG["base"] + "/api/websocket") as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": CFG["token"]})
            print((await ws.receive_json())["type"])
            r = await call(ws, 1, "/store/reload", "post")
            print("store reload", r.get("success"))
            r = await call(ws, 2, "/addons/core_ssh/install", "post")
            print("install", r.get("success"), (r.get("error") or {}).get("message", ""))
            r = await call(
                ws,
                3,
                "/addons/core_ssh/options",
                "post",
                {"options": {"authorized_keys": [KEY], "password": "", "apks": [], "server": {"tcp_forwarding": False}}, "network": {"22/tcp": 22}},
            )
            print("options", r.get("success"), (r.get("error") or {}).get("message", ""))
            r = await call(ws, 4, "/addons/core_ssh/restart", "post")
            print("start", r.get("success"), (r.get("error") or {}).get("message", ""))


asyncio.run(main())
