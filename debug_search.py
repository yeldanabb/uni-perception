"""Диагностика поиска TikTok: печатает, что именно отвечает сервер.
Запуск (Chrome с --remote-debugging-port=9222 уже открыт и ты вошла в TikTok):
    python debug_search.py "кбту"
"""
import asyncio
import sys
import urllib.parse

from playwright.async_api import async_playwright

QUERY = sys.argv[1] if len(sys.argv) > 1 else "кбту"


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp("http://localhost:9222")
        page = await browser.contexts[0].new_page()

        async def on_response(resp):
            if "/api/search/" not in resp.url:
                return
            name = resp.url.split("?")[0].replace("https://www.tiktok.com", "")
            try:
                data = await resp.json()
            except Exception as e:  # noqa: BLE001
                print(f"[{resp.status}] {name}: не JSON ({str(e)[:60]})")
                return
            keys = list(data.keys()) if isinstance(data, dict) else type(data).__name__
            rows = data.get("data") if isinstance(data, dict) else None
            print(f"[{resp.status}] {name}")
            print("    ключи ответа:", keys)
            print("    status_code:", data.get("status_code"), "| status_msg:", data.get("status_msg"),
                  "| has_more:", data.get("has_more"))
            print("    строк в data:", len(rows) if isinstance(rows, list) else rows)
            if isinstance(rows, list) and rows:
                first = rows[0]
                print("    первая строка, ключи:", list(first.keys()) if isinstance(first, dict) else first)

        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))
        await page.goto("https://www.tiktok.com/search/video?q=" + urllib.parse.quote(QUERY),
                        wait_until="domcontentloaded")
        await asyncio.sleep(10)
        vp = page.viewport_size or {"width": 1200, "height": 800}
        await page.mouse.move(vp["width"] / 2, vp["height"] / 2)
        for _ in range(3):
            await page.mouse.wheel(0, 2500)
            await asyncio.sleep(4)
        print("Заголовок окна:", await page.title())
        await page.close()


asyncio.run(main())
