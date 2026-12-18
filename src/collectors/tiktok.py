"""Сбор публичных данных TikTok через неофициальную библиотеку TikTokApi.

ВАЖНО:
  * Код НЕ запускался против живого TikTok (из моей среды нет доступа).
    Названия методов взяты из README TikTokApi; если что-то упадёт,
    сверься с https://davidteather.github.io/TikTok-Api и поправь.
  * TikTok часто блокирует ботов (EmptyResponseException). Ставь паузы,
    собирай понемногу, при необходимости используй прокси.
  * Условия TikTok запрещают автоматический сбор без разрешения. Собираем
    минимум: тексты, даты, счётчики; имена авторов хэшируем.

Запуск (из корня проекта):
    python -m src.collectors.tiktok --mode user --limit 20
    python -m src.collectors.tiktok --mode hashtag --limit 20
"""
import argparse
import asyncio
import os

from dotenv import load_dotenv

from .. import config
from ..schema import Record, hash_author, ts_to_iso, now_iso
from ..storage import save_records

load_dotenv()


def video_to_record(v: dict, university: str, keyword: str = "") -> Record:
    stats = v.get("stats", {}) or {}
    author = (v.get("author") or {})
    uname = author.get("uniqueId", "") if isinstance(author, dict) else str(author)
    vid = str(v.get("id", ""))
    return Record(
        platform="tiktok", university=university, record_type="post",
        post_id=vid, text=v.get("desc", "") or "",
        date=ts_to_iso(v.get("createTime")),
        url=f"https://www.tiktok.com/@{uname}/video/{vid}" if uname and vid else "",
        keyword=keyword, author_hash=hash_author(uname),
        likes=int(stats.get("diggCount", 0) or 0),
        comments_count=int(stats.get("commentCount", 0) or 0),
        collected_at=now_iso(),
    )


def comment_to_record(c: dict, university: str, video_id: str, keyword: str = "") -> Record:
    user = c.get("user") or c.get("user_name") or ""
    uname = user.get("unique_id", "") if isinstance(user, dict) else str(user)
    return Record(
        platform="tiktok", university=university, record_type="comment",
        post_id=str(c.get("cid", "")), parent_id=video_id,
        text=c.get("text", "") or "",
        date=ts_to_iso(c.get("create_time")),
        keyword=keyword, author_hash=hash_author(uname),
        likes=int(c.get("digg_count", 0) or 0),
        collected_at=now_iso(),
    )


async def collect(mode: str, limit: int, with_comments: bool, comments_limit: int, pause: float,
                  visible: bool = False, timeout: int = 60000):
    from TikTokApi import TikTokApi  # импорт здесь, чтобы остальной код работал без библиотеки

    ms_token = os.getenv("TIKTOK_MS_TOKEN")
    if not ms_token:
        raise SystemExit("Нет TIKTOK_MS_TOKEN в .env (см. .env.example)")

    unis = config.universities()
    kws = config.keywords()
    results = {}  # university -> [Record]

    async with TikTokApi() as api:
        await api.create_sessions(
            ms_tokens=[ms_token], num_sessions=1, sleep_after=3,
            browser=os.getenv("TIKTOK_BROWSER", "chromium"),
            headless=not visible,          # --visible: показать окно браузера
            timeout=timeout,               # мс; страница TikTok грузится долго
            suppress_resource_load_types=["image", "media", "font"],  # меньше трафика
        )

        async def handle_video(video, uni, keyword):
            d = video.as_dict
            rec = video_to_record(d, uni, keyword)
            results.setdefault(uni, []).append(rec)
            if with_comments:
                try:
                    async for c in video.comments(count=comments_limit):
                        results[uni].append(comment_to_record(c.as_dict, uni, rec.post_id, keyword))
                except Exception as e:  # noqa: BLE001
                    print(f"  комментарии к {rec.post_id} не получены: {e}")
            await asyncio.sleep(pause)

        if mode == "user":
            for u in unis:
                handle = (u.get("tiktok") or "").strip()
                if not handle:
                    continue
                print(f"[user] {u['university']} @{handle}")
                try:
                    async for video in api.user(handle).videos(count=limit):
                        await handle_video(video, u["university"], "")
                except Exception as e:  # noqa: BLE001
                    print(f"  ошибка: {e}")
        else:  # hashtag: слова без пробелов, как хэштеги
            for k in kws:
                tag = k["keyword"].replace(" ", "")
                print(f"[hashtag] #{tag}")
                try:
                    async for video in api.hashtag(name=tag).videos(count=limit):
                        await handle_video(video, "ALL", k["keyword"])
                except Exception as e:  # noqa: BLE001
                    print(f"  ошибка: {e}")

    for uni, recs in results.items():
        save_records(recs, "tiktok", uni)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["user", "hashtag"], default="user")
    p.add_argument("--limit", type=int, default=20, help="видео на аккаунт/хэштег")
    p.add_argument("--comments", action="store_true", help="собирать и комментарии")
    p.add_argument("--comments-limit", type=int, default=30)
    p.add_argument("--pause", type=float, default=3.0, help="пауза между видео, сек")
    p.add_argument("--visible", action="store_true", help="показать окно браузера (для отладки)")
    p.add_argument("--timeout", type=int, default=60000, help="таймаут загрузки, мс")
    a = p.parse_args()
    asyncio.run(collect(a.mode, a.limit, a.comments, a.comments_limit, a.pause,
                        a.visible, a.timeout))