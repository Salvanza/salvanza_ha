"""Timing and queueing checks on the REAL Home Assistant test VM (HAOS) against the real test PBS, shaped like a real
installation: one big automatic backup (the size of a typical full backup), a second backup asked for while it runs
(what "update all" does when it hits an add-on that wants a pre-update backup), and a burst of small partial backups
one after another (a run of pre-update backups).

    .venv\\Scripts\\python.exe tests\\ha_queue.py [--big MB] [--small N]

Needs the same as tests/ha_e2e.py: the integration deployed with a backup location set up, .test-config.json and the
SALVANZA_TEST_HAOS environment variable. Prints results only, never a secret. Everything it creates is removed."""

from __future__ import annotations

import asyncio
import json
import sys
import time

import aiohttp
import ha_e2e as e
from ha_e2e import Ws, agents, delete, haos, record, wait_idle

NAME = "e2e-queue"


def addon_slug() -> str:
    out = haos("ha addons --raw-json")
    data = json.loads(out)["data"]["addons"]
    installed = [a for a in data if a.get("installed") or a.get("version")]
    return (installed or data)[0]["slug"]


def partial(name: str, agent_ids: list[str], slug: str) -> dict:
    """What Home Assistant asks for before an add-on update: one add-on, no database, no configuration."""
    return {"type": "backup/generate", "agent_ids": agent_ids, "name": name, "include_homeassistant": False,
            "include_database": False, "include_folders": [], "include_all_addons": False, "include_addons": [slug],
            "password": None}


async def info(ws: Ws) -> dict:
    return (await ws.call({"type": "backup/info"}))["result"]


async def big_then_second(ws: Ws, a: dict, slug: str, mb: int) -> str:
    haos(f"dd if=/dev/urandom of=/share/{NAME}-big.bin bs=1M count={mb} 2>/dev/null")
    t0 = time.monotonic()
    res = await ws.call({"type": "backup/generate", "agent_ids": [e.LOCAL, a["pbs"]], "name": f"{NAME}-big",
                         "include_homeassistant": True, "include_database": True, "include_folders": ["share"],
                         "include_all_addons": False, "password": None})
    assert res.get("success"), f"the big backup was refused: {res}"
    # wait until it is really running, then ask for a second one the way an add-on update would
    for _ in range(60):
        if (await info(ws)).get("state") != "idle":
            break
        await asyncio.sleep(1)
    second = await ws.call(partial(f"{NAME}-second", [a["pbs"]], slug))
    refused = not second.get("success")
    msg = str((second.get("error") or {}).get("message", second))[:90]
    await wait_idle(ws, 3600)
    secs = time.monotonic() - t0
    i = await info(ws)
    big = next((b for b in i["backups"] if b["name"] == f"{NAME}-big"), None)
    assert big, "the big backup was not kept"
    assert a["pbs"] in big["agents"], f"the big backup did not reach the PBS (failed: {big.get('failed_agent_ids')})"
    size = big["agents"][a["pbs"]]["size"]
    kept_second = any(b["name"] == f"{NAME}-second" for b in i["backups"])
    return (f"{size / 1e6:.0f} MB to local and PBS in {secs:.0f} s ({size / 1e6 / secs:.0f} MB/s overall); "
            f"second request while it ran: {'refused by Home Assistant' if refused else 'accepted'} [{msg}]; "
            f"second backup kept: {kept_second}")


async def burst_sequential(ws: Ws, a: dict, slug: str, n: int) -> str:
    times = []
    t_all = time.monotonic()
    for k in range(n):
        await wait_idle(ws, 120)
        t0 = time.monotonic()
        res = await ws.call(partial(f"{NAME}-seq{k}", [a["pbs"]], slug))
        assert res.get("success"), f"backup {k} refused: {res}"
        await wait_idle(ws, 600)
        times.append(time.monotonic() - t0)
    i = await info(ws)
    stored = [b for b in i["backups"] if b["name"].startswith(f"{NAME}-seq") and a["pbs"] in b["agents"]]
    failed = [b["name"] for b in i["backups"] if b["name"].startswith(f"{NAME}-seq") and b.get("failed_agent_ids")]
    assert len(stored) == n, f"{len(stored)} of {n} reached the PBS, failed: {failed}"
    size = stored[0]["agents"][a["pbs"]]["size"]
    return (f"{n} back-to-back partial backups ({size / 1e6:.1f} MB each) all on the PBS; "
            f"each {min(times):.1f} to {max(times):.1f} s, {time.monotonic() - t_all:.0f} s in all")


async def burst_concurrent(ws: Ws, a: dict, slug: str, n: int) -> str:
    await wait_idle(ws, 120)
    results = []
    for k in range(n):  # asked for at once, as an "update all" does
        results.append(await ws.call(partial(f"{NAME}-par{k}", [a["pbs"]], slug)))
    accepted = [k for k, r in enumerate(results) if r.get("success")]
    await wait_idle(ws, 600)
    i = await info(ws)
    kept = [b for b in i["backups"] if b["name"].startswith(f"{NAME}-par") and a["pbs"] in b["agents"]]
    assert len(kept) == len(accepted), f"{len(accepted)} accepted but {len(kept)} on the PBS"
    return (f"{n} asked at once: {len(accepted)} accepted, {n - len(accepted)} refused as busy by Home Assistant; "
            f"every accepted one is on the PBS")


async def main() -> int:
    big = int(sys.argv[sys.argv.index("--big") + 1]) if "--big" in sys.argv else 2900
    small = int(sys.argv[sys.argv.index("--small") + 1]) if "--small" in sys.argv else 8
    async with aiohttp.ClientSession() as s:
        async with Ws(s) as ws:
            ag = await agents(ws)
            e.LOCAL = next(k for k in ("hassio.local", "backup.local") if k in ag)
            pbs_ids = [k for k in ag if k.startswith("salvanza_pbs_backup.")]
            assert pbs_ids, "the integration has no backup location in this Home Assistant"
            a = {"pbs": pbs_ids[0]}
            slug = addon_slug()
            print("HA", haos("ha core info | grep '^version:'"), "| add-on used for the small backups:", slug, flush=True)
            try:
                for name, coro in [
                    (f"{big} MB full backup to local and PBS, a second request while it runs", lambda: big_then_second(ws, a, slug, big)),
                    (f"{small} partial backups one after another", lambda: burst_sequential(ws, a, slug, small)),
                    ("4 partial backups asked for at once", lambda: burst_concurrent(ws, a, slug, 4)),
                ]:
                    try:
                        record(name, True, await coro())
                    except AssertionError as err:
                        record(name, False, f"assert: {err}")
                    except Exception as err:  # noqa: BLE001
                        record(name, False, f"{type(err).__name__}: {str(err)[:300]}")
                    try:
                        await wait_idle(ws, 900)
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                haos(f"rm -f /share/{NAME}-big.bin")
                async with Ws(s) as ws2:
                    try:
                        for b in (await info(ws2))["backups"]:
                            if b["name"].startswith(NAME):
                                await delete(ws2, b["backup_id"])
                    except Exception as err:  # noqa: BLE001
                        print("cleanup of backups:", err)
    bad = [r for r in e.results if not r[1]]
    print(f"\n{len(e.results) - len(bad)} passed, {len(bad)} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
