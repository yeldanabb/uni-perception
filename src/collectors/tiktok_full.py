"""Полный сбор TikTok для датасета (посты, комментарии, официальные аккаунты).

Работает через ТВОЙ настоящий Chrome (подключение по CDP), как tiktok_cdp.py.

Шаги (--steps, по умолчанию все три):
  accounts  - все посты официальных аккаунтов вузов (config/tiktok_universities.csv)
  queries   - поиск и хэштеги из config/tiktok_queries.csv
  comments  - комментарии к найденным постам (берёт посты из CSV, поэтому
              можно запускать отдельно и в любое время)

Особенности:
  * данные дописываются в data/raw/tiktok_dataset.csv ПО ХОДУ работы, повторы по uid
    отбрасываются, поэтому падение или остановка ничего не теряют;
  * data/raw/tiktok_progress.json помнит, что уже сделано: повторный запуск
    продолжает с места остановки (--redo = начать заново);
  * колонки совпадают с таблицей Threads у коллег, плюс несколько дополнительных
    в конце (is_official, relevant, lang, hashtags, alt_text, shares, saves);
  * имена пользователей хэшируются (кроме официальных аккаунтов вузов),
    если не указано --raw-usernames.

Код не проверялся на живом TikTok: названия адресов API и селекторов взяты по
наблюдениям за сайтом и могут измениться. Режим --debug печатает адреса ответов.
Условия TikTok запрещают автоматический сбор: собирай малыми порциями.
"""
import argparse
import asyncio
import csv
import hashlib
import json
import os
import random
import re
import urllib.parse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config"
DATA = ROOT / "data" / "raw"
CSV_PATH = DATA / "tiktok_dataset.csv"
XLSX_PATH = DATA / "tiktok_dataset.xlsx"
PROGRESS_PATH = DATA / "tiktok_progress.json"

# Первые 21 колонка как в Threads-таблице коллег
BASE_COLUMNS = [
    "uid", "source", "type", "username", "display_name", "author_id", "author_city",
    "created_at", "text", "parent_uid", "likes", "reposts", "replies", "views", "url",
    "keyword", "found_via", "university", "uni_city", "collected_at", "run_id",
]
EXTRA_COLUMNS = ["is_official", "relevant", "lang", "hashtags", "alt_text", "shares", "saves"]
COLUMNS = BASE_COLUMNS + EXTRA_COLUMNS

# адреса, которые отдают рекомендованные видео, а не результат нашего запроса
EXCLUDE = ("/api/related/", "/api/recommend/", "/api/preload/", "/api/explore/")

KK_LETTERS = set("әғқңөұүһіӘҒҚҢӨҰҮҺІ")


# ----------------------------------------------------------------- утилиты ---
def now_iso():
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts_iso(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def read_csv_config(name):
    with open(CONFIG / name, encoding="utf-8-sig") as f:
        lines = [l for l in f if l.strip() and not l.lstrip().startswith("#")]
    return list(csv.DictReader(lines))


def load_universities():
    unis = []
    for r in read_csv_config("tiktok_universities.csv"):
        split = lambda s: [x.strip().lower() for x in (s or "").split(";") if x.strip()]  # noqa: E731
        unis.append({
            "name": r["university"].strip(), "city": (r.get("uni_city") or "").strip(),
            "account": (r.get("official_account") or "").strip().lstrip("@"),
            "strong": split(r.get("aliases_strong")), "weak": split(r.get("aliases_weak")),
        })
    return unis


def hash_value(value):
    if not value:
        return ""
    salt = os.getenv("AUTHOR_HASH_SALT", "")
    return hashlib.sha256((salt + str(value)).encode("utf-8")).hexdigest()[:16]


def guess_lang(text):
    """Грубая оценка языка по алфавиту: kk / ru / en / mixed. Для анализа нужна
    настоящая языковая модель (fastText, lingua), это только предварительная метка."""
    text = re.sub(r"(#|@)\w+|https?://\S+", " ", text or "")  # хэштеги и ссылки не считаем
    kk = sum(1 for ch in text if ch in KK_LETTERS)
    cyr = sum(1 for ch in text if "а" <= ch.lower() <= "я" or ch in "ёЁ")
    lat = sum(1 for ch in text if "a" <= ch.lower() <= "z")
    if kk:
        return "kk"
    if cyr == 0 and lat == 0:
        return ""
    if cyr and lat and min(cyr, lat) / (cyr + lat) > 0.3:
        return "mixed"
    return "ru" if cyr >= lat else "en"


def match_universities(blob, tags, unis):
    """Какие вузы упомянуты.
    strong: название должно начинаться с границы слова (не посреди другого слова)
            либо хэштег начинается с этого названия (#kbtustudent);
    weak (двусмысленные вроде 'сду', 'nu'): только как хэштег."""
    blob = (blob or "").lower()
    tags = [t.lower() for t in tags]
    found = []
    for u in unis:
        hit = any(re.search(r"(?<!\w)" + re.escape(a), blob) for a in u["strong"]) or any(
            t.startswith(a) for t in tags for a in u["strong"])
        if not hit:
            hit = any(t == a for t in tags for a in u["weak"]) or any(
                re.search(r"(?<!\w)#" + re.escape(a) + r"(?!\w)", blob) for a in u["weak"])
        if hit:
            found.append(u["name"])
    return found


def stat(item, *names):
    for key in ("stats", "statsV2"):
        s = item.get(key) or {}
        for n in names:
            if n in s:
                try:
                    return int(s[n])
                except (TypeError, ValueError):
                    pass
    return 0


class Ctx:
    def __init__(self, unis, raw_usernames, run_id):
        self.unis = unis
        self.raw = raw_usernames
        self.run_id = run_id
        self.official = {u["account"].lower(): u["name"] for u in unis if u["account"]}
        self.city = {u["name"]: u["city"] for u in unis}


def author_fields(ctx, uname, nick, aid):
    official = ctx.official.get((uname or "").lower())
    if official or ctx.raw:
        return uname, (nick if official or ctx.raw else ""), str(aid or ""), official
    return hash_value(uname), "", hash_value(aid), None


def build_post_row(item, ctx, found_via, keyword, alt, owner_uni=None):
    vid = str(item.get("id", ""))
    author = item.get("author") or {}
    if isinstance(author, dict):
        uname, nick, aid = author.get("uniqueId", ""), author.get("nickname", ""), author.get("id", "")
    else:
        uname, nick, aid = str(author), "", ""
    desc = item.get("desc") or ""
    tags = [t["hashtagName"] for t in (item.get("textExtra") or [])
            if isinstance(t, dict) and t.get("hashtagName")]
    tags += re.findall(r"#(\w+)", desc)
    tags = list(dict.fromkeys(x.lower() for x in tags))
    user_out, nick_out, aid_out, official_uni = author_fields(ctx, uname, nick, aid)
    matched = match_universities(desc, tags, ctx.unis)
    for owner in (owner_uni, official_uni):
        if owner and owner not in matched:
            matched.insert(0, owner)
    return {
        "uid": f"tiktok_post_{vid}", "source": "tiktok", "type": "post",
        "username": user_out, "display_name": nick_out, "author_id": aid_out, "author_city": "",
        "created_at": ts_iso(item.get("createTime")), "text": desc, "parent_uid": "",
        "likes": stat(item, "diggCount"), "reposts": stat(item, "repostCount"),
        "replies": stat(item, "commentCount"), "views": stat(item, "playCount"),
        "url": f"https://www.tiktok.com/@{uname}/video/{vid}" if uname and vid else "",
        "keyword": keyword, "found_via": found_via,
        "university": ";".join(matched), "uni_city": ctx.city.get(matched[0], "") if matched else "",
        "collected_at": now_iso(), "run_id": ctx.run_id,
        "is_official": 1 if official_uni else 0, "relevant": 1 if matched else 0,
        "lang": guess_lang(desc), "hashtags": ",".join(tags), "alt_text": alt or "",
        "shares": stat(item, "shareCount"), "saves": stat(item, "collectCount"),
    }


def build_comment_row(c, ctx, parent):
    """parent: словарь строки поста из CSV."""
    user = c.get("user") or {}
    if isinstance(user, dict):
        uname = user.get("unique_id") or user.get("uniqueId") or ""
        nick = user.get("nickname", "")
        aid = user.get("uid") or user.get("id") or ""
    else:
        uname, nick, aid = str(user), "", ""
    user_out, nick_out, aid_out, official_uni = author_fields(ctx, uname, nick, aid)
    text = c.get("text") or ""
    cid = str(c.get("cid", ""))
    return {
        "uid": f"tiktok_comment_{cid}", "source": "tiktok", "type": "comment",
        "username": user_out, "display_name": nick_out, "author_id": aid_out, "author_city": "",
        "created_at": ts_iso(c.get("create_time")), "text": text, "parent_uid": parent["uid"],
        "likes": c.get("digg_count", 0) or 0, "reposts": "",
        "replies": c.get("reply_comment_total", 0) or 0, "views": "",
        "url": parent.get("url", ""), "keyword": parent.get("keyword", ""), "found_via": "comments",
        "university": parent.get("university", ""), "uni_city": parent.get("uni_city", ""),
        "collected_at": now_iso(), "run_id": ctx.run_id,
        "is_official": 1 if official_uni else 0, "relevant": parent.get("relevant", 1),
        "lang": guess_lang(text), "hashtags": "", "alt_text": "", "shares": "", "saves": "",
    }


def normalize_video(v):
    """Приводит видео из разных ответов TikTok к одному виду (формат с camelCase)."""
    if not isinstance(v, dict):
        return None
    info = v.get("itemInfo")
    if isinstance(info, dict) and isinstance(info.get("itemStruct"), dict):
        v = info["itemStruct"]
    for k in ("item", "itemStruct", "aweme_info"):
        if isinstance(v.get(k), dict):
            v = v[k]
    if "id" in v:
        return v
    if "aweme_id" in v:  # формат с подчёркиваниями (snake_case)
        a = v.get("author") or {}
        st = v.get("statistics") or {}
        return {
            "id": str(v["aweme_id"]), "desc": v.get("desc", ""), "createTime": v.get("create_time"),
            "author": {"uniqueId": a.get("unique_id") or a.get("uniqueId", ""),
                       "nickname": a.get("nickname", ""), "id": a.get("uid") or a.get("id", "")},
            "stats": {"playCount": st.get("play_count", 0), "diggCount": st.get("digg_count", 0),
                      "commentCount": st.get("comment_count", 0), "shareCount": st.get("share_count", 0),
                      "collectCount": st.get("collect_count", 0), "repostCount": st.get("repost_count", 0)},
            "textExtra": [{"hashtagName": t.get("hashtag_name", "")}
                          for t in (v.get("text_extra") or []) if isinstance(t, dict)],
        }
    return None


def extract(payload):
    videos, comments = [], []
    if not isinstance(payload, dict):
        return videos, comments
    candidates = []
    for key in ("itemList", "item_list"):
        candidates += [x for x in (payload.get(key) or []) if isinstance(x, dict)]
    for row in payload.get("data") or []:
        if isinstance(row, dict) and isinstance(row.get("item"), dict):
            candidates.append(row["item"])
    for x in candidates:
        v = normalize_video(x)
        if v:
            videos.append(v)
    for c in payload.get("comments") or []:
        if isinstance(c, dict):
            comments.append(c)
    return videos, comments


# ----------------------------------------------------------- хранение (CSV) ---
class Sink:
    """Дописывает строки в CSV и не допускает дублей по uid."""

    def __init__(self, path=CSV_PATH):
        self.path = path
        self.seen = set()
        self.rows_by_uid = {}
        if path.exists() and path.stat().st_size:
            with open(path, encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f):
                    self.seen.add(r["uid"])

    def add(self, rows):
        new = [r for r in rows if r["uid"] not in self.seen]
        if not new:
            return 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not (self.path.exists() and self.path.stat().st_size)
        with open(self.path, "a", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
            if write_header:
                w.writeheader()
            w.writerows(new)
        self.seen.update(r["uid"] for r in new)
        return len(new)

    def read_all(self):
        if not (self.path.exists() and self.path.stat().st_size):
            return []
        with open(self.path, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))


class Progress:
    def __init__(self, redo=False):
        self.done = set()
        if not redo and PROGRESS_PATH.exists():
            try:
                self.done = set(json.loads(PROGRESS_PATH.read_text(encoding="utf-8")).get("done", []))
            except (ValueError, OSError):
                pass

    def has(self, key):
        return key in self.done

    def mark(self, key):
        self.done.add(key)
        PROGRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
        PROGRESS_PATH.write_text(json.dumps({"done": sorted(self.done)}, ensure_ascii=False, indent=1),
                                 encoding="utf-8")


def recompute():
    """Пересчитать university / uni_city / relevant во всём CSV по текущим правилам."""
    import shutil

    unis = load_universities()
    ctx = Ctx(unis, True, "")
    rows = Sink().read_all()
    if not rows:
        print("CSV пуст.")
        return
    shutil.copy(CSV_PATH, CSV_PATH.with_name("tiktok_dataset_backup.csv"))
    by_uid = {}
    for r in rows:
        if r["type"] != "post":
            continue
        tags = [t for t in (r.get("hashtags") or "").split(",") if t]
        matched = match_universities(r.get("text", ""), tags, unis)
        owner = ctx.official.get((r.get("username") or "").lower())
        if owner:
            r["is_official"] = "1"
            if owner not in matched:
                matched.insert(0, owner)
        r["university"] = ";".join(matched)
        r["uni_city"] = ctx.city.get(matched[0], "") if matched else ""
        r["relevant"] = "1" if matched else "0"
        by_uid[r["uid"]] = r
    for r in rows:
        if r["type"] == "comment":
            p = by_uid.get(r.get("parent_uid"))
            if p:
                r["university"], r["uni_city"], r["relevant"] = p["university"], p["uni_city"], p["relevant"]
    with open(CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    posts = [r for r in rows if r["type"] == "post"]
    print(f"Пересчитано. Постов: {len(posts)}, релевантных: {sum(1 for r in posts if r['relevant']=='1')}, "
          f"комментариев: {len(rows) - len(posts)}. Копия старого файла: tiktok_dataset_backup.csv")


def order_posts(posts, mode):
    """Порядок видео для сбора комментариев.
    replies: самые обсуждаемые первыми; balanced: по кругу из каждого вуза."""
    posts = sorted(posts, key=lambda p: int(p.get("replies") or 0), reverse=True)
    if mode != "balanced":
        return posts
    groups = {}
    for p in posts:
        groups.setdefault((p.get("university") or "").split(";")[0], []).append(p)
    out, i = [], 0
    while any(i < len(g) for g in groups.values()):
        for g in groups.values():
            if i < len(g):
                out.append(g[i])
        i += 1
    return out


def load_exclude():
    path = CONFIG / "tiktok_exclude.txt"
    if not path.exists():
        return set()
    return {l.strip() for l in path.read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.startswith("#")}


def export_xlsx():
    import pandas as pd

    df = pd.read_csv(CSV_PATH, encoding="utf-8-sig", dtype=str, keep_default_na=False)
    try:
        df.to_excel(XLSX_PATH, index=False)
        print(f"Excel: {XLSX_PATH}")
    except PermissionError:
        alt = XLSX_PATH.with_name("tiktok_dataset_new.xlsx")
        df.to_excel(alt, index=False)
        print(f"Файл Excel открыт, сохранено в {alt}")


# ----------------------------------------------------------------- браузер ---
PANEL_JS = """() => {
  const c = document.querySelector('[data-e2e="comment-level-1"]') ||
            document.querySelector('[data-e2e="comment-list"]');
  if (!c) return 'no-comments-found';
  let el = c;
  while (el && el !== document.body) {
    const st = getComputedStyle(el);
    if ((st.overflowY === 'auto' || st.overflowY === 'scroll') && el.scrollHeight > el.clientHeight) {
      el.scrollTop = el.scrollHeight; return 'panel';
    }
    el = el.parentElement;
  }
  window.scrollTo(0, document.body.scrollHeight); return 'window';
}"""

ALT_JS = """() => Array.from(document.querySelectorAll('a[href*="/video/"]')).map(a => {
  const img = a.querySelector('img'); return [a.href, img ? (img.alt || '') : ''];
})"""


def jitter(x):
    return x * random.uniform(0.7, 1.5)


async def check_captcha(page):
    try:
        loc = page.locator('[id*="captcha"], [class*="captcha"]')
        if await loc.count() and await loc.first.is_visible():
            print("   !!! TikTok показал капчу. Реши её в окне Chrome, потом нажми Enter здесь.")
            await asyncio.get_event_loop().run_in_executor(None, input)
    except Exception:  # noqa: BLE001
        pass


async def run(args):
    from playwright.async_api import async_playwright

    unis = load_universities()
    ctx = Ctx(unis, args.raw_usernames, "run_" + datetime.now().strftime("%Y%m%d_%H%M"))
    sink, progress = Sink(), Progress(args.redo)
    steps = {s.strip() for s in args.steps.split(",")}

    videos = {}        # id -> item (весь запуск)
    alts = {}          # id -> alt text картинки
    comment_buf = []   # (aweme_id, comment dict)
    cur = {"phase": "videos", "new": [], "video_id": ""}
    stats = Counter()

    async def on_response(resp):
        url = resp.url
        if "/api/" not in url:
            return
        if args.debug:
            print("   [api]", url.split("?")[0].replace("https://www.tiktok.com", ""))
        try:
            data = await resp.json()
        except Exception:  # noqa: BLE001
            return
        vids, coms = extract(data)
        if cur["phase"] == "videos" and not any(x in url for x in EXCLUDE):
            for v in vids:
                vid = str(v.get("id", ""))
                if vid and vid not in videos:
                    videos[vid] = v
                    cur["new"].append(vid)
        if "/api/comment/list" in url and "/reply" not in url:
            cur["calls"] = cur.get("calls", 0) + 1
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            aweme = (q.get("aweme_id") or [cur["video_id"]])[0]
            for c in coms:
                comment_buf.append((str(aweme), c))

    async def grab_alts(page):
        try:
            for href, alt in await page.evaluate(ALT_JS):
                m = re.search(r"/video/(\d+)", href)
                if m and alt:
                    alts.setdefault(m.group(1), alt)
        except Exception:  # noqa: BLE001
            pass

    async def scroll_stable(page, counter, max_scrolls, pause, with_alts=False):
        stale, last = 0, counter()
        vp = page.viewport_size or {"width": 1200, "height": 800}
        await page.mouse.move(vp["width"] / 2, vp["height"] / 2)
        n = 0
        for n in range(1, max_scrolls + 1):
            await page.mouse.wheel(0, 2500)
            await page.keyboard.press("End")
            await asyncio.sleep(jitter(pause))
            if with_alts:
                await grab_alts(page)
            await check_captcha(page)
            cur_n = counter()
            stale = 0 if cur_n != last else stale + 1
            last = cur_n
            if stale >= args.patience:
                break
        return n

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.connect_over_cdp(f"http://localhost:{args.port}")
        except Exception as e:  # noqa: BLE001
            raise SystemExit(
                "Не удалось подключиться к Chrome. Сначала запусти его командой из инструкции "
                f"(--remote-debugging-port={args.port}) и войди в TikTok.\n{e}")
        page = await browser.contexts[0].new_page()
        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))

        def flush_videos(found_via, keyword, owner=None, only_author=None):
            rows = []
            for vid in cur["new"]:
                item = videos[vid]
                a = item.get("author") or {}
                uname = a.get("uniqueId", "") if isinstance(a, dict) else str(a)
                if only_author and uname.lower() != only_author.lower():
                    continue
                rows.append(build_post_row(item, ctx, found_via, keyword, alts.get(vid), owner))
            cur["new"] = []
            added = sink.add(rows)
            stats[found_via] += added
            rel = sum(1 for r in rows if r["relevant"])
            print(f"   найдено {len(rows)}, новых записано {added}, из них про вузы: {rel}")

        # ---------- 1. официальные аккаунты ----------
        if "accounts" in steps:
            for u in unis:
                key = f"account|{u['account']}"
                if not u["account"] or progress.has(key):
                    continue
                print(f"[account] @{u['account']} ({u['name']})")
                cur.update(phase="videos", new=[])
                await page.goto(f"https://www.tiktok.com/@{u['account']}", wait_until="domcontentloaded")
                await asyncio.sleep(jitter(args.pause) + 4)
                await check_captcha(page)
                await grab_alts(page)
                await scroll_stable(page, lambda: len(videos), args.account_scrolls, args.pause, True)
                flush_videos("official_account", "", owner=u["name"], only_author=u["account"])
                progress.mark(key)
                await asyncio.sleep(jitter(args.cooldown))

        # ---------- 2. запросы ----------
        if "queries" in steps:
            queries = read_csv_config("tiktok_queries.csv")
            if args.kind != "all":
                queries = [q for q in queries if q["kind"].strip() == args.kind]
            if args.max_queries:
                queries = queries[: args.max_queries]
            for q in queries:
                word, kind = q["query"].strip(), q["kind"].strip()
                key = f"{kind}|{word}"
                if progress.has(key):
                    continue
                print(f"[{kind}] {word}")
                cur.update(phase="videos", new=[])
                if kind == "tag":
                    url = "https://www.tiktok.com/tag/" + urllib.parse.quote(word.replace(" ", ""))
                else:
                    url = "https://www.tiktok.com/search/video?q=" + urllib.parse.quote(word)
                await page.goto(url, wait_until="domcontentloaded")
                await asyncio.sleep(jitter(args.pause) + 4)
                await check_captcha(page)
                await grab_alts(page)
                await scroll_stable(page, lambda: len(videos), args.scrolls, args.pause, True)
                flush_videos("hashtag" if kind == "tag" else "search", word)
                progress.mark(key)
                await asyncio.sleep(jitter(args.cooldown))

        # ---------- 3. комментарии ----------
        if "comments" in steps:
            cur.update(phase="comments", new=[])
            posts = [r for r in sink.read_all() if r["type"] == "post"]
            if args.comments_for == "relevant":
                posts = [p for p in posts if p.get("relevant") == "1"]
            elif args.comments_for == "official":
                posts = [p for p in posts if p.get("is_official") == "1"]
            posts = [p for p in posts if int(p.get("replies") or 0) > 0
                     and not progress.has("comments|" + p["uid"])
                     and (args.retry_empty or not progress.has("comments0|" + p["uid"]))]
            excluded = load_exclude()
            if excluded:
                posts = [p for p in posts if p["uid"] not in excluded]
            posts = order_posts(posts, args.comments_order)[: args.max_comment_videos]
            print(f"Видео для комментариев: {len(posts)}")
            for p in posts:
                m = re.search(r"tiktok\.com/@([^/]+)/video/(\d+)", p.get("url", ""))
                if not m:
                    continue
                author, vid = m.group(1), m.group(2)
                cur["video_id"] = vid
                comment_buf.clear()
                print(f"[comments] {vid} (по данным видео: {p['replies']})")
                opened = False
                try:
                    await page.goto(f"https://www.tiktok.com/@{author}/video/{vid}",
                                    wait_until="domcontentloaded")
                    opened = True
                except Exception as e:  # noqa: BLE001
                    print("   прямая ссылка не открылась:", str(e).split("\n")[0][:80])
                    try:
                        await page.goto(f"https://www.tiktok.com/@{author}", wait_until="domcontentloaded")
                        await asyncio.sleep(jitter(args.pause) + 4)
                        await page.locator(f'a[href*="/video/{vid}"]').first.click(timeout=8000)
                        opened = True
                        print("   открыто кликом из профиля")
                    except Exception as e2:  # noqa: BLE001
                        print("   не удалось открыть видео:", str(e2).split("\n")[0][:80])
                if not opened:
                    progress.mark("comments|" + p["uid"])  # недоступно, не повторяем
                    continue
                async def load_comments():
                    await asyncio.sleep(jitter(args.pause) + 4)
                    await check_captcha(page)
                    opened_sel = None
                    selectors = ('[data-e2e="browse-comment-icon"]', '[data-e2e="comment-icon"]',
                                 '[data-e2e="comment-count"]', 'button[aria-label*="омментар"]',
                                 'button[aria-label*="omment"]')
                    try:  # ждём, пока страница дорисуется и кнопка появится (до 12 с)
                        await page.wait_for_selector(", ".join(selectors), timeout=12000, state="visible")
                    except Exception:  # noqa: BLE001
                        pass
                    for sel in selectors:
                        try:
                            await page.click(sel, timeout=3000)
                            opened_sel = sel
                            break
                        except Exception:  # noqa: BLE001
                            continue
                    print("   кнопка комментариев:", opened_sel or "не найдена (возможно, панель уже открыта)")
                    await asyncio.sleep(jitter(args.pause) + 2)

                    def n_comments():
                        return len(comment_buf)

                    stale, last = 0, n_comments()
                    mode = ""
                    for _ in range(args.comment_scrolls):
                        mode = await page.evaluate(PANEL_JS)
                        vp = page.viewport_size or {"width": 1200, "height": 800}
                        await page.mouse.move(vp["width"] * 0.8, vp["height"] * 0.6)
                        await page.mouse.wheel(0, 1500)
                        await asyncio.sleep(jitter(args.pause))
                        await check_captcha(page)
                        cur_n = n_comments()
                        stale = 0 if cur_n != last else stale + 1
                        last = cur_n
                        if stale >= args.patience or cur_n >= args.max_comments:
                            break
                    print(f"   прокрутка: {mode}; ответов comment/list получено: {cur['calls']}")

                cur["calls"] = 0
                await load_comments()
                if not comment_buf:  # одна повторная попытка с перезагрузкой страницы
                    print("   комментариев нет, пробую ещё раз")
                    await page.reload(wait_until="domcontentloaded")
                    cur["calls"] = 0
                    await load_comments()
                rows = [build_comment_row(c, ctx, p) for aw, c in comment_buf
                        if aw in ("", vid)][: args.max_comments]
                if not rows:
                    try:
                        body = (await page.inner_text("body")).lower()
                        flags = [w for w in ("недоступ", "unavailable", "not available", "удален", "войти",
                                             "log in", "captcha", "комментарии отключены", "comments are turned off")
                                 if w in body]
                    except Exception:  # noqa: BLE001
                        flags = ["не удалось прочитать страницу"]
                    print(f"   диагностика: заголовок «{(await page.title())[:60]}», адрес {page.url[:80]}, "
                          f"признаки: {flags or 'нет'}")
                added = sink.add(rows)
                stats["comment"] += added
                print(f"   комментариев получено {len(rows)}, новых записано {added}")
                progress.mark(("comments|" if rows else "comments0|") + p["uid"])
                await asyncio.sleep(jitter(args.cooldown))
        await page.close()

    print("\nГотово. Записано в этом запуске:", dict(stats))
    print("CSV:", CSV_PATH)
    if args.xlsx:
        export_xlsx()


def main():
    p = argparse.ArgumentParser(description="Полный сбор TikTok в CSV")
    p.add_argument("--steps", default="accounts,queries,comments")
    p.add_argument("--scrolls", type=int, default=25, help="макс. прокруток на запрос")
    p.add_argument("--account-scrolls", type=int, default=80, help="макс. прокруток профиля")
    p.add_argument("--comment-scrolls", type=int, default=40, help="макс. прокруток комментариев")
    p.add_argument("--patience", type=int, default=3, help="остановка, если N прокруток подряд без новых")
    p.add_argument("--pause", type=float, default=3.0)
    p.add_argument("--cooldown", type=float, default=12.0, help="средняя пауза между целями, сек")
    p.add_argument("--max-queries", type=int, default=0, help="0 = все")
    p.add_argument("--kind", choices=["all", "tag", "search"], default="all",
                   help="какие запросы выполнять: только хэштеги, только поиск или все")
    p.add_argument("--max-comment-videos", type=int, default=50)
    p.add_argument("--max-comments", type=int, default=300, help="на одно видео")
    p.add_argument("--comments-order", choices=["replies", "balanced"], default="replies",
                   help="replies: самые обсуждаемые первыми; balanced: по кругу из каждого вуза")
    p.add_argument("--retry-empty", action="store_true",
                   help="повторить видео, у которых в прошлый раз комментариев не нашлось")
    p.add_argument("--comments-for", choices=["relevant", "official", "all"], default="relevant")
    p.add_argument("--raw-usernames", action="store_true", help="не хэшировать имена авторов")
    p.add_argument("--redo", action="store_true", help="игнорировать прогресс и начать заново")
    p.add_argument("--xlsx", action="store_true", help="в конце сохранить ещё и Excel")
    p.add_argument("--port", type=int, default=9222)
    p.add_argument("--debug", action="store_true")
    p.add_argument("--recompute", action="store_true",
                   help="пересчитать university/relevant в уже собранном CSV и выйти")
    a = p.parse_args()
    if a.recompute:
        recompute()
        return
    asyncio.run(run(a))


if __name__ == "__main__":
    main()