"""Vercel webhook entrypoint: aiogram 3.x + existing synchronous handlers."""

import asyncio
import ast
import hashlib
import os
import sys
import threading
import time
import traceback
import importlib.util
from pathlib import Path

from flask import Flask, abort, request
from aiogram import Bot, Dispatcher, Router
from aiogram.types import Update

if not os.environ.get("DATABASE_URL"):
    for key in (
        "STORAGE_POSTGRES_URL",
        "STORAGE_DATABASE_URL",
        "STORAGE_POSTGRES_URL_NO_SSL",
        "STORAGE_DATABASE_URL_UNPOOLED",
        "STORAGE_DATABASE_URL_NON_POOLING",
        "POSTGRES_URL",
        "POSTGRES_PRISMA_URL",
    ):
        value = os.environ.get(key)
        if value:
            os.environ["DATABASE_URL"] = value
            break

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

WEBHOOK_SECRET = (
    os.environ.get("WEBHOOK_SECRET")
    or hashlib.sha256(BOT_TOKEN.encode("utf-8")).hexdigest()
)

if not os.environ.get("DATABASE_URL"):
    raise RuntimeError("DATABASE_URL is missing: connect the Vercel project to Neon")

import sitecustomize  # noqa: F401,E402

app = Flask(__name__)

_legacy_bot = None
_db_checked = False

# В одном тёплом Vercel-инстансе legacy TeleBot — singleton, а Bot/event loop
# создаются на каждый webhook. Без блокировки параллельные запросы перезаписывают
# legacy.bot._bot/_loop друг у друга; ответы уходят в уже закрытую сессию.
_dispatch_lock = threading.Lock()

_aiogram_dispatcher = Dispatcher()
_router = Router()
_aiogram_dispatcher.include_router(_router)

def _register_telegram_webhook():
    """Point Telegram updates at this Render service after every process start."""
    webhook_base = (
        os.environ.get("WEBHOOK_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip().rstrip("/")
    if not webhook_base:
        raise RuntimeError(
            "WEBHOOK_URL and RENDER_EXTERNAL_URL are both missing; "
            "cannot register Telegram webhook"
        )

    async def _register():
        bot = Bot(BOT_TOKEN)
        try:
            url = f"{webhook_base}/webhook"
            await bot.set_webhook(
                url=url,
                secret_token=WEBHOOK_SECRET,
                allowed_updates=[
                    "message",
                    "callback_query",
                    "channel_post",
                    "chat_member",
                ],
            )
            info = await bot.get_webhook_info()
            print(
                f"[startup] Telegram webhook registered: {info.url}; "
                f"pending_updates={info.pending_update_count}",
                flush=True,
            )
        finally:
            await bot.session.close()

    asyncio.run(_register())


# Keep Telegram pointed at this Render instance whenever its single Gunicorn
# worker starts. This service runs one worker, so registration cannot race
# between multiple workers; it also repairs a stale webhook after restarts.
_register_telegram_webhook()


# Telegram webhook is configured once externally. Do not call setWebhook
# during Gunicorn worker imports: every worker would race and hit Telegram flood limits.


def _load_legacy_bot():
    """Load bot.py while replacing its old TeleBot import with our aiogram facade."""
    global _legacy_bot

    path = Path(__file__).resolve().parent.parent / "bot.py"
    source = path.read_text(encoding="utf-8")

    source = source.replace(
        "import telebot\n    from telebot import apihelper",
        "import aiogram_legacy as telebot\n    from aiogram_legacy import apihelper",
        1,
    )

    tree = ast.parse(source, filename=str(path))

    kept = []
    removed = 0
    for node in tree.body:
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "startup"
            and not node.value.args
            and not node.value.keywords
        ):
            removed += 1
            continue
        kept.append(node)

    if removed != 1:
        raise RuntimeError(
            f"Could not disable legacy startup() in bot.py (found {removed})"
        )

    tree.body = kept
    ast.fix_missing_locations(tree)

    spec = importlib.util.spec_from_file_location("bot", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not create loader for bot.py")

    module = importlib.util.module_from_spec(spec)
    module.__name__ = "bot"
    module.__file__ = str(path)
    sys.modules["bot"] = module

    exec(compile(tree, str(path), "exec"), module.__dict__)
    return module


def _get_legacy_bot():
    global _legacy_bot, _db_checked

    if _legacy_bot is None:
        print("[startup] loading bot.py with aiogram transport", flush=True)
        _legacy_bot = _load_legacy_bot()
        if isinstance(getattr(_legacy_bot, "SLIME_ENGLISH_NAMES", None), dict):
            _legacy_bot.SLIME_ENGLISH_NAMES["shimmer_slime"] = "Shimmer Slime"

        from glitch_food import install as install_glitch_food
        install_glitch_food(_legacy_bot)
        from top_system import install as install_top_system
        install_top_system(_legacy_bot)
        from largo_ui import install as install_largo_ui
        install_largo_ui(_legacy_bot)

    if not _db_checked:
        import pg_migrate
        pg_migrate.migrate_once()
        _db_checked = True
        print("[startup] Neon migration checked", flush=True)

    return _legacy_bot


def _track_bot_message(sent_message) -> None:
    """Persist bot-sent group messages for reliable 30s cleanup."""
    try:
        from pg_backend import connect

        chat = sent_message.chat
        if chat.type not in {"group", "supergroup"}:
            return

        conn = connect()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_message_cleanup (
                    chat_id BIGINT NOT NULL,
                    message_id BIGINT NOT NULL,
                    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (chat_id, message_id)
                )
            """)
            conn.execute(
                """
                INSERT INTO bot_message_cleanup (chat_id, message_id, sent_at)
                VALUES (?, ?, NOW())
                ON CONFLICT (chat_id, message_id) DO NOTHING
                """,
                (chat.id, sent_message.message_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception as exc:
        print(f"[auto-delete] could not track message: {exc}", file=sys.stderr, flush=True)



def _install_auto_delete(bot: Bot) -> None:
    """Track bot messages in groups; Vercel cron removes them after 30s."""
    methods = (
        "send_message",
        "send_photo",
        "send_video",
        "send_animation",
        "send_audio",
        "send_voice",
        "send_document",
        "send_sticker",
        "send_location",
        "send_contact",
        "send_dice",
        "send_game",
        "send_venue",
    )

    for method_name in methods:
        original = getattr(bot, method_name)

        async def wrapped(*args, _original=original, **kwargs):
            skip_auto_delete = bool(kwargs.pop("_skip_auto_delete", False))
            sent = await _original(*args, **kwargs)
            if not skip_auto_delete:
                _track_bot_message(sent)
            return sent

        setattr(bot, method_name, wrapped)


async def _dispatch_update(raw: dict):
    # legacy.bot хранит одну пару _bot/_loop. Сериализуем обработку в пределах
    # процесса, чтобы соседний webhook не заменил привязку до завершения handler.
    await asyncio.to_thread(_dispatch_lock.acquire)
    bot = None
    try:
        legacy = _get_legacy_bot()
        bot = Bot(BOT_TOKEN)
        _install_auto_delete(bot)

        legacy.bot.bind(bot, asyncio.get_running_loop())

        update = Update.model_validate(raw)
        await _aiogram_dispatcher.feed_update(bot, update)
    finally:
        try:
            if bot is not None:
                await bot.session.close()
        finally:
            _dispatch_lock.release()

def _group_greeting(chat_id: int):
    """Return the saved greeting for a group, or None when it is not configured."""
    from pg_backend import connect

    conn = connect()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS group_greetings (
                chat_id BIGINT PRIMARY KEY,
                greeting TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur = conn.execute(
            "SELECT greeting FROM group_greetings WHERE chat_id=?",
            (chat_id,),
        )
        row = cur.fetchone()
        conn.commit()
        return row[0] if row else None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _set_group_greeting(chat_id: int, greeting: str):
    """Persist one greeting per group in Neon PostgreSQL."""
    from pg_backend import connect

    conn = connect()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS group_greetings (
                chat_id BIGINT PRIMARY KEY,
                greeting TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        conn.execute(
            """
            INSERT INTO group_greetings (chat_id, greeting)
            VALUES (?, ?)
            ON CONFLICT (chat_id)
            DO UPDATE SET greeting=EXCLUDED.greeting, updated_at=NOW()
            """,
            (chat_id, greeting),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def _handle_group_features(message):
    """Handle persistent group greetings before legacy message dispatch."""
    chat = message.chat
    if chat.type not in {"group", "supergroup"}:
        return False

    text_value = (message.text or "").strip()

    if text_value.startswith("/setgreet"):
        admin_id = os.environ.get("ADMIN_ID", "").strip()
        if admin_id and str(message.from_user.id) == admin_id:
            greeting = text_value[len("/setgreet"):].strip()
            if not greeting:
                await message.answer("Использование: /setgreet Текст приветствия")
                return True

            _set_group_greeting(chat.id, greeting)
            await message.answer(f"Приветствие сохранено: {greeting}")
            return True

        await message.answer("Эту команду может использовать только администратор.")
        return True

    if message.new_chat_members:
        greeting = _group_greeting(chat.id)
        if greeting:
            for member in message.new_chat_members:
                await message.answer(f"{member.full_name}, {greeting}")

    return False


async def _handle_getdb(message):
    """Create and send a fresh backup from the real Neon DB using the same
    mechanism as the hourly backup."""
    admin_id = os.environ.get("ADMIN_ID", "").strip()
    if not admin_id or str(message.from_user.id) != admin_id:
        return False

    text_value = (message.text or "").strip().split()[0].split("@", 1)[0].lower()
    if text_value != "/getdb":
        return False

    # /getdb always snapshots the current Neon DB. It never reuses an old
    # Telegram file from bot_db_backups.
    try:
        from db_backup import run_hourly_backup
        result = run_hourly_backup()
        await message.answer(
            "✅ Актуальный backup реальной Neon БД создан и отправлен. "
            f"Размер: {result.get('size_text', result.get('size_mb', 0))}"
        )
    except Exception:
        await message.answer("❌ Не удалось создать актуальный backup реальной Neon БД.")
        raise

    return True

@_router.message()
async def _all_messages(message):
    if await _handle_getdb(message):
        return

    from advent_system import handle_message as handle_advent
    if await handle_advent(message):
        return

    from ad_filter import handle_message as handle_ad_filter
    if await handle_ad_filter(message):
        return

    legacy = _get_legacy_bot()

    from garden_getfood import handle_message as handle_getfood
    if await handle_getfood(message, legacy):
        return

    from garden_harvest_notify import handle_message as handle_garden_harvest
    await handle_garden_harvest(message, legacy)

    if await _handle_group_features(message):
        return

    from largo_system import handle_message as handle_largo_message
    if await handle_largo_message(legacy, message):
        return

    from trade_system import handle_message as handle_trade_message
    if await handle_trade_message(legacy, message):
        return

    await legacy.bot.dispatch_message(message)

    # Keep the existing /help output from bot.py and add Largo rules to it
    # without touching the large legacy help handler.
    from largo_help import handle_message as handle_largo_help
    await handle_largo_help(message)


@_router.channel_post()
async def _all_channel_posts(message):
    legacy = _get_legacy_bot()
    await legacy.bot.dispatch_channel_post(message)


@_router.callback_query()
async def _all_callbacks(callback):
    legacy = _get_legacy_bot()
    await legacy.bot.dispatch_callback(callback)


@_router.chat_member()
async def _all_chat_members(update):
    legacy = _get_legacy_bot()
    await legacy.bot.dispatch_chat_member(update)


def _claim_update(update_id: int) -> bool:
    """Atomically claim a Telegram update across all Vercel instances."""
    from pg_backend import connect

    conn = connect()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS telegram_processed_updates (
                update_id BIGINT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'processing',
                received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                finished_at TIMESTAMPTZ
            )
        """)
        cur = conn.execute(
            """
            INSERT INTO telegram_processed_updates (update_id, status)
            VALUES (?, 'processing')
            ON CONFLICT (update_id) DO NOTHING
            """,
            (update_id,),
        )
        claimed = cur.rowcount == 1
        conn.commit()
        return claimed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _finish_update(update_id: int, status: str) -> None:
    """Record the final outcome; the initial claim remains even on failure."""
    from pg_backend import connect

    conn = connect()
    try:
        conn.execute(
            """
            UPDATE telegram_processed_updates
            SET status=?, finished_at=NOW()
            WHERE update_id=?
            """,
            (status, update_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _check_secret():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        abort(403)

def _update_message_timestamp(raw: dict):
    """Return the Telegram message timestamp when this update contains one."""
    for key in ("message", "edited_message", "channel_post", "edited_channel_post"):
        item = raw.get(key)
        if isinstance(item, dict) and item.get("date") is not None:
            return item.get("date")

    callback = raw.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message")
        if isinstance(message, dict) and message.get("date") is not None:
            return message.get("date")

    return None


def _is_stale_update(raw: dict, max_age_seconds: int = 60) -> bool:
    """Ignore delayed message updates before any database work."""
    timestamp = _update_message_timestamp(raw)
    if timestamp is None:
        return False
    try:
        age = time.time() - float(timestamp)
    except (TypeError, ValueError):
        return False
    return age > max_age_seconds


@app.route("/", methods=["GET", "HEAD"])
def health():
    return "OK", 200


async def _cleanup_expired_bot_messages(limit=50):
    """Best-effort cleanup on every webhook; avoids relying on sub-hour Vercel cron."""
    try:
        from pg_backend import connect
        conn = connect()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_message_cleanup (
                    chat_id BIGINT NOT NULL,
                    message_id BIGINT NOT NULL,
                    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (chat_id, message_id)
                )
            """)
            cur = conn.execute(
                """
                SELECT chat_id, message_id
                FROM bot_message_cleanup
                WHERE sent_at < NOW() - INTERVAL '30 seconds'
                ORDER BY sent_at
                LIMIT ?
                """,
                (limit,),
            )
            rows = cur.fetchall()
            conn.commit()
        finally:
            conn.close()

        if not rows:
            return

        bot = Bot(BOT_TOKEN)
        deleted = 0
        try:
            for chat_id, message_id in rows:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=message_id)
                    deleted += 1
                except Exception as exc:
                    print(
                        f"[auto-delete] delete failed chat_id={chat_id} "
                        f"message_id={message_id}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                conn2 = connect()
                try:
                    conn2.execute(
                        "DELETE FROM bot_message_cleanup WHERE chat_id=? AND message_id=?",
                        (chat_id, message_id),
                    )
                    conn2.commit()
                finally:
                    conn2.close()
        finally:
            await bot.session.close()

        print(f"[auto-delete] webhook cleanup checked={len(rows)} deleted={deleted}", flush=True)
    except Exception as exc:
        print(f"[auto-delete] webhook cleanup failed: {exc}", file=sys.stderr, flush=True)


@app.route("/webhook", methods=["POST"])
async def webhook():
    _check_secret()

    try:
        raw = request.get_json(force=True, silent=False)
        if not isinstance(raw, dict):
            return "Invalid update", 400

        try:
            update_id = int(raw["update_id"])
        except (KeyError, TypeError, ValueError):
            return "Invalid update_id", 400

        print(f"[webhook] received update_id={update_id}", flush=True)

        # Skip delayed Telegram messages before Neon access and dispatch locking.
        # HTTP 200 tells Telegram not to retry an update we intentionally ignore.
        if _is_stale_update(raw):
            timestamp = _update_message_timestamp(raw)
            age = int(time.time() - float(timestamp))
            print(
                f"[webhook] stale update ignored update_id={update_id} age={age}s",
                flush=True,
            )
            return "Stale update ignored", 200

        if not _claim_update(update_id):
            print(f"[webhook] duplicate ignored update_id={update_id}", flush=True)
            return "Duplicate ignored", 200

        try:
            await _dispatch_update(raw)
            await _cleanup_expired_bot_messages()
        except Exception:
            print(
                f"[webhook] handler failed; update will not be replayed update_id={update_id}",
                file=sys.stderr,
                flush=True,
            )
            traceback.print_exc(file=sys.stderr)
            try:
                _finish_update(update_id, "failed")
            except Exception:
                traceback.print_exc(file=sys.stderr)
            return "Processed with handler error; replay suppressed", 200

        try:
            _finish_update(update_id, "completed")
        except Exception:
            print(
                f"[webhook] could not mark completed update_id={update_id}",
                file=sys.stderr,
                flush=True,
            )
            traceback.print_exc(file=sys.stderr)

        print(f"[webhook] completed update_id={update_id}", flush=True)
        return "", 200

    except Exception:
        print("[webhook] ERROR before update claim", file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
        return "Webhook processing failed", 500


@app.route("/cron/cleanup-bot-messages", methods=["GET", "POST"])
async def cron_cleanup_bot_messages():
    """Delete tracked bot messages older than 30 seconds in groups."""
    expected = os.environ.get("CRON_SECRET", "").strip()
    authorization = request.headers.get("Authorization", "")
    if expected and authorization != f"Bearer {expected}":
        abort(401)

    from pg_backend import connect

    conn = connect()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_message_cleanup (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (chat_id, message_id)
            )
        """)
        cur = conn.execute(
            """
            SELECT chat_id, message_id
            FROM bot_message_cleanup
            WHERE sent_at < NOW() - INTERVAL '30 seconds'
            ORDER BY sent_at
            LIMIT 100
            """
        )
        rows = cur.fetchall()
        conn.commit()
    finally:
        conn.close()

    bot = Bot(BOT_TOKEN)
    deleted = 0
    try:
        for chat_id, message_id in rows:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=message_id)
                deleted += 1
            except Exception as exc:
                print(
                    f"[auto-delete] delete failed chat_id={chat_id} "
                    f"message_id={message_id}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )

            conn = connect()
            try:
                conn.execute(
                    "DELETE FROM bot_message_cleanup WHERE chat_id=? AND message_id=?",
                    (chat_id, message_id),
                )
                conn.commit()
            finally:
                conn.close()
    finally:
        await bot.session.close()

    print(f"[auto-delete] checked={len(rows)} deleted={deleted}", flush=True)
    return {"ok": True, "checked": len(rows), "deleted": deleted}, 200


@app.route("/cron/db-backup", methods=["GET", "POST"])
def cron_db_backup():
    """Run the single authoritative hourly Neon backup."""
    # Only the designated backup project may execute this job. Both Vercel
    # projects share this repository, so the switch is project-local.
    if os.environ.get("BACKUP_ENABLED", "").strip().lower() != "true":
        return {"ok": True, "disabled": True}, 200

    expected = os.environ.get("CRON_SECRET", "").strip()
    authorization = request.headers.get("Authorization", "")
    if not expected or authorization != f"Bearer {expected}":
        abort(401)

    try:
        from db_backup import run_hourly_backup
        result = run_hourly_backup()
        print(f"[cron] database backup sent: {result}", flush=True)
        return {"ok": True, **result}, 200
    except Exception:
        print("[cron] database backup failed", file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
        return {"ok": False, "error": "Backup failed"}, 500
