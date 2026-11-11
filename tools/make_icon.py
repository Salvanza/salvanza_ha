"""Renders the integration's brand images from the Salvanza app icon (tools/salvanza-icon.svg, the same artwork as
the app's window, desktop shortcut and installer): icon.png at 256 pixels and icon@2x.png at 512, transparent corners.
Home Assistant shows the icon on the integration's card, in the backup locations and in the add-integration list.

    .venv\\Scripts\\python.exe tools\\make_icon.py
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
BRAND = HERE.parent / "custom_components" / "salvanza_pbs_backup" / "brand"
SVG = (HERE / "salvanza-icon.svg").read_text(encoding="utf-8")


async def main() -> None:
    BRAND.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="msedge", headless=True)
        for size, name in ((256, "icon.png"), (512, "icon@2x.png")):
            page = await browser.new_page(viewport={"width": size, "height": size})
            await page.set_content(
                f"<html><body style='margin:0;background:transparent'>"
                f"<div style='width:{size}px;height:{size}px'>{SVG.replace('<svg ', f'<svg width=\"{size}\" height=\"{size}\" ', 1)}</div>"
                f"</body></html>"
            )
            await page.screenshot(path=str(BRAND / name), omit_background=True, clip={"x": 0, "y": 0, "width": size, "height": size})
            await page.close()
            print("wrote", BRAND / name)
        await browser.close()


asyncio.run(main())
