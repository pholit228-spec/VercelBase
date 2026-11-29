"""Dynamic Largo slime genetics for BOTIK.

A normal slime can be crossed by feeding it a foreign plort:
    /ларго розовый мяуровый плорт
    /eat розовый мяуровый плорт

A Largo stores both parent slime keys in its generated key:
    largo__def_slime__tabby_slime

Feeding a third slime's plort to a Largo turns that individual into a Tarr.
Feeding a Largo produces plorts of both parents.
"""

import re
import time

from pg_backend import connect

PREFIX = "largo__"
TARR_KEY = "tarr_slime"
FEED_COOLDOWN = 2 * 60 * 60


def is_largo_key(key: str) -> bool:
    return str(key).startswith(PREFIX)


def largo_parents(key: str):
    if not is_largo_key(key):
        return None
    parts = str(key).split("__")
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def make_largo_key(a: str, b: str) -> str:
    return PREFIX + "__".join(sorted((str(a), str(b))))


def _clean_name(value: str) -> str:
    return re.sub(r"[^\w\sа-яА-ЯёЁ-]", "", str(value).lower()).strip()


def _base_display_name(slimes: dict, key: str) -> str:
    if key == "def_slime":
        return "Розовый"
    raw = slimes.get(key, {}).get("Name", key)
    raw = re.sub(r"[^\w\sа-яА-ЯёЁ-]", " ", str(raw))
    raw = re.sub(r"\s+", " ", raw).strip()
    # Legacy names may contain "слайм" in the middle (e.g. "Газява-слайм").
    # Remove it anywhere so Largo names stay clean and searchable.
    raw = re.sub(r"\s*(?:слайм|slime)\s*", " ", raw, flags=re.I)
    raw = re.sub(r"\s*-\s*", "-", raw)
    raw = re.sub(r"\s+", " ", raw).strip(" -")
    return raw or key


def largo_display_name(slimes: dict, key: str) -> str:
    parents = largo_parents(key)
    if not parents:
        return str(slimes.get(key, {}).get("Name", key))
    a, b = parents
    return f"{_base_display_name(slimes, a)}-{_base_display_name(slimes, b)} ларго"


def _english_name(legacy, key: str) -> str:
    names = getattr(legacy, "SLIME_ENGLISH_NAMES", {}) or {}
    if key in names:
        return str(names[key])
    if key == "def_slime":
        return "Pink Slime"
    slimes = legacy.load_slimes()
    raw = slimes.get(key, {}).get("Name", key)
    raw = re.sub(r"^[^\wА-Яа-яЁё]+", "", str(raw))
    raw = re.sub(r"\s*(?:слайм|slime)\s*$", "", raw, flags=re.I)
    return str(raw) + " Slime"


def _resolve_builtin(legacy, name: str):
    return legacy.find_slime_key_by_name(name, legacy.load_slimes())


def _repair_largo_inventory(conn, user_id: int):
    """Keep Largo collection counts consistent with real instances.

    Older releases could increment collections without creating a matching
    slime_instances row. That made one Largo feedable while phantom copies
    appeared in /collection. A Largo type is intended to exist only once per
    user, so collapse duplicate physical rows and make collections mirror it.
    """
    rows = conn.execute(
        """SELECT id, slime_key FROM slime_instances
           WHERE user_id=? AND slime_key LIKE ?
           ORDER BY id""",
        (user_id, PREFIX + "%"),
    ).fetchall()
    # Keep every physical instance: #2/#3 must refer to real rows.
    # Only synchronize the aggregate collection count with those rows.
    keys = {str(r["slime_key"]) for r in rows}
    for key in keys:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM slime_instances WHERE user_id=? AND slime_key=?",
            (user_id, key),
        ).fetchone()
        n = int(count["n"] if count else 0)
        if n:
            conn.execute(
                """INSERT INTO collections(user_id, slime_key, count)
                   VALUES(?, ?, ?)
                   ON CONFLICT(user_id, slime_key)
                   DO UPDATE SET count=excluded.count""",
                (user_id, key, n),
            )
        else:
            conn.execute(
                "DELETE FROM collections WHERE user_id=? AND slime_key=?",
                (user_id, key),
            )

    phantom = conn.execute(
        """SELECT slime_key FROM collections
           WHERE user_id=? AND slime_key LIKE ?
             AND slime_key NOT IN (
                 SELECT slime_key FROM slime_instances
                 WHERE user_id=? AND slime_key LIKE ?
             )""",
        (user_id, PREFIX + "%", user_id, PREFIX + "%"),
    ).fetchall()
    for row in phantom:
        conn.execute(
            "DELETE FROM collections WHERE user_id=? AND slime_key=?",
            (user_id, str(row["slime_key"])),
        )


def _owned_largo_keys(user_id: int):
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT DISTINCT slime_key FROM slime_instances "
            "WHERE user_id=? AND slime_key LIKE ?",
            (user_id, PREFIX + "%"),
        ).fetchall()
        return [str(row["slime_key"]) for row in rows]
    finally:
        conn.close()


def _resolve_target(legacy, user_id: int, name: str):
    key = _resolve_builtin(legacy, name)
    if key:
        return key
    wanted = _clean_name(name)
    slimes = legacy.load_slimes()
    for key in _owned_largo_keys(user_id):
        if _clean_name(largo_display_name(slimes, key)) == wanted:
            return key
        if wanted == _clean_name(key.replace("__", " ")):
            return key
    return None


def _resolve_plort(legacy, name: str):
    cleaned = re.sub(r"\bплорт(?:а|ов)?\b", " ", str(name), flags=re.I)
    cleaned = re.sub(r"\bplort(?:s)?\b", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return _resolve_builtin(legacy, cleaned)


def _find_crossing_keys(legacy, user_id: int, rest: str):
    tokens = rest.split()
    if len(tokens) < 2:
        return None, None
    for split_at in range(1, len(tokens)):
        left = " ".join(tokens[:split_at])
        right = " ".join(tokens[split_at:])
        target = _resolve_target(legacy, user_id, left)
        plort = _resolve_plort(legacy, right)
        if target and plort:
            return target, plort
        target = _resolve_target(legacy, user_id, right)
        plort = _resolve_plort(legacy, left)
        if target and plort:
            return target, plort
    return None, None


def _collection_add(conn, user_id: int, key: str):
    conn.execute(
        """INSERT INTO collections(user_id, slime_key, count)
           VALUES(?, ?, 1)
           ON CONFLICT(user_id, slime_key)
           DO UPDATE SET count=collections.count+1""",
        (user_id, key),
    )


def _collection_remove_one(conn, user_id: int, key: str):
    row = conn.execute(
        "SELECT count FROM collections WHERE user_id=? AND slime_key=? FOR UPDATE",
        (user_id, key),
    ).fetchone()
    if not row or int(row["count"]) < 1:
        return False
    count = int(row["count"]) - 1
    if count:
        conn.execute(
            "UPDATE collections SET count=? WHERE user_id=? AND slime_key=?",
            (count, user_id, key),
        )
    else:
        conn.execute(
            "DELETE FROM collections WHERE user_id=? AND slime_key=?",
            (user_id, key),
        )
    return True


def _pick_instance(conn, user_id: int, key: str, instance_number: int = 1):
    """Lock and return one exact owned instance.

    instance_number is 1-based, so #2 means the second copy of the
    same slime/Largo type. Without a selector we keep the old behaviour and
    use the first instance.
    """
    if instance_number < 1:
        return None
    rows = conn.execute(
        """SELECT *
           FROM slime_instances
           WHERE user_id=? AND slime_key=?
           ORDER BY id
           LIMIT 1 OFFSET ?
           FOR UPDATE""",
        (user_id, key, instance_number - 1),
    ).fetchall()
    return rows[0] if rows else None


def _parse_instance_selector(name: str):
    """Return (name_without_selector, 1-based instance number).

    Supported forms:
      мяуровый #2
      мяуровый №2
      мяуровый-розовый #2
      мяуровый-розовый ларго #2

    The selector belongs to the Largo name, so it is removed before
    resolving the display name.
    """
    value = re.sub(r"\s+", " ", str(name).strip())
    match = re.search(r"(?:^|\s)[#№](\d+)\s*$", value)
    if not match:
        return value, 1
    number = int(match.group(1))
    base = value[:match.start()].strip()
    return base, number


def _resolve_target_with_instance(legacy, user_id: int, name: str):
    base_name, instance_number = _parse_instance_selector(name)
    key = _resolve_target(legacy, user_id, base_name)
    return key, instance_number


def _convert_instance(conn, user_id: int, instance_id: int, old_key: str, new_key: str):
    conn.execute(
        """UPDATE slime_instances
           SET slime_key=?, last_fed_at=?, wild_since=NULL,
               wild_attack_done=0, last_feed_action_at=0
           WHERE id=? AND user_id=? AND slime_key=?""",
        (new_key, time.time(), instance_id, user_id, old_key),
    )
    if not _collection_remove_one(conn, user_id, old_key):
        raise RuntimeError("source collection disappeared during Largo conversion")
    _collection_add(conn, user_id, new_key)


async def _cross(legacy, message, rest: str):
    user_id = int(message.from_user.id)

    # A selector may be attached to the source slime/Largo:
    # /ларго мяуровый-розовый #2 третий плорт
    base_rest, instance_number = _parse_instance_selector(rest)
    target, plort = _find_crossing_keys(legacy, user_id, base_rest)
    if not target or not plort:
        await message.answer(
            "🧬 Использование: /ларго [слайм] [плорт]\n"
            "Пример: /ларго розовый мяуровый плорт"
        )
        return True
    if target == TARR_KEY:
        await message.answer("💀 Варр уже является конечной формой. Его нельзя скрестить.")
        return True
    if plort == TARR_KEY:
        await message.answer("💀 Плорт Варра нельзя использовать для создания Ларго.")
        return True
    parents = largo_parents(target)
    if parents:
        if plort in parents:
            await message.answer(
                "❌ Это плорт одного из родителей Ларго — нужен плорт третьего слайма."
            )
            return True
        new_key = TARR_KEY
        result = (
            "💀 Ларго превратился в Варра!\n"
            f"Поглощён плорт: {legacy.load_slimes().get(plort, {}).get('Name', plort)}"
        )
    # Keep the instance selector visible in the response when the user used one.
    if instance_number > 1:
        result = result + f"\n🎯 Выбран экземпляр #{instance_number}"
    else:
        if target == plort:
            await message.answer("❌ Нельзя скрестить слайма с его собственным плортом.")
            return True
        new_key = make_largo_key(target, plort)
        slimes = legacy.load_slimes()
        result = (
            "🧬 Новый Ларго!\n"
            f"✨ {largo_display_name(slimes, new_key)}\n"
            f"🧬 Родители: {slimes.get(target, {}).get('Name', target)} + "
            f"{slimes.get(plort, {}).get('Name', plort)}"
        )
    conn = connect()
    try:
        _repair_largo_inventory(conn, user_id)
        instance = _pick_instance(conn, user_id, target, instance_number)
        if not instance:
            conn.rollback()
            await message.answer("❌ У вас нет такого слайма в коллекции.")
            return True
        plort_row = conn.execute(
            """SELECT quantity
               FROM plort_inventory
               WHERE user_id=? AND slime_key=?
               FOR UPDATE""",
            (user_id, plort),
        ).fetchone()
        if not plort_row or int(plort_row["quantity"]) < 1:
            conn.rollback()
            await message.answer("❌ У вас нет такого плорта.")
            return True
        conn.execute(
            """UPDATE plort_inventory
               SET quantity=quantity-1
               WHERE user_id=? AND slime_key=?""",
            (user_id, plort),
        )
        _convert_instance(conn, user_id, int(instance["id"]), target, new_key)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    await message.answer(result)
    return True


def _find_food(legacy, text: str):
    wanted = _clean_name(text)
    best = None
    best_len = -1
    for item in getattr(legacy, "FOOD_ITEMS", []) or []:
        for alias in (
            item.get("name", ""),
            str(item.get("id", "")).replace("_", " "),
        ):
            alias_norm = _clean_name(alias)
            if alias_norm and (wanted == alias_norm or wanted.endswith(" " + alias_norm)):
                if len(alias_norm) > best_len:
                    best = item
                    best_len = len(alias_norm)
    return best


def _parse_largo_food(legacy, user_id: int, rest: str):
    """Parse Largo feeding commands without losing the instance selector.

    Supported examples:
      Розовый-Мяуровый ларго морковь
      Розовый-Мяуровый ларго #2 морковь
      Розовый-Мяуровый ларго №2 морковь

    The #N/№N selector is removed before splitting target and food, so a
    numbered Largo can never accidentally turn into part of the food name.
    """
    rest = re.sub(r"\\s+", " ", str(rest).strip())
    if not rest:
        return None, None, 1

    instance_number = 1

    # Extract the instance selector from anywhere in the Largo part.
    # In normal commands it sits between the Largo name and the food.
    # A selector in the food name is not meaningful, so the first valid
    # #N/№N token is treated as the instance selector.
    selector = re.search(r"(?:^|\\s)[#№](\\d+)(?=\\s|$)", rest)
    if selector:
        instance_number = int(selector.group(1))
        if instance_number < 1:
            return None, None, 1
        rest = (rest[:selector.start()] + " " + rest[selector.end():]).strip()
        rest = re.sub(r"\\s+", " ", rest)

    tokens = rest.split()
    if len(tokens) < 2:
        return None, None, 1

    # Try every possible boundary between Largo name and food name.
    # Prefer the candidate with the longest food expression, which keeps
    # multi-word foods working while still accepting multi-word Largo names.
    candidates = []
    for split_at in range(1, len(tokens)):
        target_text = " ".join(tokens[:split_at]).strip()
        food_text = " ".join(tokens[split_at:]).strip()
        food = _find_food(legacy, food_text)
        if not food:
            continue

        target = _resolve_target(legacy, user_id, target_text)
        if target and is_largo_key(target):
            candidates.append((len(_clean_name(food_text)), target, food))

    if not candidates:
        return None, None, 1

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, target, food = candidates[0]
    return target, food, instance_number

def _favorite_food_ids(legacy, parents):
    # Food catalog entries historically use English "favorite_of" names,
    # while some older/custom slimes only have Russian display names.
    # Compare normalized English mappings and display names so Largo keeps
    # BOTH parents' real favorite foods.
    slimes = legacy.load_slimes()
    aliases = set()

    def norm(value):
        value = re.sub(r"[^\w\sа-яА-ЯёЁ-]", " ", str(value or "").lower())
        value = re.sub(r"\s+", " ", value).strip()
        return value

    for key in parents:
        english = _english_name(legacy, key)
        display = _base_display_name(slimes, key)
        aliases.add(norm(english))
        aliases.add(norm(display))
        aliases.add(norm(display + " slime"))
        aliases.add(norm(english.replace(" Slime", "")))

    result = set()
    for item in getattr(legacy, "FOOD_ITEMS", []) or []:
        favorite_of = norm(item.get("favorite_of"))
        if favorite_of and any(
            favorite_of == alias or
            favorite_of.removesuffix(" slime") == alias.removesuffix(" slime")
            for alias in aliases
        ):
            result.add(str(item.get("id")))
    return result



def _parent_likes_food(legacy, parent: str, food_item: dict, favorite_ids: set) -> bool:
    """Return whether this specific Largo parent considers the food a favorite."""
    food_id = str(food_item.get("id"))
    if food_id == "spicy_tofu":
        return False
    if food_id not in favorite_ids:
        return False
    # favorite_ids is the union of both parents' favorites, so resolve the
    # specific parent again instead of treating every Largo favorite as both.
    return food_id in _favorite_food_ids(legacy, (parent,))

def _allowed_categories(legacy, parents):
    diets = getattr(legacy, "SLIME_DIETS", {}) or {}
    result = set()
    for parent in parents:
        result.update(diets.get(parent, {"fruit", "veggie", "meat"}))
    return result


async def _feed_largo(
    legacy, message, target_key: str, food_item: dict, instance_number: int = 1
):
    user_id = int(message.from_user.id)
    parents = largo_parents(target_key)
    if not parents:
        return False
    food_id = str(food_item.get("id"))
    if not food_item.get("edible_by_slimes", False):
        await message.answer("❌ Эту еду нельзя скармливать Ларго.")
        return True
    favorite_ids = _favorite_food_ids(legacy, parents)
    allowed = _allowed_categories(legacy, parents)
    if (
        food_id != "spicy_tofu"
        and food_id not in favorite_ids
        and food_item.get("category") not in allowed
    ):
        await message.answer("❌ Этот Ларго не ест такую категорию еды.")
        return True
    if legacy.get_food_quantity(user_id, food_id) < 1:
        await message.answer(
            f"❌ У вас нет {food_item.get('name', food_id)} в запасах."
        )
        return True
    conn = connect()
    try:
        _repair_largo_inventory(conn, user_id)
        instance = _pick_instance(
            conn, user_id, target_key, instance_number
        )
        if not instance:
            conn.rollback()
            await message.answer("❌ У вас нет такого Ларго.")
            return True
        now = time.time()
        current = max(
            0.0,
            min(100.0, 100.0 - max(0.0, now - float(instance["last_fed_at"])) / 3600.0),
        )
        cooldown = max(
            0.0,
            FEED_COOLDOWN - (now - float(instance["last_feed_action_at"] or 0)),
        )
        if cooldown > 0:
            await message.answer(
                "⏳ Этого Ларго уже кормили. "
                f"Следующее кормление через {legacy.format_feed_cooldown(cooldown)}."
            )
            conn.rollback()
            return True
        food_row = conn.execute(
            """SELECT quantity
               FROM food_inventory
               WHERE user_id=? AND food_id=?
               FOR UPDATE""",
            (user_id, food_id),
        ).fetchone()
        if not food_row or int(food_row["quantity"]) < 1:
            conn.rollback()
            await message.answer("❌ Еда закончилась.")
            return True
        conn.execute(
            "UPDATE food_inventory SET quantity=quantity-1 "
            "WHERE user_id=? AND food_id=?",
            (user_id, food_id),
        )
        favorite = food_id in favorite_ids
        gain = 55.0 if favorite else (25.0 if food_id == "spicy_tofu" else 35.0)
        new_satiety = min(100.0, current + gain)
        last_fed = now - ((100.0 - new_satiety) * 3600.0)
        conn.execute(
            """UPDATE slime_instances
               SET last_fed_at=?, wild_since=NULL, wild_attack_done=0,
                   last_feed_action_at=?
               WHERE id=? AND user_id=?""",
            (last_fed, now, int(instance["id"]), user_id),
        )
        # Each parent gets plorts independently:
        # - if this parent likes the food: 2 plorts
        # - otherwise: 1 plort
        # Never more than 2 plorts of one parent type from one Largo feeding.
        plort_counts = {
            parent: 2 if _parent_likes_food(legacy, parent, food_item, favorite_ids) else 1
            for parent in parents
        }
        for parent, plort_count in plort_counts.items():
            cur = conn.execute(
                """UPDATE plort_inventory
                   SET quantity=quantity+?
                   WHERE user_id=? AND slime_key=?""",
                (plort_count, user_id, parent),
            )
            if cur.rowcount == 0:
                conn.execute(
                    """INSERT INTO plort_inventory(user_id, slime_key, quantity)
                       VALUES(?, ?, ?)""",
                    (user_id, parent, plort_count),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    slimes = legacy.load_slimes()
    p1 = slimes.get(parents[0], {}).get("Name", parents[0])
    p2 = slimes.get(parents[1], {}).get("Name", parents[1])
    label = "Любимая еда!" if favorite else "Съедено!"
    await message.answer(
        f"🍽️ {largo_display_name(slimes, target_key)} #{instance_number} покормлен!\n"
        f"• Еда: {food_item.get('name', food_id)}\n"
        f"• {label}\n"
        f"• Плорты: +{plort_counts[parents[0]]} {p1} и +{plort_counts[parents[1]]} {p2}\n"
        f"• Сытость: {round(new_satiety)}%"
    )
    return True


def _is_cross_command(text: str):
    first = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
    return first in {"/ларго", "ларго", "/largo", "largo", "скрестить", "/скрестить"}


def _is_eat_command(text: str):
    low = text.lower().strip()
    return (
        low == "/eat" or low.startswith("/eat ") or low.startswith("/eat@")
        or low == "/покормить" or low.startswith("/покормить ")
        or low.startswith("/покормить@")
        or low.startswith("покормить ")
        or low.startswith("накормить ")
        or low.startswith("кушать ")
    )


async def handle_message(legacy, message) -> bool:
    text = (message.text or "").strip()
    if not text:
        return False
    if _is_cross_command(text):
        first = text.split(maxsplit=1)[0]
        rest = text[len(first):].strip()
        return await _cross(legacy, message, rest)
    if not _is_eat_command(text):
        return False
    raw = text
    match = re.match(
        r"^/(?:eat|покормить)(?:@[A-Za-z0-9_]+)?(?:\s+|$)",
        raw,
        re.I,
    )
    if match:
        rest = raw[match.end():].strip()
    else:
        parts = raw.split(maxsplit=1)
        rest = parts[1].strip() if len(parts) > 1 else ""
    target, food, instance_number = _parse_largo_food(
        legacy, int(message.from_user.id), rest
    )
    if target and food:
        return await _feed_largo(
            legacy, message, target, food, instance_number
        )
    return False


def install(legacy):
    if getattr(legacy, "_largo_installed", False):
        return True
    original_hunger_rate = legacy.hunger_rate
    def hunger_rate(key):
        if is_largo_key(key):
            return 1.0
        return original_hunger_rate(key)
    legacy.hunger_rate = hunger_rate
    legacy._largo_installed = True
    return True
