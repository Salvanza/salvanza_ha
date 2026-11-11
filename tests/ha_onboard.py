"""Onboard the throwaway HAOS test VM and mint a long-lived token. Secrets go to
.test-config.json only (git-ignored), never to the console."""

import asyncio
import json
import secrets
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
CFGFILE = ROOT / ".test-config.json"
if len(sys.argv) < 2:
    raise SystemExit("usage: ha_onboard.py http://<address of the Home Assistant test instance>")
BASE = sys.argv[1]
CLIENT = BASE + "/"


async def main() -> None:
    cfg = json.loads(CFGFILE.read_text())
    password = secrets.token_urlsafe(18)
    async with aiohttp.ClientSession() as s:
        async with s.get(BASE + "/api/onboarding") as r:
            steps = await r.json()
        print("steps", steps)
        if not any(st["step"] == "user" and not st["done"] for st in steps):
            raise SystemExit("already onboarded")
        async with s.post(
            BASE + "/api/onboarding/users",
            json={"client_id": CLIENT, "name": "Tester", "username": "tester", "password": password, "language": "en"},
        ) as r:
            code = (await r.json())["auth_code"]
        async with s.post(
            BASE + "/auth/token",
            data={"grant_type": "authorization_code", "code": code, "client_id": CLIENT},
        ) as r:
            access = (await r.json())["access_token"]
        h = {"Authorization": f"Bearer {access}"}
        for step, body in (
            ("core_config", {}),
            ("analytics", {}),
            ("integration", {"client_id": CLIENT, "redirect_uri": CLIENT + "?auth_callback=1"}),
        ):
            async with s.post(f"{BASE}/api/onboarding/{step}", json=body, headers=h) as r:
                print(step, r.status)
        async with s.ws_connect(BASE + "/api/websocket") as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": access})
            await ws.receive_json()
            await ws.send_json(
                {"id": 1, "type": "auth/long_lived_access_token", "client_name": "salvanza-dev", "lifespan": 30}
            )
            res = await ws.receive_json()
            llat = res["result"]
    cfg["ha"] = {"base": BASE, "username": "tester", "password": password, "token": llat}
    CFGFILE.write_text(json.dumps(cfg, indent=2))
    print("onboarded; token stored in .test-config.json")


asyncio.run(main())
