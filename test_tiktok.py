"""Диагностика: что TikTok отдаёт из твоей сети.

Запуск:  python test_tiktok.py [chromium|firefox|webkit]
Токен не обязателен: если TIKTOK_MS_TOKEN есть в .env, он используется.
"""
import asyncio
import os
import sys

from dotenv import load_dotenv
from TikTokApi import TikTokApi

load_dotenv()
BROWSER = sys.argv[1] if len(sys.argv) > 1 else "chromium"
TOKEN = os.getenv("TIKTOK_MS_TOKEN") or None


async def attempt(name, coro_factory):
    try:
        n = await coro_factory()
        print(f"  OK   {name}: получено {n}")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  FAIL {name}: {type(e).__name__}: {str(e)[:120]}")
        return False


async def main():
    print(f"Браузер: {BROWSER}, токен: {'есть' if TOKEN else 'нет'}")
    async with TikTokApi() as api:
        await api.create_sessions(
            ms_tokens=[TOKEN] if TOKEN else None, num_sessions=1, sleep_after=3,
            browser=BROWSER, headless=False, timeout=90000,
            suppress_resource_load_types=["image", "media", "font"],
        )

        async def trending():
            return len([v async for v in api.trending.videos(count=5)])

        async def hashtag():
            return len([v async for v in api.hashtag(name="university").videos(count=5)])

        async def profile():
            info = await api.user("tiktok").info()
            return len(info or {})

        results = [
            await attempt("тренды", trending),
            await attempt("хэштег #university", hashtag),
            await attempt("профиль @tiktok", profile),
        ]
    print(f"\nИтого: {sum(results)} из 3 запросов сработали")


asyncio.run(main())