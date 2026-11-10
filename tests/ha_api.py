"""Small helper CLI for the HA test VM (REST). Usage: ha_api.py <restart|flow-start|flow-step|entries|backups|backup-now|log> [json]"""

import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
FULL = json.loads((ROOT / ".test-config.json").read_text())
CFG = FULL["ha"]
H = {"Authorization": f"Bearer {CFG['token']}"}
B = CFG["base"]


async def main() -> None:
    cmd = sys.argv[1]
    arg = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    async with aiohttp.ClientSession() as s:
        if cmd == "restart":
            async with s.post(B + "/api/services/homeassistant/restart", headers=H) as r:
                print(r.status)
        elif cmd == "flow-start":
            async with s.post(B + "/api/config/config_entries/flow", headers=H, json={"handler": "salvanza_pbs_backup"}) as r:
                print(r.status, json.dumps(await r.json())[:1500])
        elif cmd == "flow-run":
            which = arg.get("token", "backup")
            async with s.post(B + "/api/config/config_entries/flow", headers=H, json={"handler": "salvanza_pbs_backup"}) as r:
                fid = (await r.json())["flow_id"]
            body = {
                "host": FULL["host"], "port": FULL["port"], "datastore": FULL["datastore"], "namespace": "",
                "auth_id": FULL[which]["auth_id"], "secret": FULL[which]["secret"], "backup_id": arg.get("backup_id", "ha-test"),
            }
            async with s.post(B + f"/api/config/config_entries/flow/{fid}", headers=H, json=body) as r:
                d = await r.json()
                print("step1", r.status, d.get("type"), d.get("step_id"), d.get("errors"), (d.get("description_placeholders") or {}).get("fingerprint"))
            if d.get("step_id") == "fingerprint":
                async with s.post(B + f"/api/config/config_entries/flow/{fid}", headers=H, json={}) as r:
                    d = await r.json()
                    print("step2", r.status, d.get("type"), d.get("errors"), d.get("title"))
        elif cmd == "flow-step":
            fid = arg.pop("flow_id")
            async with s.post(B + f"/api/config/config_entries/flow/{fid}", headers=H, json=arg) as r:
                d = await r.json()
                d.pop("data", None) if False else None
                print(r.status, json.dumps({k: v for k, v in d.items() if k != "data"})[:1500])
        elif cmd == "entries":
            async with s.get(B + "/api/config/config_entries/entry", headers=H) as r:
                for e in await r.json():
                    if e["domain"] == "salvanza_pbs_backup":
                        print(e["entry_id"], e["state"], e.get("reason"), e["title"])
        elif cmd == "log":
            async with s.get(B + "/api/error_log", headers=H) as r:
                text = await r.text()
                lines = [l for l in text.splitlines() if "salvanza" in l.lower() or "backup" in l.lower()]
                print("\n".join(lines[-int(arg.get("n", 25)) :]))
        else:
            async with s.ws_connect(B + "/api/websocket") as ws:
                await ws.receive_json()
                await ws.send_json({"type": "auth", "access_token": CFG["token"]})
                await ws.receive_json()
                msg = {"id": 1, **arg} if cmd == "ws" else None
                if cmd == "backups":
                    msg = {"id": 1, "type": "backup/info"}
                elif cmd == "backup-now":
                    msg = {"id": 1, "type": "backup/generate", "agent_ids": arg["agent_ids"], "name": arg.get("name", "PBS test"), "include_homeassistant": True, "include_database": True, "include_folders": arg.get("folders", []), "password": arg.get("password")}
                await ws.send_json(msg)
                while True:
                    res = await ws.receive_json()
                    if res.get("id") == 1:
                        print(json.dumps(res)[:3000])
                        if cmd != "backup-now" or res.get("type") == "result":
                            break


asyncio.run(main())
