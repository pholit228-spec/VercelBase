"""UI metadata bridge for dynamically generated Largo slimes.

The legacy bot keeps the canonical slime catalog in BASE_JSON_STR, while Largo
keys are generated dynamically (largo__A__B). This module makes those keys look
like normal slime definitions to legacy commands such as /collection.
"""

import re

_PREFIX = "largo__"
_SUFFIX = "_slime"


def _plain_name(value: str) -> str:
    value = str(value or "").strip()
    value = re.sub(r"[^\\w\\sА-Яа-яЁё-]", " ", value, flags=re.UNICODE)
    value = re.sub(r"\\bслайм\\b", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\\bslime\\b", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\\s+", " ", value).strip(" -")
    return value


def _pretty_part(slimes: dict, key: str) -> str:
    slime = slimes.get(key)
    if isinstance(slime, dict):
        name = _plain_name(slime.get("Name", ""))
        if name:
            return name

    fallback = key
    if fallback.endswith(_SUFFIX):
        fallback = fallback[:-len(_SUFFIX)]
    return _plain_name(fallback.replace("_", " ")) or key


def _largo_name(slimes: dict, key: str) -> str:
    parts = key[len(_PREFIX):].split("__")
    if len(parts) != 2:
        return key
    a, b = parts
    return f"{_pretty_part(slimes, a)}-{_pretty_part(slimes, b)} ларго"


def _inject(slimes: dict, largo_keys: list[str]) -> None:
    for key in largo_keys:
        if key in slimes:
            continue

        parts = key[len(_PREFIX):].split("__")
        if len(parts) != 2:
            continue

        a, b = parts
        # Keep only the metadata legacy /collection and other read-only paths
        # need. Feeding/behavior is handled by largo_system itself.
        name = _largo_name(slimes, key)
        slimes[key] = {
            "Name": name,
            "Dir": f"Ларго: {_pretty_part(slimes, a)} + {_pretty_part(slimes, b)}.",
            "prc": 1,
            "rar": "🟣 Ларго",
        }


def install(legacy) -> bool:
    """Patch legacy.load_slimes so dynamic Largo keys get human-readable UI metadata."""
    original = getattr(legacy, "load_slimes", None)
    if not callable(original):
        return False
    if getattr(original, "_largo_ui_wrapped", False):
        return True

    def load_slimes_with_largo():
        slimes = original()
        if not isinstance(slimes, dict):
            return slimes

        try:
            from pg_backend import connect

            conn = connect()
            try:
                rows = conn.execute(
                    "SELECT DISTINCT slime_key FROM collections "
                    "WHERE slime_key LIKE 'largo__%'"
                ).fetchall()
                keys = [str(row["slime_key"]) for row in rows]
            finally:
                conn.close()

            _inject(slimes, keys)
        except Exception as exc:
            print(
                f"[largo_ui] metadata load failed: {type(exc).__name__}: {exc}",
                flush=True,
            )

        return slimes

    load_slimes_with_largo._largo_ui_wrapped = True
    legacy.load_slimes = load_slimes_with_largo
    return True
