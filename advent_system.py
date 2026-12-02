"""December 2026 Advent Calendar for BOTIK."""

import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pg_backend import connect

TZ = ZoneInfo("Asia/Almaty")
ALIASES = {"advent", "эвент", "ивент", "адвент", "календарь"}

REWARDS = {
    1: ("💵", "100 Newbucks", "bucks", 100),
    2: ("💵", "150 Newbucks", "bucks", 150),
    3: ("💎", "2 розовых плорта", "plort", ("def_slime", 2)),
    4: ("🥕", "5 морковок", "food", ("carrot", 5)),
    5: ("💵", "250 Newbucks", "bucks", 250),
    6: ("🍎", "5 случайных обычных еды", "food_random", 5),
    7: ("💵", "300 Newbucks", "bucks", 300),
    8: ("💎", "3 розовых плорта", "plort", ("def_slime", 3)),
    9: ("💵", "400 Newbucks", "bucks", 400),
    10: ("🥕", "10 морковок", "food", ("carrot", 10)),
    11: ("💵", "450 Newbucks", "bucks", 450),
    12: ("✨", "5 плортов случайных редких слаймов", "plort_random", 5),
    13: ("💵", "500 Newbucks", "bucks", 500),
    14: ("🎨", "секретный праздничный стиль", "style", "winter"),
    15: ("💵", "650 Newbucks", "bucks", 650),
    16: ("🍎", "10 случайных обычных еды", "food_random", 10),
    17: ("💵", "750 Newbucks", "bucks", 750),
    18: ("💎", "5 плортов", "plort_random", 5),
    19: ("💵", "900 Newbucks", "bucks", 900),
    20: ("🍭", "1 сахарный леденец", "food", ("sugar_candy", 1)),
    21: ("💵", "1000 Newbucks", "bucks", 1000),
    22: ("✨", "7 плортов", "plort_random", 7),
    23: ("💵", "1100 Newbucks", "bucks", 1100),
    24: ("🎁", "праздничный набор еды", "food_random", 12),
    25: ("💵", "1250 Newbucks", "bucks", 1250),
    26: ("💎", "10 розовых плортов", "plort", ("def_slime", 10)),
    27: ("💵", "1500 Newbucks", "bucks", 1500),
    28: ("🎨", "ещё один секретный зимний стиль", "style", "winter2"),
    29: ("💵", "2000 Newbucks", "bucks", 2000),
    30: ("🎄", "5 праздничных плортов", "plort", ("santa_slime", 5)),
    31: ("🎅", "ЛИМИТИРОВАННЫЙ САНТА СЛАЙМ", "santa", "santa_slime"),
}

def _now():
    return datetime.now(TZ)

def _is_trigger(text):
    if not text:
        return False
    first = text.strip().lower().split(maxsplit=1)[0].split("@", 1)[0]
    return first in {"/advent", *ALIASES}

def _ensure_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS advent_progress (
            user_id BIGINT PRIMARY KEY,
            claimed_day INTEGER NOT NULL DEFAULT 0,
            last_claim_at TIMESTAMPTZ,
            locked INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS advent_styles (
            user_id BIGINT NOT NULL,
            style_key TEXT NOT NULL,
            PRIMARY KEY(user_id, style_key)
        )
    """)

def _ensure_user(conn, user_id):
    conn.execute("""
        INSERT INTO users(user_id, new_bucks, last_passive, updated_at)
        VALUES(?, 0, ?, ?)
        ON CONFLICT(user_id) DO NOTHING
    """, (user_id, time.time(), time.time()))

def _add_bucks(conn, user_id, amount):
    _ensure_user(conn, user_id)
    conn.execute("UPDATE users SET new_bucks=new_bucks+?, updated_at=? WHERE user_id=?",
                 (amount, time.time(), user_id))

def _add_food(conn, user_id, food_id, amount):
    row = conn.execute(
        "SELECT quantity FROM food_inventory WHERE user_id=? AND food_id=?",
        (user_id, food_id),
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE food_inventory SET quantity=quantity+? WHERE user_id=? AND food_id=?",
            (amount, user_id, food_id),
        )
    else:
        conn.execute(
            "INSERT INTO food_inventory(user_id, food_id, quantity) VALUES(?, ?, ?)",
            (user_id, food_id, amount),
        )

def _add_plort(conn, user_id, slime_key, amount):
    row = conn.execute(
        "SELECT quantity FROM plort_inventory WHERE user_id=? AND slime_key=?",
        (user_id, slime_key),
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE plort_inventory SET quantity=quantity+? WHERE user_id=? AND slime_key=?",
            (amount, user_id, slime_key),
        )
    else:
        conn.execute(
            "INSERT INTO plort_inventory(user_id, slime_key, quantity) VALUES(?, ?, ?)",
            (user_id, slime_key, amount),
        )

def _add_slime(conn, user_id, slime_key):
    row = conn.execute(
        "SELECT count FROM collections WHERE user_id=? AND slime_key=?",
        (user_id, slime_key),
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE collections SET count=count+1 WHERE user_id=? AND slime_key=?",
            (user_id, slime_key),
        )
    else:
        conn.execute(
            "INSERT INTO collections(user_id, slime_key, count) VALUES(?, ?, 1)",
            (user_id, slime_key),
        )

    now = time.time()
    conn.execute("""
        INSERT INTO slime_instances(user_id, slime_key, acquired_at, last_fed_at)
        VALUES(?, ?, ?, ?)
    """, (user_id, slime_key, now, now))

def _grant(conn, user_id, kind, value):
    if kind == "bucks":
        _add_bucks(conn, user_id, int(value))
        return
    if kind == "food":
        food_id, amount = value
        _add_food(conn, user_id, food_id, int(amount))
        return
    if kind == "plort":
        slime_key, amount = value
        _add_plort(conn, user_id, slime_key, int(amount))
        return
    if kind == "santa":
        _add_slime(conn, user_id, value)
        return
    if kind == "style":
        conn.execute(
            "INSERT INTO advent_styles(user_id, style_key) VALUES(?, ?) ON CONFLICT DO NOTHING",
            (user_id, value),
        )
        return
    if kind in {"food_random", "plort_random"}:
        import random
        if kind == "food_random":
            foods = ["carrot", "pogofruit", "cuberry", "mint_mango", "heart_beet"]
            for _ in range(int(value)):
                _add_food(conn, user_id, random.choice(foods), 1)
        else:
            plorts = ["def_slime", "blue_slime", "boom_slime", "crystal_slime",
                      "honey_slime", "mosaic_slime", "rad_slime"]
            for _ in range(int(value)):
                _add_plort(conn, user_id, random.choice(plorts), 1)

def _format_reward(kind, value, description):
    if kind == "bucks":
        return f"💵 +{value} Newbucks"
    if kind == "food":
        food_id, amount = value
        name = "🥕 Морковь" if food_id == "carrot" else "🍭 Сахарный леденец"
        return f"{name} ×{amount}"
    if kind == "plort":
        slime_key, amount = value
        name = "Розовый плорт" if slime_key == "def_slime" else "🎄 Праздничный плорт"
        return f"💎 {name} ×{amount}"
    if kind == "santa":
        return "🎅 Санта Слайм — ЛИМИТКА"
    if kind == "style":
        return "🎨 Праздничный стиль"
    return f"{description}"

async def handle_message(message):
    if not _is_trigger(message.text):
        return False

    user_id = int(message.from_user.id)
    now = _now()

    if now < datetime(2026, 12, 1, tzinfo=TZ):
        await message.answer("🎄 Декабрьский Адвент ещё не начался.")
        return True

    conn = connect()
    try:
        _ensure_tables(conn)
        _ensure_user(conn, user_id)
        row = conn.execute(
            "SELECT claimed_day, last_claim_at, locked FROM advent_progress WHERE user_id=?",
            (user_id,),
        ).fetchone()

        claimed_day = int(row["claimed_day"]) if row else 0
        locked = bool(row["locked"]) if row else False
        last_claim = row["last_claim_at"] if row else None

        # Older versions of the Advent code could lock a user after only 24h.
        # If that old lock is still present but the previous claim is within the
        # new 72h window, automatically recover the streak.
        if locked and last_claim is not None:
            elapsed_since_claim = now - last_claim
            if elapsed_since_claim <= timedelta(hours=72):
                conn.execute(
                    "UPDATE advent_progress SET locked=0 WHERE user_id=?",
                    (user_id,),
                )
                conn.commit()
                locked = False

        if locked:
            await message.answer(
                "🔒 Адвент для тебя завершён досрочно.\n\n"
                "Ты пропустил хотя бы один день, поэтому следующие подарки больше недоступны."
            )
            return True

        if row is None and now.year == 2026 and now.month == 12 and now.day > 3:
            await message.answer(
                "⏰ Начать Адвент можно было только с 1 по 3 декабря.\n\n"
                "Если ты начал раньше — продолжай свою серию."
            )
            return True

        if claimed_day >= 31:
            await message.answer(
                "🎄 Ты уже прошёл весь Адвент!\n"
                "🎅 Санта Слайм уже в твоей коллекции."
            )
            return True

        expected_day = claimed_day + 1

        # Keep the 24h cooldown so a gift cannot be claimed twice on the same
        # personal schedule. The deadline to claim the next gift is 72 hours
        # after the previous claim, so normal delays/clock-boundary seconds do
        # not instantly break the streak.
        if last_claim is not None:
            elapsed = now - last_claim
            if elapsed < timedelta(hours=24):
                left = timedelta(hours=24) - elapsed
                hours = int(left.total_seconds() // 3600)
                minutes = int((left.total_seconds() % 3600) // 60)
                await message.answer(
                    f"⏳ Подарок уже получен.\n"
                    f"Следующий можно забрать через **{hours} ч. {minutes} мин.**",
                    parse_mode="Markdown",
                )
                return True

            if elapsed > timedelta(hours=72):
                conn.execute(
                    "INSERT INTO advent_progress(user_id, claimed_day, last_claim_at, locked) "
                    "VALUES(?, ?, ?, 1) "
                    "ON CONFLICT(user_id) DO UPDATE SET locked=1",
                    (user_id, claimed_day, last_claim),
                )
                conn.commit()
                await message.answer(
                    f"❌ Ты пропустил **день {expected_day}**.\n\n"
                    "🔒 Серия Адвента прервана. Остальные подарки получить уже нельзя."
                )
                return True

        if expected_day > 31:
            await message.answer("🎄 Ты уже прошёл весь Адвент!")
            return True

        reward = REWARDS[expected_day]
        _grant(conn, user_id, reward[2], reward[3])
        conn.execute("""
            INSERT INTO advent_progress(user_id, claimed_day, last_claim_at, locked)
            VALUES(?, ?, ?, 0)
            ON CONFLICT(user_id) DO UPDATE SET
                claimed_day=excluded.claimed_day,
                last_claim_at=excluded.last_claim_at,
                locked=0
        """, (user_id, expected_day, now))
        conn.commit()

        reward_text = _format_reward(reward[2], reward[3], reward[1])
        if expected_day == 31:
            text = (
                "🎄 **АДВЕНТ — ФИНАЛ 31/31** 🎄\n\n"
                "🎅 **САНТА СЛАЙМ**\n\n"
                "🏆 Ты прошёл весь декабрьский Адвент!\n"
                "✨ Это лимитированный праздничный слайм.\n\n"
                "🎁 Награда: **Санта Слайм**\n"
                "💎 Его плорт — самый дорогой в игре, от **250 💵**.\n"
                "🍭 Его единственная еда — сахарный леденец.\n\n"
                "🎄 С Новым годом от BOTIK!"
            )
        else:
            next_text = "через 24 часа"
            text = (
                f"🎄 **АДВЕНТ — ДЕНЬ {expected_day}/31** 🎄\n\n"
                f"🎁 **{reward_text}**\n\n"
                f"✨ Подарок: {reward[1]}\n"
                f"⏳ Следующий подарок — {next_text}.\n\n"
                f"🔥 Не пропусти следующий подарок: пропуск оборвёт серию!"
            )

        image_path = {
            20: "advent_candy.jpg",
            31: "advent_santa.jpg",
            30: "advent_plort.jpg",
        }.get(expected_day)

        if image_path:
            local = os.path.join(os.path.dirname(__file__), image_path)
            local = os.path.join(os.path.dirname(os.path.dirname(__file__)), image_path)
            if os.path.isfile(local):
                try:
                    from aiogram.types import FSInputFile
                    await message.answer_photo(photo=FSInputFile(local), caption=text, parse_mode="Markdown")
                    return True
                except Exception:
                    pass

        await message.answer(text, parse_mode="Markdown")
        return True
    finally:
        conn.close()
