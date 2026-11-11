"""Takes the README's screenshots from the HAOS test VM, with a scripted browser.

    .venv\\Scripts\\python.exe tools\\screenshots.py

Needs: the integration set up in the test Home Assistant, .test-config.json (git-ignored; the Home Assistant login
and the test PBS token are read from it and typed into the page, never printed), Microsoft Edge, and the playwright
package. It makes a few backups on the way so the lists are not empty, and names the location for the pictures.
The pictures that show a dialog are cropped to it: the page behind lists what Home Assistant found on the network."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
from playwright.async_api import Page, async_playwright

ROOT = Path(__file__).resolve().parent.parent
FULL = json.loads((ROOT / ".test-config.json").read_text())
HA = FULL["ha"]
BASE = HA["base"]
OUT = ROOT / "docs" / "screenshots"
LOCATION_NAME = "Proxmox Backup Server"
SIZE = {"width": 1280, "height": 800}
DIALOG = {"x": 340, "y": 20, "width": 600, "height": 760}

LABELS = {
    "host": "Host name or address",
    "port": "Port",
    "datastore": "Datastore",
    "auth_id": "API token ID",
    "secret": "API token secret",
    "backup_id": "Backup ID",
}


async def ws_call(session: aiohttp.ClientSession, msg: dict) -> dict:
    async with session.ws_connect(BASE + "/api/websocket", max_msg_size=0) as ws:
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": HA["token"]})
        await ws.receive_json()
        await ws.send_json({"id": 1, **msg})
        while True:
            res = await ws.receive_json()
            if res.get("id") == 1 and res.get("type") == "result":
                return res


async def seed() -> str:
    """Names the location and makes sure a few backups exist on it. Returns the PBS agent id."""
    async with aiohttp.ClientSession() as s:
        agents = (await ws_call(s, {"type": "backup/agents/info"}))["result"]["agents"]
        pbs = next(a["agent_id"] for a in agents if a["agent_id"].startswith("salvanza_pbs_backup."))
        local = next(a["agent_id"] for a in agents if a["agent_id"] in ("hassio.local", "backup.local"))
        resp = await s.get(BASE + "/api/config/config_entries/entry", headers={"Authorization": f"Bearer {HA['token']}"})
        entry = next(e for e in await resp.json() if e["domain"] == "salvanza_pbs_backup")
        await ws_call(s, {"type": "config_entries/update", "entry_id": entry["entry_id"], "title": LOCATION_NAME})
        # the automatic backups on a schedule, kept seven, stored here and on the PBS
        await ws_call(
            s,
            {"type": "backup/config/update",
             "create_backup": {"agent_ids": [local, pbs], "include_addons": None, "include_all_addons": False,
                               "include_database": True, "include_folders": None, "name": None, "password": None},
             "schedule": {"recurrence": "daily", "time": "04:45", "days": []},
             "retention": {"copies": 7, "days": None}},
        )
        info = (await ws_call(s, {"type": "backup/info"}))["result"]
        have = {b["name"] for b in info["backups"]}
        for name in ("Automatic backup 2026.11.0", "Before updating Core 2026.11.0", "Weekly backup"):
            if name in have:
                continue
            for _ in range(120):
                if (await ws_call(s, {"type": "backup/info"}))["result"]["state"] == "idle":
                    break
                await asyncio.sleep(2)
            await ws_call(
                s,
                {"type": "backup/generate", "agent_ids": [local, pbs], "name": name, "include_homeassistant": True,
                 "include_database": True, "include_folders": [], "include_all_addons": False, "password": None},
            )
            for _ in range(120):
                await asyncio.sleep(3)
                if (await ws_call(s, {"type": "backup/info"}))["result"]["state"] == "idle":
                    break
        return pbs


async def login(page: Page) -> None:
    await page.goto(BASE, wait_until="domcontentloaded")
    await page.wait_for_selector("input[name=username]", timeout=60000)
    await page.fill("input[name=username]", HA["username"])
    await page.fill("input[name=password]", HA["password"])
    await page.keyboard.press("Enter")
    await page.wait_for_url(lambda url: "auth_callback" not in url and ("/home" in url or "/lovelace" in url), timeout=60000)
    await page.wait_for_timeout(3000)


async def shot(page: Page, name: str, clip: dict | None = None) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    await page.wait_for_timeout(1500)
    await page.screenshot(path=str(OUT / f"{name}.png"), clip=clip)
    print("saved", name, flush=True)


async def abort_pending_flows() -> None:
    """Closing a form leaves its flow open on Home Assistant, which then refuses to start another."""
    h = {"Authorization": f"Bearer {HA['token']}"}
    async with aiohttp.ClientSession() as s:
        flows = (await ws_call(s, {"type": "config_entries/flow/progress"}))["result"]
        for f in flows:
            if f.get("handler") == "salvanza_pbs_backup":
                async with s.delete(BASE + f"/api/config/config_entries/flow/{f['flow_id']}", headers=h):
                    pass


async def entry_ids() -> set[str]:
    h = {"Authorization": f"Bearer {HA['token']}"}
    async with aiohttp.ClientSession() as s:
        async with s.get(BASE + "/api/config/config_entries/entry", headers=h) as r:
            return {e["entry_id"] for e in await r.json() if e["domain"] == "salvanza_pbs_backup"}


async def remove_extra_entries(keep: set[str]) -> None:
    h = {"Authorization": f"Bearer {HA['token']}"}
    async with aiohttp.ClientSession() as s:
        for eid in await entry_ids() - keep:
            async with s.delete(BASE + f"/api/config/config_entries/entry/{eid}", headers=h):
                pass
    # the backup group it made on the PBS holds no snapshot, so nothing else is left behind


async def open_flow(page: Page) -> None:
    await abort_pending_flows()
    await page.goto(BASE + "/config/integrations/dashboard", wait_until="domcontentloaded")
    await page.wait_for_timeout(3000)
    await page.get_by_role("button", name="Add integration").first.click()
    await page.wait_for_timeout(1500)
    await page.keyboard.type("Salvanza")
    await page.wait_for_timeout(1500)
    # inside the dialog: the page behind it has a card with the same name
    await page.locator("dialog-add-integration").get_by_text("Salvanza for Proxmox Backup Server", exact=False).first.click()
    await page.get_by_text("API token ID", exact=False).first.wait_for(timeout=30000)
    await page.wait_for_timeout(1500)


ORDER = ["host", "port", "datastore", "namespace", "auth_id", "secret", "backup_id"]  # the form's fields, top to bottom


async def fill_form(page: Page, values: dict[str, str]) -> None:
    boxes = page.locator("ha-form input")
    assert await boxes.count() >= len(ORDER), f"the form has {await boxes.count()} fields, expected {len(ORDER)}"
    for key, value in values.items():
        await boxes.nth(ORDER.index(key)).fill(value)


SCROLL_TOP_JS = """() => {
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.scrollTop > 0) el.scrollTop = 0;
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
}"""


async def form_clip(page: Page) -> dict:
    """The form's dialog: the form with its description above and its button below."""
    await page.evaluate(SCROLL_TOP_JS)
    await page.wait_for_timeout(800)
    b = await page.locator("ha-form").first.bounding_box()
    return {"x": b["x"] - 28, "y": max(0, b["y"] - 140), "width": b["width"] + 56, "height": b["height"] + 230}


async def main() -> None:
    async with aiohttp.ClientSession() as s:  # Home Assistant may still be starting
        for _ in range(60):
            try:
                async with s.get(BASE + "/api/", headers={"Authorization": f"Bearer {HA['token']}"}, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status == 200:
                        break
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(5)
    await asyncio.sleep(20)  # and its integrations
    pbs_agent = await seed()
    keep_ids = await entry_ids()
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="msedge", headless=True)
        ctx = await browser.new_context(viewport=SIZE, locale="en-GB", device_scale_factor=1)
        page = await ctx.new_page()
        await login(page)

        # the add-integration search
        await page.goto(BASE + "/config/integrations/dashboard", wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        await page.get_by_role("button", name="Add integration").first.click()
        await page.wait_for_timeout(1500)
        await page.keyboard.type("Salvanza")
        await page.wait_for_timeout(2000)
        await shot(page, "01-add-integration", {"x": 350, "y": 70, "width": 580, "height": 620})
        await page.keyboard.press("Escape")
        await page.set_viewport_size({"width": 1280, "height": 1000})

        # the first form, with example values
        await open_flow(page)
        await fill_form(page, {
            "host": "pbs.example.lan", "port": "8007", "datastore": "backups", "auth_id": "homeassistant@pbs!ha",
            "secret": "00000000-0000-0000-0000-000000000000", "backup_id": "homeassistant",
        })
        await shot(page, "02-connection-details", await form_clip(page))
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(1000)

        # the fingerprint step, with the real test server (the token is typed, never shown)
        await open_flow(page)
        await fill_form(page, {
            "host": FULL["host"], "port": str(FULL["port"]), "datastore": FULL["datastore"],
            "auth_id": FULL["backup"]["auth_id"], "secret": FULL["backup"]["secret"], "backup_id": "ha-screenshots",
        })
        await page.get_by_role("button", name="Submit").click()
        try:
            await page.get_by_text("Trust this server?", exact=False).first.wait_for(timeout=60000)
        except Exception:
            import os

            if os.environ.get("SHOT_DEBUG"):  # where to leave a picture of what the page showed instead
                await page.screenshot(path=os.environ["SHOT_DEBUG"])
            raise
        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.wait_for_timeout(1500)
        await shot(page, "03-fingerprint", {"x": 350, "y": 215, "width": 580, "height": 330})
        # finish the flow (a closed form leaves its flow open), then remove the entry it makes
        await page.get_by_role("button", name="Submit").click()
        await page.wait_for_timeout(5000)
        await page.keyboard.press("Escape")
        await remove_extra_entries(keep_ids)
        await page.wait_for_timeout(1500)

        # the integration's own page
        await page.goto(BASE + "/config/integrations/integration/salvanza_pbs_backup", wait_until="domcontentloaded")
        await page.wait_for_timeout(4000)
        await shot(page, "04-integration-page")

        # backup settings: locations
        await page.goto(BASE + "/config/backup/settings", wait_until="domcontentloaded")
        await page.wait_for_timeout(5000)
        await page.set_viewport_size({"width": 1280, "height": 1100})
        await page.get_by_text("Locations", exact=False).last.scroll_into_view_if_needed()
        await page.wait_for_timeout(1500)
        await shot(page, "05-backup-settings")
        await page.set_viewport_size({"width": 1280, "height": 800})

        # the backups list and one backup
        await page.goto(BASE + "/config/backup/backups", wait_until="domcontentloaded")
        await page.wait_for_timeout(5000)
        await shot(page, "06-backups-list")
        await page.get_by_text("Automatic backup 2026.11.0", exact=False).first.click()
        await page.wait_for_timeout(4000)
        await page.set_viewport_size({"width": 1280, "height": 1000})
        await page.wait_for_timeout(1500)
        await shot(page, "07-backup-details")

        await browser.close()
    print("done; PBS agent was", pbs_agent)


asyncio.run(main())
