import io
import json
import logging
import os
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List

import requests
from PIL import Image
from flask import Flask, request, abort, Response, stream_with_context
import telebot
from telebot import types
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import psycopg

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
ASSET_COUNT = 120
PINTEREST_PAGE_SIZE = 50
REQUEST_TIMEOUT = 10
MAX_RETRIES = 3

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=False)
app = Flask(__name__)
executor = ThreadPoolExecutor(max_workers=4)

user_themes: Dict[int, str] = {}
user_names: Dict[int, str] = {}
user_limits: Dict[int, int] = {}
DB_URL = os.environ.get("DATABASE_URL", "").strip()
DB_READY = False
DB_LAST_INIT = 0.0



def db_conn():
    if not DB_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(DB_URL, connect_timeout=5)


def ensure_db():
    global DB_READY, DB_LAST_INIT
    if DB_READY and time.time() - DB_LAST_INIT < 300:
        return
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_user_settings (
                    user_id BIGINT PRIMARY KEY,
                    theme TEXT,
                    pack_name TEXT,
                    sticker_limit INTEGER NOT NULL DEFAULT 120,
                    sticker_format TEXT NOT NULL DEFAULT '0',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("ALTER TABLE bot_user_settings ADD COLUMN IF NOT EXISTS sticker_format TEXT NOT NULL DEFAULT '0'")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_processed_updates (
                    update_id BIGINT PRIMARY KEY,
                    processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
        conn.commit()
    DB_READY = True
    DB_LAST_INIT = time.time()


def get_user_settings(user_id: int):
    ensure_db()
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT theme, pack_name, sticker_limit, sticker_format FROM bot_user_settings WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
    if not row:
        return None, None, 120, "0"
    return row[0], row[1], row[2], row[3]


def save_user_setting(user_id: int, field: str, value):
    if field not in {"theme", "pack_name", "sticker_limit", "sticker_format"}:
        raise ValueError("invalid setting")
    ensure_db()
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bot_user_settings (user_id, theme, pack_name, sticker_limit, sticker_format)
                VALUES (%s, NULL, NULL, 120, '0')
                ON CONFLICT (user_id) DO NOTHING
                """,
                (user_id,),
            )
            cur.execute(
                f"UPDATE bot_user_settings SET {field} = %s, updated_at = NOW() WHERE user_id = %s",
                (value, user_id),
            )
        conn.commit()


def claim_update(update_id: int) -> bool:
    ensure_db()
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO bot_processed_updates (update_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING update_id",
                (update_id,),
            )
            claimed = cur.fetchone() is not None
        conn.commit()
    return claimed


def purge_old_updates():
    ensure_db()
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM bot_processed_updates WHERE processed_at < NOW() - INTERVAL '15 minutes'"
            )
        conn.commit()


def http_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=MAX_RETRIES,
        backoff_factor=1.2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


session = http_session()
last_search_diagnostics = {}

# Telegram retries webhook deliveries when the response takes too long.
# Keep a short-lived in-memory guard so the same update_id cannot start
# multiple sticker-pack builds on a warm Vercel instance.
processed_updates = {}
PROCESSED_UPDATE_TTL = 15 * 60


def _extract_pins(payload: dict) -> List[dict]:
    resource = payload.get("resource_response") or {}
    data = resource.get("data") or {}
    if isinstance(data, list):
        pins = data
    else:
        pins = data.get("results") or []

    if not isinstance(pins, list):
        return []

    out = []
    for pin in pins:
        if not isinstance(pin, dict) or pin.get("type") == "story":
            continue
        images = pin.get("images") or {}
        candidates = [
            images.get("orig"),
            images.get("736x"),
            images.get("564x"),
            images.get("474x"),
            images.get("236x"),
        ]
        image_url = next(
            (
                item.get("url")
                for item in candidates
                if isinstance(item, dict) and item.get("url")
            ),
            None,
        )
        if not image_url:
            for key in ("image", "image_url", "url"):
                value = pin.get(key)
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    image_url = value
                    break
                if isinstance(value, dict) and value.get("url"):
                    image_url = value["url"]
                    break
        if image_url:
            out.append({
                "id": str(pin.get("id", "")),
                "photo_url": image_url,
                "title": str(pin.get("grid_title") or pin.get("title") or "")[:64],
            })
    return out


def _extract_pins_from_html(html: str, query: str) -> List[dict]:
    """Extract multiple Pins from Pinterest public search HTML."""
    results: List[dict] = []
    seen = set()
    candidates = []

    # Search pages can lazy-load only a small subset of image URLs, while still
    # containing links to many distinct Pin pages. Collect both.
    candidates.extend(re.findall(
        r'https?:/{1,2}i\.pinimg\.com/[A-Za-z0-9_./%?=&-]+',
        html, flags=re.I
    ))
    pin_ids = list(dict.fromkeys(re.findall(r'/pin/(\d+)(?:/|["?])', html)))
    log.info(
        "Pinterest HTML search %r: pin_links=%d direct_image_urls=%d",
        query, len(pin_ids), len(candidates)
    )

    def add_url(raw: str):
        url = raw.replace("\\\\/", "/").replace("\\\\u002F", "/")
        url = url.replace("\\\\u0026", "&").replace("&amp;", "&")
        url = url.replace("\\\\u003D", "=").replace("\\\\u003F", "?")
        url = url.strip("'\"")
        if not re.match(r'^https://i\.pinimg\.com/', url, re.I):
            return
        url = url.split("?", 1)[0]
        if url not in seen:
            seen.add(url)
            results.append({"photo_url": url, "title": query})

    for raw in candidates:
        add_url(raw)
        if len(results) >= ASSET_COUNT:
            break

    # If the search HTML did not expose enough image URLs, open individual
    # Pinterest Pin pages. This is still Pinterest-only and usually bypasses
    # the lazy-image limitation of the search result page.
    if len(results) < ASSET_COUNT and pin_ids:
        def fetch_pin(pin_id: str):
            url = f"https://www.pinterest.com/pin/{pin_id}/"
            try:
                r = session.get(
                    url,
                    headers={
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/131.0.0.0 Safari/537.36"
                        ),
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                        "Referer": f"https://www.pinterest.com/search/pins/?q={urllib.parse.quote(query)}",
                    },
                    timeout=REQUEST_TIMEOUT,
                )
                if not r.ok:
                    return []
                found = []
                found.extend(re.findall(
                    r'https?:/{1,2}i\.pinimg\.com/[A-Za-z0-9_./%?=&-]+',
                    r.text, flags=re.I
                ))
                for pattern in (
                    r'"(?:url|src)"\s*:\s*"([^"]+)"',
                    r'\?"(?:url|src)\?"\s*:\s*\?"([^"\\]+)',
                ):
                    found.extend(re.findall(pattern, r.text, flags=re.I))
                return found
            except Exception as e:
                log.warning("Pinterest pin page %s failed: %s", pin_id, e)
                return []

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(fetch_pin, pin_id) for pin_id in pin_ids[:max(30, ASSET_COUNT)]]
            for future in as_completed(futures):
                for raw in future.result():
                    add_url(raw)
                    if len(results) >= ASSET_COUNT:
                        break
                if len(results) >= ASSET_COUNT:
                    break

    log.info(
        "Pinterest HTML extractor: html_bytes=%d pin_links=%d images=%d",
        len(html.encode("utf-8", errors="ignore")),
        len(pin_ids),
        len(results),
    )
    return results[:ASSET_COUNT]

PINTEREST_HTML_EXCLUDED_URL = "https://i.pinimg.com/originals/d5/3b/01/d53b014d86a6b6761bf649a0ed813c2b.png"


def filter_excluded_pins(pins: List[Dict]) -> List[Dict]:
    return [
        pin for pin in pins
        if pin.get("photo_url", "").split("?", 1)[0] != PINTEREST_HTML_EXCLUDED_URL
    ]


def search_pinterest(query: str, limit: int = ASSET_COUNT) -> List[Dict]:
    global last_search_diagnostics
    query = query.strip()
    if not query:
        return []

    encoded = urllib.parse.quote(query)
    results, seen = [], set()
    bookmark = ""
    diagnostics = {"query": query, "requested": limit, "html_pin_links": 0, "html_image_urls": 0, "html_images_accepted": 0, "resource_new_images": 0, "duplicates": 0, "stages": [], "selected": [], "page_http_status": None, "page_bytes": 0}

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "X-Requested-With": "XMLHttpRequest",
        "X-Pinterest-AppState": "active",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"https://www.pinterest.com/search/pins/?q={encoded}",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }

    # First load the real Pinterest search page. This is our primary source;
    # the resource API is only an optional faster path.
    page_url = f"https://www.pinterest.com/search/pins/?q={encoded}"
    try:
        page_response = session.get(
            page_url,
            headers={
                "User-Agent": headers["User-Agent"],
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": headers["Accept-Language"],
                "Referer": "https://www.pinterest.com/",
            },
            timeout=REQUEST_TIMEOUT,
        )
        diagnostics["page_http_status"] = page_response.status_code
        diagnostics["page_bytes"] = len(page_response.content or b"")
        if page_response.ok:
            # Reuse the Pinterest page session/cookies for the internal XHR search.
            # Pinterest's bot protection expects these browser-specific headers.
            csrftoken = page_response.cookies.get("csrftoken") or session.cookies.get("csrftoken")
            if csrftoken:
                headers["X-CSRFToken"] = csrftoken
                headers["x-csrftoken"] = csrftoken

            headers["X-Pinterest-PWS-Handler"] = "www/search/[1]/..."
            headers["X-Pinterest-Source-Url"] = f"/search/pins/?q={encoded}"

            app_version = re.search(r'"appVersion"\s*:\s*"([^"]+)"', page_response.text, flags=re.I)
            if app_version:
                headers["X-App-Version"] = app_version.group(1)

            html_pins = filter_excluded_pins(_extract_pins_from_html(page_response.text, query))
            diagnostics["html_image_urls"] = len(re.findall(r'https?:/{1,2}i\.pinimg\.com/[A-Za-z0-9_./%?=&-]+', page_response.text, flags=re.I))
            diagnostics["html_images_accepted"] = len(html_pins)
            diagnostics["html_pin_links"] = len(re.findall(r'/pin/(\d+)(?:/|["?])', page_response.text))
            diagnostics["stages"].append(f"HTML: {len(html_pins)}")
            for pin in html_pins[:limit]:
                results.append({
                    "id": str(len(results)),
                    "photo_url": pin["photo_url"],
                    "thumb_url": pin["photo_url"],
                    "title": query,
                })
                seen.add(pin["photo_url"])
                diagnostics["selected"].append({"source": "Pinterest HTML", "url": pin["photo_url"]})
            log.info(
                "Pinterest HTML search %r -> %d images; session=%s csrf=%s",
                query, len(results), bool(session.cookies), bool(csrftoken),
            )
        else:
            log.warning("Pinterest search page returned HTTP %s", page_response.status_code)
    except Exception as e:
        diagnostics["page_error"] = str(e)[:300]
        log.warning("Pinterest search page request failed: %s", e)

    if len(results) >= limit:
        diagnostics["final"] = len(results)
        diagnostics["stages"].append(f"final: {len(results)}")
        last_search_diagnostics = diagnostics
        log.info("Pinterest search %r -> %d images; diagnostics=%s", query, len(results), diagnostics)
        return results[:limit]

    # Keep the Pinterest resource API as a secondary Pinterest-only source.
    endpoints = [
        "https://www.pinterest.com/resource/BaseSearchResource/get/",
        "https://www.pinterest.com/resource/SearchResource/get/",
    ]

    for page in range(1, 8):
        if len(results) >= limit:
            break

        data = {
            "options": {
                "query": query,
                "scope": "pins",
                "page_size": min(PINTEREST_PAGE_SIZE, limit - len(results)),
                "bookmarks": [bookmark] if bookmark else [],
            },
            "context": {},
        }
        params = {
            "source_url": f"/search/pins/?q={encoded}",
            "data": json.dumps(data, separators=(",", ":")),
        }

        payload = None
        for endpoint in endpoints:
            try:
                r = session.get(endpoint, params=params, headers=headers, timeout=REQUEST_TIMEOUT)
                if r.ok:
                    candidate = r.json()
                    pins = _extract_pins(candidate)
                    if pins:
                        payload = candidate
                        break
                    log.warning("Pinterest endpoint returned no pins: %s", endpoint)
                else:
                    log.warning("Pinterest endpoint %s returned HTTP %s", endpoint, r.status_code)
            except Exception as e:
                log.warning("Pinterest endpoint %s failed: %s", endpoint, e)

        if payload is None:
            break

        for pin in filter_excluded_pins(_extract_pins(payload)):
            url = pin["photo_url"]
            if url in seen:
                diagnostics["duplicates"] += 1
                continue
            seen.add(url)
            diagnostics["resource_new_images"] += 1
            diagnostics["selected"].append({"source": "Pinterest resource API", "id": pin.get("id", ""), "url": url})
            results.append({
                "id": pin.get("id") or str(len(results)),
                "photo_url": url,
                "thumb_url": url,
                "title": pin.get("title") or query,
            })
            if len(results) >= limit:
                break

        resource = payload.get("resource_response") or {}
        next_bookmark = resource.get("bookmark") or ""
        if not next_bookmark or next_bookmark == bookmark:
            break
        bookmark = next_bookmark
        time.sleep(0.25)

    diagnostics["final"] = len(results)
    diagnostics["stages"].append(f"final: {len(results)}")
    last_search_diagnostics = diagnostics
    log.info("Pinterest search %r -> %d images; diagnostics=%s", query, len(results), diagnostics)
    return results[:limit]


def download_image(url: str) -> bytes:
    r = session.get(
        url,
        timeout=REQUEST_TIMEOUT,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    r.raise_for_status()
    if not r.content:
        raise ValueError("empty image")
    if not r.headers.get("Content-Type", "").lower().startswith("image/"):
        sig = r.content[:12]
        if not (sig.startswith(b"\x89PNG") or sig.startswith(b"\xff\xd8") or sig.startswith(b"GIF8") or sig.startswith(b"RIFF") or sig.startswith(b"BM")):
            raise ValueError("URL did not return an image")
    return r.content


def convert_to_webp(data: bytes, sticker_format: str = "0") -> bytes:
    with Image.open(io.BytesIO(data)) as source:
        image = source.convert("RGBA")
        if sticker_format != "0":
            width_ratio, height_ratio = (int(part) for part in sticker_format.split(":", 1))
            target_ratio = width_ratio / height_ratio
            current_ratio = image.width / image.height
            if current_ratio > target_ratio:
                new_width = max(1, round(image.height * target_ratio))
                left = (image.width - new_width) // 2
                image = image.crop((left, 0, left + new_width, image.height))
            elif current_ratio < target_ratio:
                new_height = max(1, round(image.width / target_ratio))
                top = (image.height - new_height) // 2
                image = image.crop((0, top, image.width, top + new_height))

        # Telegram requires static stickers to have one side exactly 512 px
        # and the other side no larger than 512 px. thumbnail() alone does not
        # upscale small source images, so calculate the target size explicitly.
        scale = 512 / max(image.width, image.height)
        target_size = (
            max(1, round(image.width * scale)),
            max(1, round(image.height * scale)),
        )
        if image.size != target_size:
            image = image.resize(target_size, Image.Resampling.LANCZOS)

        out = io.BytesIO()
        image.save(out, format="WEBP", lossless=True, method=6)
        return out.getvalue()


def input_sticker(data: bytes, index: int) -> types.InputSticker:
    return types.InputSticker(
        sticker=types.InputFile(io.BytesIO(data), file_name=f"pin_{index}.webp"),
        format="static",
        emoji_list=["💎"],
    )


def pack_short_name(title: str, user_id: int) -> str:
    username = re.sub(r"[^A-Za-z0-9_]", "", (bot.get_me().username or "bot")).lower() or "bot"
    base = re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9]+", "_", title)).strip("_").lower()
    if not base or not base[0].isalpha():
        base = "pinterest"
    unique = f"{base}_{user_id}_{int(time.time())}"
    suffix = f"_by_{username}"
    unique = unique[: max(1, 64 - len(suffix))].rstrip("_")
    if not unique or not unique[0].isalpha():
        unique = "pinterest"
    return unique + suffix


def create_sticker_pack(owner_user_id: int, title: str, images: List[bytes]) -> str:
    if not images:
        raise ValueError("No stickers were generated")

    # IMPORTANT: this must be the Telegram user's ID, not chat.id,
    # bot.id, or any PostgreSQL/internal ID. The created sticker set is
    # owned by this Telegram user.
    owner_user_id = int(owner_user_id)
    short_name = pack_short_name(title, owner_user_id)
    log.info("Creating sticker pack %r for Telegram user_id=%s", title, owner_user_id)

    bot.create_new_sticker_set(
        user_id=owner_user_id,
        name=short_name,
        title=title[:64],
        stickers=[input_sticker(images[0], 1)],
        sticker_type="regular",
    )
    for i, data in enumerate(images[1:], 2):
        bot.add_sticker_to_set(
            user_id=owner_user_id,
            name=short_name,
            sticker=input_sticker(data, i),
            emojis="💎",
        )
    return short_name


@bot.message_handler(commands=["start", "help"])
def help_handler(message):
    bot.reply_to(
        message,
        "<b>🖼 Pinterest Sticker Bot</b>\n\n"
        "Найду картинки на Pinterest и соберу из них Telegram-стикерпак.\n\n"
        "<b>Команды:</b>\n"
        "<code>/theme Cats</code> — тема поиска\n"
        "<code>/name Cat Pack</code> — название пака\n"
        "<code>/limit 30</code> — лимит стикеров (1–120)\n"
        "<code>/format 1:1</code> — обрезка под формат (например, 1:1, 4:3)\n"
        "<code>/format 0</code> — без обрезки\n"
        "<code>/create</code> — найти картинки и создать пак\n"
        "<code>/status</code> — текущие настройки\n"
        "<code>/help</code> — помощь"
    )


@bot.message_handler(commands=["theme"])
def theme_handler(message):
    theme = message.text.partition(" ")[2].strip()
    if not theme:
        bot.reply_to(message, "❌ Пример: <code>/theme Minecraft</code>")
        return
    if len(theme) > 200:
        bot.reply_to(message, "❌ Тема слишком длинная: максимум 200 символов.")
        return
    save_user_setting(message.from_user.id, "theme", theme)
    bot.reply_to(message, f"✅ Тема: <b>{theme}</b>\nТеперь: <code>/name My Pack</code>")


@bot.message_handler(commands=["name"])
def name_handler(message):
    name = message.text.partition(" ")[2].strip()
    if not name:
        bot.reply_to(message, "❌ Пример: <code>/name Cat Pack</code>")
        return
    if len(name) > 64:
        bot.reply_to(message, "❌ Название пака максимум 64 символа.")
        return
    save_user_setting(message.from_user.id, "pack_name", name)
    bot.reply_to(message, f"✅ Название сохранено: <b>{name}</b>\nТеперь: <code>/create</code>")


@bot.message_handler(commands=["limit"])
def limit_handler(message):
    value = message.text.partition(" ")[2].strip()
    if not value:
        bot.reply_to(message, "❌ Пример: <code>/limit 30</code>\nДиапазон: 1–120")
        return
    try:
        limit = int(value)
    except ValueError:
        bot.reply_to(message, "❌ Лимит должен быть целым числом от 1 до 120.")
        return
    if not 1 <= limit <= ASSET_COUNT:
        bot.reply_to(message, f"❌ Лимит должен быть от 1 до {ASSET_COUNT}.")
        return
    save_user_setting(message.from_user.id, "sticker_limit", limit)
    bot.reply_to(message, f"✅ Лимит стикеров: <b>{limit}</b>\nТеперь: <code>/create</code>")


@bot.message_handler(commands=["format"])
def format_handler(message):
    value = message.text.partition(" ")[2].strip()
    if not value:
        bot.reply_to(message, "❌ Пример: <code>/format 1:1</code> или <code>/format 0</code>")
        return
    if value == "0":
        sticker_format = "0"
    else:
        match = re.fullmatch(r"([1-9][0-9]{0,2}):([1-9][0-9]{0,2})", value)
        if not match:
            bot.reply_to(message, "❌ Формат должен быть 0 или соотношением сторон, например <code>1:1</code>, <code>4:3</code>, <code>16:9</code>.")
            return
        sticker_format = f"{int(match.group(1))}:{int(match.group(2))}"
    save_user_setting(message.from_user.id, "sticker_format", sticker_format)
    description = "без обрезки" if sticker_format == "0" else f"<b>{sticker_format}</b>"
    bot.reply_to(message, f"✅ Формат стикеров: {description}\nТеперь: <code>/create</code>")


@bot.message_handler(commands=["status"])
def status_handler(message):
    uid = message.from_user.id
    theme, title, limit, sticker_format = get_user_settings(uid)
    bot.reply_to(
        message,
        "<b>⚙️ Настройки</b>\n\n"
        f"🔎 Тема: <b>{theme or 'не задана'}</b>\n"
        f"📦 Название: <b>{title or 'не задано'}</b>\n"
        f"🖼 Лимит: <b>{limit}</b>\n"
        f"✂️ Формат: <b>{'без обрезки' if sticker_format == '0' else sticker_format}</b>",
    )


def create_job(message):
    uid = message.from_user.id
    theme, title, limit, sticker_format = get_user_settings(uid)
    progress = bot.send_message(message.chat.id, f"🔎 Ищу до <b>{limit}</b> Pins по теме <b>{theme}</b>…")

    try:
        pins = search_pinterest(theme, limit)
        if not pins:
            bot.edit_message_text("❌ Pinterest не вернул изображения. Попробуй другую тему.", message.chat.id, progress.message_id)
            return

        d = dict(last_search_diagnostics or {})
        bot.edit_message_text(
            f"📌 Найдено <b>{len(pins)}</b> из <b>{limit}</b>. Скачиваю и конвертирую…",
            message.chat.id,
            progress.message_id,
        )

        images = []
        failed = 0

        def process_pin(pin):
            return convert_to_webp(download_image(pin["photo_url"]), sticker_format)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(process_pin, pin): pin for pin in pins}
            done = 0
            for future in as_completed(futures):
                pin = futures[future]
                done += 1
                try:
                    images.append(future.result())
                except Exception as e:
                    failed += 1
                    log.warning("Pin %s failed: %s", pin.get("id"), e)

                if done % 10 == 0 or done == len(pins):
                    try:
                        bot.edit_message_text(
                            f"📥 Обработка: <b>{done}/{len(pins)}</b>\n🖼 Готово: <b>{len(images)}</b>",
                            message.chat.id,
                            progress.message_id,
                        )
                    except Exception:
                        pass

        if not images:
            raise RuntimeError("Ни одного изображения не удалось скачать.")
        bot.edit_message_text(
            f"📦 Создаю <b>{title}</b>…\n🖼 Стикеров: <b>{len(images)}</b>",
            message.chat.id,
            progress.message_id,
        )
        # message.from_user.id is the actual Telegram account that owns
        # the sticker set. Keep this separate from message.chat.id.
        owner_user_id = int(message.from_user.id)
        short_name = create_sticker_pack(owner_user_id, title, images)
        url = f"https://t.me/addstickers/{short_name}"
        extra = f"\nℹ️ Не обработано: {failed}" if failed else ""
        diag = ""
        if len(images) < limit:
            if len(pins) < limit and d.get("html_pin_links", 0) == 0 and d.get("html_image_urls", 0) == 0 and d.get("resource_new_images", 0) == 0:
                why = "Pinterest не отдал извлекаемые Pin-ссылки или URL картинок."
            elif len(pins) >= limit and len(images) < limit:
                why = "Pinterest нашёл достаточно картинок, но часть не скачалась или не прошла конвертацию."
            elif d.get("html_images_accepted", 0) + d.get("resource_new_images", 0) <= 1:
                why = "Pinterest отдал только одну уникальную картинку; остальные результаты не были доступны или совпали."
            else:
                why = "Часть результатов оказалась недоступна, повторялась или не прошла конвертацию."
            selected_lines = []
            for item in d.get("selected", [])[:3]:
                path_part = urllib.parse.urlparse(item.get("url", "")).path.rsplit("/", 1)[-1]
                label = item.get("id") or path_part or "ID не найден"
                selected_lines.append(f"• {item.get('source', 'Pinterest')}: <code>{label}</code>")
            diag = (
                "\n\n<b>🔬 Почему получился такой результат</b>\n"
                f"📌 <b>Результат поиска</b>\n"
                f"Запрошено: <b>{limit}</b>\n"
                f"Найдено Pinterest: <b>{len(pins)}</b>\n"
                f"Скачано в пак: <b>{len(images)}</b>\n"
                f"Ошибок скачивания/конвертации: <b>{failed}</b>\n"
                f"🌐 HTTP поиска: <b>{d.get('page_http_status', 'нет данных')}</b>\n"
                f"📄 HTML: <b>{d.get('page_bytes', 0)} байт</b>\n"
                f"🔗 Pin-ссылок: <b>{d.get('html_pin_links', 0)}</b>\n"
                f"🖼 URL картинок: <b>{d.get('html_image_urls', 0)}</b>\n"
                f"🌐 Из HTML: <b>{d.get('html_images_accepted', 0)}</b>\n"
                f"⚡ Новых из API: <b>{d.get('resource_new_images', 0)}</b>\n"
                f"♻️ Дубликатов: <b>{d.get('duplicates', 0)}</b>\n"
                f"🧩 Этапы: <code>{', '.join(d.get('stages', []))}</code>\n"
                f"<i>{why}</i>"
            )
            if selected_lines:
                diag += "\nВыбранные результаты:\n" + "\n".join(selected_lines)
        bot.edit_message_text(
            f"🎉 <b>Готово!</b>\n\n"
            f"📦 <b>{title}</b>\n🖼 Стикеров: <b>{len(images)}</b>\n"
            f"🔎 Тема: <b>{theme}</b>{extra}\n\n"
            f'👉 <a href="{url}">Открыть стикерпак</a>{diag}',
            message.chat.id,
            progress.message_id,
            disable_web_page_preview=True,
        )
    except Exception as e:
        log.exception("create failed")
        error = str(e)[:1800]
        try:
            bot.edit_message_text(f"❌ <b>Не удалось создать пак.</b>\n\n<code>{error}</code>", message.chat.id, progress.message_id)
        except Exception:
            bot.send_message(message.chat.id, f"❌ Ошибка создания пака: <code>{error}</code>")


@bot.message_handler(commands=["create"])
def create_handler(message):
    uid = message.from_user.id
    theme, title, limit, sticker_format = get_user_settings(uid)
    if not theme:
        bot.reply_to(message, "❌ Сначала: <code>/theme Cats</code>")
        return
    if not title:
        bot.reply_to(message, "❌ Сначала: <code>/name Cat Pack</code>")
        return
    # Do the job inside this Vercel invocation. A detached ThreadPoolExecutor
    # is not reliable on serverless: Vercel can freeze the instance as soon as
    # the webhook response is returned, which made /create appear to hang.
    bot.send_message(message.chat.id, "⏳ Запустил сборку пака. Pinterest уже ищет картинки…")
    create_job(message)


@bot.message_handler(func=lambda m: True)
def unknown_handler(message):
    bot.reply_to(message, "🤔 Не знаю такой команды. Используй /help.")


@app.get("/")
def health():
    return "Pinterest Sticker Bot OK", 200


def register_webhook() -> bool:
    if not WEBHOOK_URL:
        log.error("WEBHOOK_URL is not configured")
        return False

    webhook = f"{WEBHOOK_URL}/api/webhook"
    try:
        info = requests.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getWebhookInfo",
            timeout=10,
        ).json()
        current = ((info.get("result") or {}).get("url") or "").rstrip("/")
        if current == webhook.rstrip("/"):
            log.info("Webhook already registered: %s", webhook)
            return True

        params = {"url": webhook}
        if WEBHOOK_SECRET:
            params["secret_token"] = WEBHOOK_SECRET

        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook",
            json=params,
            timeout=10,
        )
        payload = r.json()
        log.info(
            "setWebhook status=%s ok=%s description=%s webhook=%s",
            r.status_code,
            payload.get("ok"),
            payload.get("description"),
            webhook,
        )
        return bool(payload.get("ok"))
    except Exception:
        log.exception("webhook registration failed")
        return False


@app.get("/api/register-webhook")
def register_webhook_endpoint():
    ok = register_webhook()
    return {"ok": ok}, 200 if ok else 500


@app.post("/api/webhook")
def webhook():
    if WEBHOOK_SECRET:
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if supplied != WEBHOOK_SECRET:
            log.warning("Webhook rejected: invalid secret token")
            abort(403)

    try:
        raw = request.get_data(as_text=True)
        update = telebot.types.Update.de_json(raw)
        if not update:
            log.warning("Webhook received an empty/invalid Telegram update")
            return "", 200

        update_id = int(update.update_id)
        now = time.time()

        # Drop expired entries and reject duplicate deliveries before any bot
        # handler can run. Telegram retries the same update_id if the webhook
        # response is not acknowledged quickly enough.
        purge_old_updates()
        if not claim_update(update_id):
            log.warning("Duplicate Telegram update ignored: update_id=%s", update_id)
            return Response("ok\n", status=200, mimetype="text/plain")
        log.info("Telegram update received: update_id=%s", update_id)

        # Acknowledge Telegram immediately, then keep the Vercel Function
        # alive while the synchronous handler performs the sticker build.
        # Without this, a 60s+ /create job can cause Telegram to redeliver
        # the same update and create the pack again.
        @stream_with_context
        def generate():
            yield "ok\n"
            bot.process_new_updates([update])

        return Response(generate(), status=200, mimetype="text/plain")
    except Exception:
        log.exception("webhook error")
        return "", 200


@app.get("/api/health")
def api_health():
    return {"ok": True, "service": "pinterest-sticker-bot"}, 200


@app.get("/api/webhook-status")
def webhook_status():
    if not BOT_TOKEN:
        return {"ok": False, "error": "BOT_TOKEN is not configured"}, 500
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getWebhookInfo",
            timeout=10,
        )
        payload = r.json()
        result = payload.get("result") or {}
        return {
            "ok": bool(payload.get("ok")),
            "url": result.get("url", ""),
            "pending_update_count": result.get("pending_update_count", 0),
            "last_error_date": result.get("last_error_date"),
            "last_error_message": result.get("last_error_message"),
            "max_connections": result.get("max_connections"),
        }, 200 if payload.get("ok") else 502
    except Exception as e:
        log.exception("webhook status failed")
        return {"ok": False, "error": type(e).__name__}, 500


# Vercel Python entrypoint compatibility
handler = app
