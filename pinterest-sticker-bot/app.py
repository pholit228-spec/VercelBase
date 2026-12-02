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
from flask import Flask, request, abort
import telebot
from telebot import types
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")
ASSET_COUNT = 120
PINTEREST_PAGE_SIZE = 50
REQUEST_TIMEOUT = 20
MAX_RETRIES = 3

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=False)
app = Flask(__name__)
executor = ThreadPoolExecutor(max_workers=4)

user_themes: Dict[int, str] = {}
user_names: Dict[int, str] = {}
user_limits: Dict[int, int] = {}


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


def search_pinterest(query: str, limit: int = ASSET_COUNT) -> List[Dict]:
    query = query.strip()
    if not query:
        return []

    encoded = urllib.parse.quote(query)
    results, seen = [], set()
    bookmark = ""

    endpoints = [
        "https://www.pinterest.com/resource/BaseSearchResource/get/",
        "https://www.pinterest.com/resource/SearchResource/get/",
    ]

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

    # Pinterest can reject the resource endpoint when the session has no
    # browser cookies. Bootstrap the session first, then retry the API.
    try:
        session.get(
            f"https://www.pinterest.com/search/pins/?q={encoded}",
            headers={
                "User-Agent": headers["User-Agent"],
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,*/*;q=0.8",
                "Accept-Language": headers["Accept-Language"],
                "Referer": "https://www.pinterest.com/",
            },
            timeout=REQUEST_TIMEOUT,
        )
    except Exception as e:
        log.warning("Pinterest session bootstrap failed: %s", e)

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
                r = session.get(
                    endpoint,
                    params=params,
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                )
                if r.ok:
                    candidate = r.json()
                    if _extract_pins(candidate):
                        payload = candidate
                        break
                    log.warning("Pinterest endpoint returned no pins: %s", endpoint)
                else:
                    log.warning(
                        "Pinterest endpoint %s returned HTTP %s",
                        endpoint,
                        r.status_code,
                    )
                    # A 403 from one resource endpoint should not abort the
                    # whole search; try the alternate endpoint and HTML below.
            except Exception as e:
                log.warning("Pinterest endpoint %s failed: %s", endpoint, e)

        if payload is None:
            try:
                page_url = f"https://www.pinterest.com/search/pins/?q={encoded}"
                html = session.get(page_url, headers=headers, timeout=REQUEST_TIMEOUT).text
                urls = re.findall(
                    r'https?://[^"\\\s]+?\.(?:jpg|jpeg|png|webp)(?:\?[^"\\\s]*)?',
                    html,
                    flags=re.I,
                )
                pins_from_html = [{"photo_url": u.replace("\\/", "/"), "title": query} for u in urls]
                if pins_from_html:
                    payload = {"resource_response": {"data": pins_from_html}}
                else:
                    log.warning("Pinterest HTML fallback returned no image URLs")
            except Exception as e:
                log.warning("Pinterest HTML fallback failed: %s", e)

        if payload is None:
            break

        pins = _extract_pins(payload)
        if not pins:
            break

        for pin in pins:
            url = pin["photo_url"]
            if url in seen:
                continue
            seen.add(url)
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
        if not next_bookmark or next_bookmark == bookmark or len(pins) == 0:
            break
        bookmark = next_bookmark
        time.sleep(0.25)

    log.info("Pinterest search %r -> %d images", query, len(results))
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


def convert_to_webp(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as image:
        image = image.convert("RGBA")
        image.thumbnail((512, 512), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        canvas.alpha_composite(image, ((512 - image.width) // 2, (512 - image.height) // 2))
        out = io.BytesIO()
        canvas.save(out, format="WEBP", lossless=True, method=6)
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


def create_sticker_pack(user_id: int, title: str, images: List[bytes]) -> str:
    if not images:
        raise ValueError("No stickers were generated")
    short_name = pack_short_name(title, user_id)
    bot.create_new_sticker_set(
        user_id=user_id,
        name=short_name,
        title=title[:64],
        stickers=[input_sticker(images[0], 1)],
        sticker_type="regular",
    )
    for i, data in enumerate(images[1:], 2):
        bot.add_sticker_to_set(
            user_id=user_id,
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
    user_themes[message.from_user.id] = theme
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
    user_names[message.from_user.id] = name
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
    user_limits[message.from_user.id] = limit
    bot.reply_to(message, f"✅ Лимит стикеров: <b>{limit}</b>\nТеперь: <code>/create</code>")


@bot.message_handler(commands=["status"])
def status_handler(message):
    uid = message.from_user.id
    bot.reply_to(
        message,
        "<b>⚙️ Настройки</b>\n\n"
        f"🔎 Тема: <b>{user_themes.get(uid, 'не задана')}</b>\n"
        f"📦 Название: <b>{user_names.get(uid, 'не задано')}</b>\n"
        f"🖼 Лимит: <b>{user_limits.get(uid, ASSET_COUNT)}</b>",
    )


def create_job(message):
    uid = message.from_user.id
    theme = user_themes.get(uid)
    title = user_names.get(uid)
    limit = user_limits.get(uid, ASSET_COUNT)
    progress = bot.send_message(message.chat.id, f"🔎 Ищу до <b>{limit}</b> Pins по теме <b>{theme}</b>…")

    try:
        pins = search_pinterest(theme, limit)
        if not pins:
            bot.edit_message_text("❌ Pinterest не вернул изображения. Попробуй другую тему.", message.chat.id, progress.message_id)
            return

        bot.edit_message_text(
            f"📌 Найдено <b>{len(pins)}</b>. Скачиваю и конвертирую…",
            message.chat.id,
            progress.message_id,
        )

        images = []
        failed = 0

        def process_pin(pin):
            return convert_to_webp(download_image(pin["photo_url"]))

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
                            f"📥 Обработка: <b>{done}/{len(pins)}</b>\\n🖼 Готово: <b>{len(images)}</b>",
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
        short_name = create_sticker_pack(uid, title, images)
        url = f"https://t.me/addstickers/{short_name}"
        extra = f"\nℹ️ Не обработано: {failed}" if failed else ""
        bot.edit_message_text(
            f"🎉 <b>Готово!</b>\n\n"
            f"📦 <b>{title}</b>\n🖼 Стикеров: <b>{len(images)}</b>\n"
            f"🔎 Тема: <b>{theme}</b>{extra}\n\n"
            f"👉 <a href=\"{url}\">Открыть стикерпак</a>",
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
    if not user_themes.get(uid):
        bot.reply_to(message, "❌ Сначала: <code>/theme Cats</code>")
        return
    if not user_names.get(uid):
        bot.reply_to(message, "❌ Сначала: <code>/name Cat Pack</code>")
        return
    bot.send_message(message.chat.id, "⏳ Запустил сборку пака. Это может занять несколько минут.")
    executor.submit(create_job, message)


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

        log.info("Telegram update received: update_id=%s", update.update_id)

        bot.process_new_updates([update])
        return "", 200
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
