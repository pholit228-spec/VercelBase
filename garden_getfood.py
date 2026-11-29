"""Manual garden harvest command for BOTIK.

Commands:
    /getfood 1
    забрать 1
    урожай 1

Harvests only the requested garden slot and all completed 6-hour cycles.
The state is stored in Neon/PostgreSQL, so this works correctly across
Vercel cold starts and separate serverless instances.
"""

import re
import time


_COMMAND_RE = re.compile(
    r"^\s*(?:/getfood|забрать|урожай)(?:@\w+)?\s*(\d+)\s*$",
    re.IGNORECASE,
)


async def handle_message(message, legacy_bot) -> bool:
    text = (message.text or "").strip()
    match = _COMMAND_RE.match(text)
    if not match:
        return False

    slot = int(match.group(1))
    user_id = int(message.from_user.id)

    period = float(getattr(legacy_bot, "GROUND_PERIOD", 6 * 60 * 60))
    food_title = getattr(legacy_bot, "_food_title", lambda food_id: str(food_id))

    from pg_backend import connect

    conn = connect()
    try:
        # Lock only this user's selected bed for the duration of the
        # transaction. This is reliable on PostgreSQL and avoids using
        # cursor.rowcount as a CAS signal.
        row = conn.execute(
            """
            SELECT food_id, last_harvest
            FROM grounds
            WHERE user_id=? AND slot=?
            FOR UPDATE
            """,
            (user_id, slot),
        ).fetchone()

        if not row:
            await message.answer(f"❌ Грядка №{slot} не найдена.")
            conn.rollback()
            return True

        food_id = row["food_id"]
        last = row["last_harvest"]

        if not food_id or last is None:
            await message.answer(f"🌱 Грядка №{slot} сейчас пустая.")
            conn.rollback()
            return True

        now = time.time()
        cycles = int((now - float(last)) // period)

        if cycles <= 0:
            remaining = max(0, int(period - (now - float(last))))
            hours, rem = divmod(remaining, 3600)
            minutes = rem // 60
            if hours:
                wait = f"{hours} ч {minutes} мин"
            else:
                wait = f"{minutes} мин"

            await message.answer(
                f"🌱 Грядка №{slot} ещё не созрела.\n"
                f"До урожая: {wait}."
            )
            conn.rollback()
            return True

        # Since the row is locked with FOR UPDATE, no second request can
        # harvest the same bed until this transaction commits.
        new_last = float(last) + cycles * period

        conn.execute(
            """
            UPDATE grounds
            SET last_harvest=?
            WHERE user_id=? AND slot=?
            """,
            (new_last, user_id, slot),
        )

        cur = conn.execute(
            """
            UPDATE food_inventory
            SET quantity=quantity+?
            WHERE user_id=? AND food_id=?
            """,
            (cycles, user_id, food_id),
        )

        if cur.rowcount == 0:
            conn.execute(
                """
                INSERT INTO food_inventory(user_id, food_id, quantity)
                VALUES(?, ?, ?)
                """,
                (user_id, food_id, cycles),
            )

        conn.commit()

        title = food_title(food_id)
        await message.answer(
            f"🌾 Урожай с грядки №{slot} собран!\n\n"
            f"🍽️ {title} ×{cycles}\n"
            f"📦 Еда добавлена в запас."
        )
        return True

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
