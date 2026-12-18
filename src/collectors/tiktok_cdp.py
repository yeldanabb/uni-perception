"""Сбор данных TikTok через ТВОЙ настоящий Chrome (подключение по CDP).

Скрипт сам ничего не запрашивает у TikTok. Он открывает в твоём Chrome страницу
поиска, прокручивает её и перехватывает JSON, который страница загружает сама.

ПЕРЕД ЗАПУСКОМ (PowerShell, Chrome закрыть не нужно, профиль отдельный):
  & "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --remote-debugging-port=9222 --user-data-dir="C:\\chrome-tiktok"
В открывшемся окне зайди на tiktok.com и войди в свой аккаунт (если капча, реши её).

ЗАПУСК:
  python -m src.collectors.tiktok_cdp --keywords-file config/keywords.csv --scrolls 5
  python -m src.collectors.tiktok_cdp --query "общежитие" --scrolls 5 --comments
  python -m src.collectors.tiktok_cdp --mode tag --query "kbtu" --debug

ВАЖНО: код не запускался против живого TikTok. Названия адресов API взяты по
памяти о структуре сайта и могут отличаться; ниже есть режим отладки --debug,
он печатает адреса всех перехваченных ответов, чтобы подправить фильтр.
Условия TikTok запрещают автоматический сбор: собирай минимум и малыми порциями.
"""
import argparse
import asyncio
import urllib.parse

from .. import config
from ..storage import save_records
from .tiktok import video_to_record, comment_to_record

VIDEO_KEYS = ("itemList",)


def extract(payload: dict):
    """Достаёт из JSON-ответа видео и комментарии. Возвращает (videos, comments)."""
    videos, comments = [], []
    if not isinstance(payload, dict):
        return videos, comments
    for k in VIDEO_KEYS:
        for v in payload.get(k) or []:
            if isinstance(v, dict):
                videos.append(v)
    # ответ поиска: {"data": [{"type": 1, "item": {...}}, ...]}
    for row in payload.get("data") or []:
        if isinstance(row, dict) and isinstance(row.get("item"), dict):
            videos.append(row["item"])
    for c in payload.get("comments") or []:
        if isinstance(c, dict):
            comments.append(c)
    return videos, comments


def walk_videos(obj, out):
    """Рекурсивно ищет в любом JSON словари, похожие на видео (есть id, desc, author)."""
    if isinstance(obj, dict):
        if "id" in obj and "desc" in obj and "author" in obj:
            out.append(obj)
        else:
            for v in obj.values():
                walk_videos(v, out)
    elif isinstance(obj, list):
        for v in obj:
            walk_videos(v, out)


EMBED_JS = """() => {
  const el = document.querySelector('#__UNIVERSAL_DATA_FOR_REHYDRATION__') ||
             document.querySelector('#SIGI_STATE');
  return el ? el.textContent : null;
}"""


async def collect(queries, scrolls, pause, with_comments, max_videos, port, debug, mode="search",
                  comment_scrolls=4):
    from playwright.async_api import async_playwright

    from collections import Counter

    found_videos = {}    # id -> (dict, keyword)
    found_comments = []  # (dict, video_id, keyword)
    state = {"keyword": "", "video_id": "", "phase": "videos"}
    by_endpoint = Counter()
    # эти адреса отдают рекомендованные/похожие видео, а не результаты запроса
    EXCLUDE = ("/api/related/", "/api/recommend/", "/api/preload/", "/api/explore/")

    async def on_response(resp):
        url = resp.url
        if debug and "/api/" in url:
            print("   [api]", url[:140])
        if "/api/" not in url:
            return
        try:
            data = await resp.json()
        except Exception:  # noqa: BLE001
            return
        vids, coms = extract(data)
        endpoint = url.split("?")[0].replace("https://www.tiktok.com", "")
        if state["phase"] == "videos" and not any(x in url for x in EXCLUDE):
            for v in vids:
                vid = str(v.get("id", ""))
                if vid and vid not in found_videos:
                    found_videos[vid] = (v, state["keyword"])
                    by_endpoint[endpoint] += 1
        if "/api/comment/list" in url or state["phase"] == "comments":
            for c in coms:
                found_comments.append((c, state["video_id"], state["keyword"]))
                by_endpoint[endpoint + " (комментарии)"] += 1

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://localhost:{port}")
        context = browser.contexts[0]
        page = await context.new_page()
        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))

        for q in queries:
            state["keyword"] = q
            if mode == "tag":
                url = "https://www.tiktok.com/tag/" + urllib.parse.quote(q.replace(" ", ""))
            else:
                url = "https://www.tiktok.com/search/video?q=" + urllib.parse.quote(q)
            print(f"[{mode}] {q}")
            await page.goto(url, wait_until="domcontentloaded")
            await asyncio.sleep(pause + 4)
            # данные, встроенные прямо в страницу
            try:
                raw = await page.evaluate(EMBED_JS)
                if raw:
                    import json
                    found = []
                    walk_videos(json.loads(raw), found)
                    for v in found:
                        found_videos.setdefault(str(v.get("id", "")), (v, q))
                    print(f"   из кода страницы: {len(found)} видео")
                elif debug:
                    print("   встроенных данных на странице нет")
            except Exception as e:  # noqa: BLE001
                print("   не удалось прочитать данные страницы:", str(e)[:80])
            print("   заголовок окна:", (await page.title())[:80])
            vp = page.viewport_size or {"width": 1200, "height": 800}
            await page.mouse.move(vp["width"] / 2, vp["height"] / 2)
            for _ in range(scrolls):
                await page.mouse.wheel(0, 2500)
                await page.keyboard.press("End")
                await asyncio.sleep(pause)
            print(f"   видео собрано всего: {len(found_videos)}")

        if with_comments:
            state["phase"] = "comments"

            def comment_count(item):
                try:
                    return int((item[0].get("stats") or {}).get("commentCount", 0) or 0)
                except (TypeError, ValueError):
                    return 0

            # берём видео, у которых есть комментарии, начиная с самых обсуждаемых
            candidates = [(vid, item) for vid, item in found_videos.items() if comment_count(item) > 0]
            candidates.sort(key=lambda x: comment_count(x[1]), reverse=True)
            print(f"Видео с комментариями: {len(candidates)} из {len(found_videos)}")

            async def open_video(author, vid, kw):
                """Сначала прямая ссылка; если TikTok не пускает, открываем кликом из списка."""
                try:
                    await page.goto(f"https://www.tiktok.com/@{author}/video/{vid}",
                                    wait_until="domcontentloaded")
                    return True
                except Exception as e:  # noqa: BLE001
                    print("   прямая ссылка не открылась:", str(e).split("\n")[0][:90])
                if mode == "tag":
                    back = "https://www.tiktok.com/tag/" + urllib.parse.quote(kw.replace(" ", ""))
                else:
                    back = "https://www.tiktok.com/search/video?q=" + urllib.parse.quote(kw)
                try:
                    await page.goto(back, wait_until="domcontentloaded")
                    await asyncio.sleep(pause + 4)
                    await page.locator(f'a[href*="/video/{vid}"]').first.click(timeout=8000)
                    print("   открыто кликом из списка")
                    return True
                except Exception as e:  # noqa: BLE001
                    print("   не удалось открыть видео:", str(e).split("\n")[0][:90])
                    return False

            for vid, (v, kw) in candidates[:max_videos]:
                author = (v.get("author") or {}).get("uniqueId", "")
                if not (author and vid):
                    continue
                state["keyword"], state["video_id"] = kw, vid
                before = len(found_comments)
                print(f"[comments] video {vid} (комментариев по данным видео: {comment_count((v, kw))})")
                if not await open_video(author, vid, kw):
                    continue
                await asyncio.sleep(pause + 4)
                # открыть панель комментариев, если она не открыта
                for sel in ('[data-e2e="browse-comment-icon"]', '[data-e2e="comment-icon"]',
                            'button[aria-label*="омментар"]', 'button[aria-label*="omment"]'):
                    try:
                        await page.click(sel, timeout=1500)
                        print("   панель комментариев открыта:", sel)
                        break
                    except Exception:  # noqa: BLE001
                        continue
                await asyncio.sleep(pause + 3)
                vp = page.viewport_size or {"width": 1200, "height": 800}
                await page.mouse.move(vp["width"] * 0.8, vp["height"] * 0.6)  # справа, где комментарии
                for _ in range(comment_scrolls):
                    await page.mouse.wheel(0, 1500)
                    await asyncio.sleep(pause)
                print(f"   комментариев получено: {len(found_comments) - before}")

        await page.close()

    records = [video_to_record(v, "ALL", kw) for v, kw in found_videos.values()]
    records += [comment_to_record(c, "ALL", vid, kw) for c, vid, kw in found_comments]
    print("Откуда пришли данные:")
    for ep, n in by_endpoint.most_common():
        print(f"   {n:5d}  {ep}")
    print(f"Итого: {len(found_videos)} видео, {len(found_comments)} комментариев")
    save_records(records, "tiktok", "search")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--query", help="одно ключевое слово")
    p.add_argument("--keywords-file", help="csv со столбцом keyword")
    p.add_argument("--scrolls", type=int, default=5, help="сколько раз прокрутить страницу")
    p.add_argument("--pause", type=float, default=3.0)
    p.add_argument("--comments", action="store_true")
    p.add_argument("--max-videos", type=int, default=10, help="для скольких видео брать комментарии")
    p.add_argument("--port", type=int, default=9222)
    p.add_argument("--mode", choices=["search", "tag"], default="search",
                   help="search = страница поиска, tag = страница хэштега")
    p.add_argument("--comment-scrolls", type=int, default=4, help="прокруток панели комментариев")
    p.add_argument("--debug", action="store_true", help="печатать адреса перехваченных API-ответов")
    a = p.parse_args()
    qs = [a.query] if a.query else [k["keyword"] for k in config.keywords()]
    asyncio.run(collect(qs, a.scrolls, a.pause, a.comments, a.max_videos, a.port, a.debug, a.mode, a.comment_scrolls))