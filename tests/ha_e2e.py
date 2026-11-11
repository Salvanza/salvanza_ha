"""End-to-end checks on the REAL Home Assistant test VM (HAOS), with real backups through the real backup
manager into the real test PBS, and a fault proxy on the Mint VM between HA and the PBS for the failure cases.

    .venv\\Scripts\\python.exe tests\\ha_e2e.py [--big MB] [--only name,name]

Needs: the integration deployed to the test Home Assistant, tests/proxy_server.py running on a helper Linux VM
between it and the test PBS, .test-config.json, and the environment variables SALVANZA_TEST_MINT and
SALVANZA_TEST_HAOS (ssh targets, user@host). Prints results only, never a secret. Everything it creates is removed at the end."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
FULL = json.loads((ROOT / ".test-config.json").read_text())
HA = FULL["ha"]
H = {"Authorization": f"Bearer {HA['token']}"}
BASE = HA["base"]
try:
    MINT = os.environ["SALVANZA_TEST_MINT"]  # ssh target of the Linux helper VM that runs the fault proxy, user@host
    HAOS = os.environ["SALVANZA_TEST_HAOS"]  # ssh target of the Home Assistant OS test VM, root@host
except KeyError as err:
    raise SystemExit(f"set {err.args[0]} (an ssh target, user@host) before running this test") from None
MINT_HOST = MINT.split("@")[-1]
FAULT_ID = "ha-e2e-fault"
results: list[tuple[str, bool, str]] = []
state: dict = {}
LOCAL = "hassio.local"  # HA OS keeps its local backups with the Supervisor; Core and Container use backup.local


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""), flush=True)


def proxy(path: str, body: dict | None = None) -> str:
    cmd = ["ssh", MINT, f"curl -s -m 10 -X POST localhost:18008{path} -d '{json.dumps(body or {})}'"]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout.strip()


def haos(cmd: str, timeout: int = 600) -> str:
    return subprocess.run(["ssh", HAOS, cmd], capture_output=True, text=True, timeout=timeout).stdout.strip()


class Ws:
    def __init__(self, session: aiohttp.ClientSession):
        self.s = session
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.n = 0

    async def __aenter__(self):
        self.ws = await self.s.ws_connect(BASE + "/api/websocket", max_msg_size=0)
        await self.ws.receive_json()
        await self.ws.send_json({"type": "auth", "access_token": HA["token"]})
        await self.ws.receive_json()
        return self

    async def __aexit__(self, *a):
        await self.ws.close()

    async def call(self, msg: dict) -> dict:
        self.n += 1
        await self.ws.send_json({"id": self.n, **msg})
        while True:
            res = await self.ws.receive_json()
            if res.get("id") == self.n and res.get("type") == "result":
                return res


async def wait_idle(ws: Ws, timeout: float) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        info = (await ws.call({"type": "backup/info"}))["result"]
        if info.get("state") == "idle":
            return info
        await asyncio.sleep(2)
    raise TimeoutError(f"backup manager still busy after {timeout:.0f} s")


async def agents(ws: Ws) -> dict[str, str]:
    res = (await ws.call({"type": "backup/agents/info"}))["result"]["agents"]
    return {a["agent_id"]: a.get("name", "") for a in res}


async def generate(ws: Ws, name: str, agent_ids: list[str], password: str | None = None, folders: list[str] | None = None, timeout: float = 900) -> dict:
    """Runs a backup and returns the backup's entry from backup/info (or {} when none was kept)."""
    await wait_idle(ws, 120)
    res = await ws.call(
        {
            "type": "backup/generate", "agent_ids": agent_ids, "name": name, "include_homeassistant": True,
            "include_database": True, "include_folders": folders or [], "include_all_addons": False, "password": password,
        }
    )
    if not res.get("success"):
        raise RuntimeError(f"generate refused: {res}")
    info = await wait_idle(ws, timeout)
    return next((b for b in info["backups"] if b["name"] == name), {})


async def download(s: aiohttp.ClientSession, backup_id: str, agent_id: str) -> tuple[int, str]:
    h = hashlib.sha256()
    n = 0
    async with s.get(f"{BASE}/api/backup/download/{backup_id}?agent_id={agent_id}", headers=H, timeout=aiohttp.ClientTimeout(total=1800)) as r:
        if r.status != 200:
            raise RuntimeError(f"download HTTP {r.status}")
        async for part in r.content.iter_chunked(1 << 20):
            h.update(part)
            n += len(part)
    return n, h.hexdigest()


async def delete(ws: Ws, backup_id: str) -> None:
    await ws.call({"type": "backup/delete", "backup_id": backup_id})


# ---- scenarios ----------------------------------------------------------------------------------


async def compare(s, ws, name: str, pbs_agent: str, password=None, folders=None) -> str:
    b = await generate(ws, name, [LOCAL, pbs_agent], password, folders)
    assert b, "no backup was created"
    assert pbs_agent in b["agents"], f"not stored on the PBS agent (failed: {b.get('failed_agent_ids')})"
    assert LOCAL in b["agents"], "not stored locally"
    ln, lh = await download(s, b["backup_id"], LOCAL)
    pn, ph = await download(s, b["backup_id"], pbs_agent)
    assert ln == pn, f"size differs: local {ln}, PBS {pn}"
    assert lh == ph, "bytes differ between the local copy and the copy restored from PBS"
    assert b["agents"][pbs_agent]["size"] == pn, "the size HA lists for the PBS copy is not the real size"
    state.setdefault("made", []).append(b["backup_id"])
    return f"{pn / 1e6:.1f} MB identical (sha256 {ph[:12]}), protected={b['agents'][pbs_agent].get('protected')}"


async def s_plain(s, ws, a):
    return await compare(s, ws, "e2e-plain", a["pbs"])


async def s_password(s, ws, a):
    return await compare(s, ws, "e2e-protected", a["pbs"], password="e2e-test-password")


async def s_big(s, ws, a):
    mb = state["big_mb"]
    haos(f"dd if=/dev/urandom of=/share/e2e-big.bin bs=1M count={mb} 2>/dev/null; ls -l /share/e2e-big.bin | cut -d' ' -f5")
    state["big_file"] = True
    t0 = time.monotonic()
    out = await compare(s, ws, "e2e-big", a["pbs"], folders=["share"])
    return f"{out}; {time.monotonic() - t0:.0f} s including four transfers"


async def s_pre_update_route(s, ws, a):
    cfg = (await ws.call({"type": "backup/config/info"}))["result"]["config"]
    state["old_cfg"] = cfg["create_backup"]
    new = {"agent_ids": [a["pbs"]], "include_addons": None, "include_all_addons": False, "include_database": True,
           "include_folders": None, "name": "e2e-auto", "password": None}
    await ws.call({"type": "backup/config/update", "create_backup": new})
    await wait_idle(ws, 120)
    res = await ws.call({"type": "backup/generate_with_automatic_settings"})
    assert res.get("success"), res
    info = await wait_idle(ws, 600)
    b = next((b for b in info["backups"] if b["name"] == "e2e-auto"), None)
    assert b and a["pbs"] in b["agents"], "the automatic (pre-update style) backup did not reach the PBS"
    state.setdefault("made", []).append(b["backup_id"])
    n, h = await download(s, b["backup_id"], a["pbs"])
    return f"stored via the automatic-settings route, {n / 1e6:.1f} MB restores"


async def s_delete(s, ws, a):
    made = state["made"][0]
    await delete(ws, made)
    info = (await ws.call({"type": "backup/info"}))["result"]
    assert not any(b["backup_id"] == made for b in info["backups"]), "still listed after delete"
    state["made"].remove(made)
    return "deleted through HA, gone from the listing of every location"


async def fault_backup(s, ws, a, name: str, fault: dict, folders, expect_fail=True, timeout=900):
    proxy("/heal")
    proxy("/set", fault)
    t0 = time.monotonic()
    b = await generate(ws, name, [LOCAL, a["fault"]], None, folders, timeout)
    took = time.monotonic() - t0
    proxy("/heal")
    proxy("/kill")
    assert b, "the local copy was not kept either"
    if expect_fail:
        assert a["fault"] not in b["agents"], "HA lists the faulted location as holding the backup"
    state.setdefault("made", []).append(b["backup_id"])
    return b, took


async def s_cut_upload(s, ws, a):
    folders = ["share"] if state.get("big_file") else None
    b, took = await fault_backup(s, ws, a, "e2e-cut", {"cut_up_after": 60_000_000}, folders)
    await asyncio.sleep(3)
    again = await generate(ws, "e2e-cut-retry", [LOCAL, a["fault"]], None, folders)
    assert a["fault"] in again["agents"], "the retry after the cut did not reach the PBS"
    state.setdefault("made", []).append(again["backup_id"])
    ln, lh = await download(s, again["backup_id"], LOCAL)
    pn, ph = await download(s, again["backup_id"], a["fault"])
    assert lh == ph and ln == pn, "the retried backup differs from the local copy"
    return f"cut after 60 MB: HA kept the local copy and reported the PBS copy failed in {took:.0f} s; the retry is identical ({pn / 1e6:.0f} MB)"


async def s_stall_upload(s, ws, a):
    folders = ["share"] if state.get("big_file") else None
    b, took = await fault_backup(s, ws, a, "e2e-stall", {"stall_up_after": 30_000_000}, folders, timeout=900)
    assert took < 600, f"took {took:.0f} s to give up on a hung link"
    return f"hung link given up on, backup job ended after {took:.0f} s, local copy kept"


async def s_server_down(s, ws, a):
    b, took = await fault_backup(s, ws, a, "e2e-down", {"refuse": True}, None, timeout=300)
    return f"PBS unreachable: reported in {took:.0f} s, local copy kept"


async def s_download_cut(s, ws, a):
    b = await generate(ws, "e2e-dl", [LOCAL, a["fault"]], None, ["share"] if state.get("big_file") else None)
    assert a["fault"] in b["agents"], "setup backup did not reach the PBS"
    state.setdefault("made", []).append(b["backup_id"])
    proxy("/heal")
    proxy("/set", {"cut_down_after": 20_000_000})
    broke = False
    got = 0
    try:
        got, _ = await download(s, b["backup_id"], a["fault"])
    except Exception:  # noqa: BLE001
        broke = True
    proxy("/heal")
    proxy("/kill")
    assert broke or got < b["agents"][a["fault"]]["size"], "a restore cut half way looked complete"
    n, h = await download(s, b["backup_id"], a["fault"])
    ln, lh = await download(s, b["backup_id"], LOCAL)
    assert h == lh, "after the cut the next download is not identical"
    return f"download cut after 20 MB {'raised an error' if broke else 'was short'}; the next download is identical ({n / 1e6:.0f} MB)"


async def s_slow(s, ws, a):
    b, took = await fault_backup(s, ws, a, "e2e-slow", {"rate": 2_000_000}, None, expect_fail=False, timeout=900)
    assert a["fault"] in b["agents"], f"a slow link made the backup fail (failed: {b.get('failed_agent_ids')})"
    return f"backup over a 2 MB/s link succeeded in {took:.0f} s"


async def s_restore(s, ws, a):
    # The disaster case: the backup exists ONLY on the PBS (HA OS stages it temporarily and removes it again).
    # (Restoring from PBS a backup that is also kept locally trips a KeyError '.cloud_backup' inside HA's own
    # Supervisor integration, hassio/backup.py, whatever the backup location is: not this integration.)
    b = await generate(ws, "e2e-restore", [a["pbs"]])
    assert b and a["pbs"] in b["agents"], "setup: the PBS-only backup was not made"
    assert LOCAL not in b["agents"], "setup: the backup is also kept locally"
    state.setdefault("made", []).append(b["backup_id"])
    try:
        res = await ws.call(
            {"type": "backup/restore", "backup_id": b["backup_id"], "agent_id": a["pbs"], "restore_database": True,
             "restore_homeassistant": True, "restore_addons": [], "restore_folders": []}
        )
        assert res.get("success"), res
    except (aiohttp.ClientError, TypeError, ValueError):
        pass  # HA restarts itself to apply the restore and closes the websocket: expected
    # HA restarts itself: wait for it to go down and come back
    await asyncio.sleep(20)
    end = time.monotonic() + 300
    up = False
    while time.monotonic() < end:
        try:
            async with s.get(BASE + "/api/", headers=H, timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status == 200:
                    up = True
                    break
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(5)
    assert up, "Home Assistant did not come back after the restore from PBS"
    await asyncio.sleep(30)  # let the integrations set up again
    async with Ws(s) as ws2:
        listed = (await ws2.call({"type": "backup/info"}))["result"]["backups"]
        assert any(x["backup_id"] == b["backup_id"] and a["pbs"] in x["agents"] for x in listed), \
            "after the restore the backup is no longer listed from the PBS"
    return "restored from the PBS-only copy, Home Assistant came back and still lists the PBS backups"


async def add_fault_entry(s) -> str:
    # an earlier run's restore can bring a proxy entry back: remove any before adding a fresh one
    async with s.get(BASE + "/api/config/config_entries/entry", headers=H) as r:
        for e in await r.json():
            if e["domain"] == "salvanza_pbs_backup" and MINT_HOST in e["title"]:
                async with s.delete(BASE + f"/api/config/config_entries/entry/{e['entry_id']}", headers=H):
                    pass
    async with s.post(BASE + "/api/config/config_entries/flow", headers=H, json={"handler": "salvanza_pbs_backup"}) as r:
        fid = (await r.json())["flow_id"]
    body = {"host": MINT_HOST, "port": 18007, "datastore": FULL["datastore"], "namespace": "",
            "auth_id": FULL["backup"]["auth_id"], "secret": FULL["backup"]["secret"], "backup_id": FAULT_ID}
    async with s.post(BASE + f"/api/config/config_entries/flow/{fid}", headers=H, json=body) as r:
        d = await r.json()
    if d.get("step_id") == "fingerprint":
        async with s.post(BASE + f"/api/config/config_entries/flow/{fid}", headers=H, json={}) as r:
            d = await r.json()
    assert d.get("type") == "create_entry", d
    return d["result"]["entry_id"]


async def main() -> int:
    big = int(sys.argv[sys.argv.index("--big") + 1]) if "--big" in sys.argv else 300
    only = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None
    state["big_mb"] = big
    async with aiohttp.ClientSession() as s:
        async with Ws(s) as ws:
            ag = await agents(ws)
            global LOCAL
            LOCAL = next(k for k in ("hassio.local", "backup.local") if k in ag)
            pbs_ids = [k for k in ag if k.startswith("salvanza_pbs_backup.")]
            print("agents:", sorted(ag))
            assert pbs_ids, "the integration has no backup location in this Home Assistant"
            a = {"pbs": pbs_ids[0]}
            ver = haos("ha core info | grep '^version:'")
            print("HA", ver)
            fault_entry = await add_fault_entry(s)
            await asyncio.sleep(3)
            ag = await agents(ws)
            a["fault"] = next(k for k in ag if k.endswith(fault_entry))
            state["fault_entry"] = fault_entry
            try:
                for name, fn in [
                    ("plain backup identical locally and from PBS", s_plain),
                    ("password-protected backup identical", s_password),
                    ("big backup identical", s_big),
                    ("automatic-settings (pre-update) route", s_pre_update_route),
                    ("delete through HA", s_delete),
                    ("connection cut during upload, then retry", s_cut_upload),
                    ("hung link during upload", s_stall_upload),
                    ("PBS unreachable during backup", s_server_down),
                    ("download cut half way, then retry", s_download_cut),
                    ("slow link", s_slow),
                    ("restore from PBS", s_restore),
                ]:
                    if only and not any(name.startswith(o) for o in only):
                        continue
                    try:
                        detail = await fn(s, ws, a)
                        record(name, True, detail)
                    except AssertionError as err:
                        record(name, False, f"assert: {err}")
                    except Exception as err:  # noqa: BLE001
                        record(name, False, f"{type(err).__name__}: {str(err)[:300]}")
                    try:
                        await asyncio.wait_for(wait_idle(ws, 5), 60)
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                proxy("/heal")
                for _ in range(60):  # HA may still be restarting after the restore
                    try:
                        async with s.get(BASE + "/api/", headers=H, timeout=aiohttp.ClientTimeout(total=5)) as r:
                            if r.status == 200:
                                break
                    except Exception:  # noqa: BLE001
                        pass
                    await asyncio.sleep(5)
                async with Ws(s) as ws2:
                    try:
                        if state.get("old_cfg"):
                            await ws2.call({"type": "backup/config/update", "create_backup": state["old_cfg"]})
                        info = (await ws2.call({"type": "backup/info"}))["result"]
                        for b in info["backups"]:
                            if b["name"].startswith("e2e-"):
                                await delete(ws2, b["backup_id"])
                    except Exception as err:  # noqa: BLE001
                        print("cleanup of backups:", err)
                haos("rm -f /share/e2e-big.bin")
                async with s.delete(BASE + f"/api/config/config_entries/entry/{state['fault_entry']}", headers=H) as r:
                    print("removed the proxy entry:", r.status)
    bad = [r for r in results if not r[1]]
    print(f"{len(results) - len(bad)} passed, {len(bad)} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
