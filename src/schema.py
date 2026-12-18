"""Единый формат записи для всех соцсетей.

Каждый collector возвращает список Record. Так данные из TikTok, Threads,
VK, Telegram и Instagram можно потом складывать в одну таблицу.
"""
import hashlib
import os
from dataclasses import dataclass, asdict, fields
from datetime import datetime, timezone


@dataclass
class Record:
    platform: str            # tiktok / threads / vk / telegram / instagram
    university: str          # из config/universities.csv
    record_type: str         # post | comment
    post_id: str             # id записи на платформе
    text: str
    date: str                # ISO 8601, UTC
    url: str = ""
    keyword: str = ""        # по какому слову/хэштегу нашли ("" если по аккаунту)
    parent_id: str = ""      # для комментария: id поста
    author_hash: str = ""    # хэш имени автора, не само имя
    lang: str = ""
    likes: int = 0
    comments_count: int = 0
    collected_at: str = ""

    def to_dict(self):
        return asdict(self)


COLUMNS = [f.name for f in fields(Record)]


def hash_author(name: str) -> str:
    """Псевдонимизация: храним хэш, а не имя пользователя."""
    if not name:
        return ""
    salt = os.getenv("AUTHOR_HASH_SALT", "")
    return hashlib.sha256((salt + name).encode("utf-8")).hexdigest()[:16]


def ts_to_iso(ts) -> str:
    """Unix-время (секунды) -> строка ISO в UTC."""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()
